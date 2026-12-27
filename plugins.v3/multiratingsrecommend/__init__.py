from __future__ import annotations

import asyncio
import functools
import gzip
import inspect
import json
import re
import sqlite3
import sys
import time
import weakref
from collections import deque
from concurrent.futures import Future as ConcurrentFuture
from contextvars import ContextVar
from datetime import date, datetime
from itertools import islice
from pathlib import Path
from threading import Lock, RLock, Thread
from typing import Any, Awaitable, ClassVar, Dict, List, Optional, Sequence, Tuple, Type
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, Float, String, delete, select
from sqlalchemy.orm import Mapped, mapped_column

from app.chain.media import MediaChain
from app.chain.recommend import RecommendChain
from app.schemas.response import Response
from app.schemas.types import MediaSource, MediaType
from app.schemas.workflow import ActionExecution
from app.sdk.database import plugin_declarative_base
from app.sdk.logging import logger
from app.sdk.media import (
    MediaInfo,
    MusicInfo,
    normalize_media_source,
    resolve_media_identity,
)
from app.sdk.network import AsyncRequestUtils
from app.sdk.plugin import _PluginBase

_PluginDBBase = plugin_declarative_base()


class DoubanRatingRecord(_PluginDBBase):
    """插件自有数据库中的豆瓣评分缓存表。"""

    __tablename__ = "douban_rating_cache"

    douban_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    rating: Mapped[float] = mapped_column(Float, nullable=False)
    source: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, index=True)


class DoubanWebMissRecord(_PluginDBBase):
    """插件自有数据库中的豆瓣网页兜底未命中冷却表。"""

    __tablename__ = "douban_web_miss_state"

    douban_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    missed_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, index=True)


def _close_coro(awaitable: Any) -> None:
    """关闭未执行的协程对象，避免触发 'coroutine was never awaited' 告警。"""
    if inspect.iscoroutine(awaitable):
        try:
            awaitable.close()
        except Exception:
            pass


class _SharedAsyncRunner:
    """单个插件实例复用的后台 asyncio 事件循环，避免每次同步入口重复创建 loop。"""

    def __init__(self, name: str = "mp-mrr-v3-loop") -> None:
        self._name = name
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[Thread] = None
        self._lock = Lock()

    def _ensure_started_locked(self) -> asyncio.AbstractEventLoop:
        """调用方需持有 self._lock。"""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            return loop
        loop = asyncio.new_event_loop()
        thread = Thread(target=loop.run_forever, daemon=True, name=self._name)
        thread.start()
        self._loop = loop
        self._thread = thread
        return loop

    def is_current_loop(self) -> bool:
        """判断当前调用是否正在本 runner 管理的事件循环内执行。"""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return False
        with self._lock:
            return running is self._loop

    def _submit_locked(
        self, awaitable: Awaitable[Any], *, start_if_stopped: bool
    ) -> Optional[ConcurrentFuture]:
        with self._lock:
            loop = self._loop
            if loop is None or loop.is_closed() or not loop.is_running():
                if not start_if_stopped:
                    _close_coro(awaitable)
                    return None
                loop = self._ensure_started_locked()
            try:
                return asyncio.run_coroutine_threadsafe(awaitable, loop)
            except Exception:
                _close_coro(awaitable)
                raise

    @staticmethod
    def _log_future_error(future: ConcurrentFuture) -> None:
        if future.cancelled():
            return
        try:
            exc = future.exception()
        except Exception:
            return
        if exc is not None:
            logger.warning(f"后台异步任务执行失败：{exc}")

    def run(self, awaitable: Awaitable[Any]) -> Any:
        """在后台循环执行协程并阻塞等待结果。"""
        if self.is_current_loop():
            _close_coro(awaitable)
            raise RuntimeError(
                "_SharedAsyncRunner.run() called from inside its own loop; "
                "use `await` directly instead."
            )
        fut = self._submit_locked(awaitable, start_if_stopped=True)
        assert fut is not None
        return fut.result()

    def submit(self, awaitable: Awaitable[Any]) -> ConcurrentFuture:
        """在后台循环投递异步任务并返回 Future，异常通过日志记录。"""
        fut = self._submit_locked(awaitable, start_if_stopped=True)
        assert fut is not None
        fut.add_done_callback(self._log_future_error)
        return fut

    def run_if_running(self, awaitable: Awaitable[Any], timeout: float = 2.0) -> bool:
        """仅当后台循环已处于运行态时投递并等待完成，不为了收尾而新建线程。"""
        if self.is_current_loop():
            _close_coro(awaitable)
            return False
        fut = self._submit_locked(awaitable, start_if_stopped=False)
        if fut is None:
            return False
        fut.result(timeout=timeout)
        return True

    def stop(self) -> None:
        """取消未完成任务、停止后台循环，并仅在线程退出后关闭 loop。"""
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is None or loop.is_closed():
            return

        def _cancel_and_stop() -> None:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
            except Exception:
                pass
            loop.stop()

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _cancel_and_stop()
            return

        async def _drain_tasks() -> None:
            current = asyncio.current_task(loop)
            pending = [t for t in asyncio.all_tasks(loop) if t is not current and not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        drain_coro = _drain_tasks()
        try:
            drain_future = asyncio.run_coroutine_threadsafe(drain_coro, loop)
        except Exception:
            _close_coro(drain_coro)
        else:
            try:
                drain_future.result(timeout=1.5)
            except Exception:
                drain_future.cancel()
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        if thread is None or not thread.is_alive():
            try:
                loop.close()
            except Exception:
                pass


_WORKFLOW_FETCH_ACTIVE: ContextVar[bool] = ContextVar(
    "mrr_v3_workflow_fetch_active", default=False
)
_FETCH_MEDIAS_WRAPPED = False
_FETCH_MEDIAS_WRAP_LOCK = Lock()


def _install_fetch_medias_marker() -> None:
    """包装 FetchMediasAction.execute 一次，在热重载时复用既有 ContextVar。"""
    global _FETCH_MEDIAS_WRAPPED, _WORKFLOW_FETCH_ACTIVE
    if _FETCH_MEDIAS_WRAPPED:
        return
    with _FETCH_MEDIAS_WRAP_LOCK:
        if _FETCH_MEDIAS_WRAPPED:
            return
        try:
            from app.workflow.actions.fetch_medias import FetchMediasAction  # type: ignore
        except Exception:
            return
        original = getattr(FetchMediasAction, "execute", None)
        if original is None:
            return
        if getattr(original, "_mrr_wrapped", False):
            existing_cv = getattr(original, "_mrr_context_var", None)
            if isinstance(existing_cv, ContextVar):
                _WORKFLOW_FETCH_ACTIVE = existing_cv
                _FETCH_MEDIAS_WRAPPED = True
            return
        if inspect.iscoroutinefunction(original):
            @functools.wraps(original)
            async def execute(self, *args, **kwargs):
                token = _WORKFLOW_FETCH_ACTIVE.set(True)
                try:
                    return await original(self, *args, **kwargs)
                finally:
                    _WORKFLOW_FETCH_ACTIVE.reset(token)
        else:
            @functools.wraps(original)
            def execute(self, *args, **kwargs):  # type: ignore[misc]
                token = _WORKFLOW_FETCH_ACTIVE.set(True)
                try:
                    return original(self, *args, **kwargs)
                finally:
                    _WORKFLOW_FETCH_ACTIVE.reset(token)
        execute._mrr_wrapped = True  # type: ignore[attr-defined]
        execute._mrr_context_var = _WORKFLOW_FETCH_ACTIVE  # type: ignore[attr-defined]
        FetchMediasAction.execute = execute  # type: ignore[assignment]
        _FETCH_MEDIAS_WRAPPED = True


class _MultiRatingsStatusInput(BaseModel):
    include_diagnostics: bool = Field(default=False, description="是否附带近期评分诊断摘要")


class _MultiRatingsEmptyInput(BaseModel):
    pass


class MultiRatingsRecommend(_PluginBase):
    plugin_name = "全平台低分保护"
    plugin_desc = "统一接管 MoviePilot 的推荐、搜索、识别结果评分，主评分取 豆瓣 / TMDB 的低分，缺失时依次回退 IMDb、Bangumi。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "3.3.1"
    plugin_author = "jun9100"
    author_url = "https://github.com/jun9100"
    plugin_config_prefix = "multiratingsrecommend_"
    plugin_order = 70
    auth_level = 1
    _agent_tool_classes: Optional[Tuple[Any, List[Type[Any]]]] = None

    _SYNC_MEDIA_ITEM_METHODS = (
        "recognize_media",
    )
    _ASYNC_MEDIA_ITEM_METHODS = (
        "async_recognize_media",
    )
    _SYNC_MEDIA_LIST_METHODS = (
        "search_medias",
        "tmdb_trending",
        "tmdb_discover",
        "tmdb_collection",
        "tmdb_movie_similar",
        "tmdb_tv_similar",
        "tmdb_movie_recommend",
        "tmdb_tv_recommend",
        "tmdb_person_credits",
        "movie_showing",
        "douban_discover",
        "movie_top250",
        "tv_weekly_chinese",
        "tv_weekly_global",
        "tv_animation",
        "movie_hot",
        "tv_hot",
        "douban_movie_recommend",
        "douban_tv_recommend",
        "douban_person_credits",
        "bangumi_calendar",
        "bangumi_discover",
        "bangumi_recommend",
        "bangumi_person_credits",
        "anilist_trending",
        "anilist_popular_this_season",
        "anilist_discover",
        "anilist_recommendations",
        "anilist_person_credits",
    )
    _ASYNC_MEDIA_LIST_METHODS = (
        "async_search_medias",
        "async_tmdb_trending",
        "async_tmdb_discover",
        "async_tmdb_collection",
        "async_tmdb_movie_similar",
        "async_tmdb_tv_similar",
        "async_tmdb_movie_recommend",
        "async_tmdb_tv_recommend",
        "async_tmdb_person_credits",
        "async_movie_showing",
        "async_douban_discover",
        "async_movie_top250",
        "async_tv_weekly_chinese",
        "async_tv_weekly_global",
        "async_tv_animation",
        "async_movie_hot",
        "async_tv_hot",
        "async_douban_movie_recommend",
        "async_douban_tv_recommend",
        "async_douban_person_credits",
        "async_bangumi_calendar",
        "async_bangumi_discover",
        "async_bangumi_recommend",
        "async_bangumi_person_credits",
        "async_anilist_trending",
        "async_anilist_popular_this_season",
        "async_anilist_discover",
        "async_anilist_recommendations",
        "async_anilist_person_credits",
    )
    _RATING_ORDER = {
        "TMDB": 0,
        "豆瓣": 1,
        "IMDb": 2,
        "Bangumi": 3,
    }
    _LIST_ENRICH_CONCURRENCY = 6
    _DOUBAN_ENRICH_TIMEOUT_ITEM = 4.0
    _DOUBAN_ENRICH_TIMEOUT_LIST = 2.5
    _OMDB_BLOCK_STATE_KEY = "omdb_block_state"
    _DOUBAN_BLOCK_STATE_KEY = "douban_block_state"
    _DOUBAN_RATING_STORE_KEY = "douban_rating_store"
    _DOUBAN_WEB_QUOTA_KEY = "douban_web_quota"
    _DOUBAN_WEB_MISS_STATE_KEY = "douban_web_miss_state"
    _DOUBAN_BLOCK_HOURS = 6
    _DOUBAN_MIN_INTERVAL_SECONDS = 1.2
    _DOUBAN_RATING_STORE_LIMIT = 5000
    _DOUBAN_WEB_MISS_STORE_LIMIT = 5000
    _DOUBAN_WEB_MISS_COOLDOWN_SECONDS = 24 * 3600
    _LIST_RESULT_CACHE_MAX_ENTRIES = 120
    _PREWARM_LIST_METHODS = (
        "tmdb_trending",
        "movie_showing",
        "douban_discover",
        "movie_top250",
        "tv_weekly_chinese",
        "tv_weekly_global",
        "tv_animation",
        "movie_hot",
        "tv_hot",
        "bangumi_calendar",
        "bangumi_discover",
        "bangumi_recommend",
    )
    _DOUBAN_BLOCK_MARKERS = (
        "error code: 004",
        "sec.douban.com",
        "please login and retry",
        "有异常请求从你的ip发出",
        "有异常请求从你的 ip 发出",
    )
    _DIAGNOSTIC_KEEP = 30
    _OVERVIEW_PREFIXES = (
        "当前分：",
        "全部评分：",
        "评分：",
    )
    _RATING_TAGLINE_PATTERN = re.compile(
        r"^(?:(?:TMDB|IMDb|豆瓣|Bangumi)\s\d+(?:\.\d)?(?:\s/\s(?:TMDB|IMDb|豆瓣|Bangumi)\s\d+(?:\.\d)?)*)"
        r"(?:\s·\s)?"
    )
    _WORKFLOW_AUTO_EXCLUDE_DEFAULT = (
        r"同性|男同|女同|女童|LGBT|LGBTQ|Gay|Lesbian|BL|GL|Queer|耽美|百合|"
        r"杜比|Dolby|Dolby\s*Vision|DOVI|DoVi|\bDV\b|HDR10\+"
    )

    def __init__(self):
        super().__init__()
        self._enabled = True
        self._enable_imdb = True
        self._enable_douban = True
        self._enable_external_douban = False
        self._external_douban_url_template = ""
        self._douban_web_cookie = ""
        self._enable_douban_web_fallback = True
        self._douban_web_fallback_detail_only = True
        self._douban_web_daily_limit = 100
        self._enable_diagnostics = False
        self._imdb_source = "auto"
        self._imdb_ratings_path = ""
        self._omdb_api_key = ""
        self._max_items = 30
        self._list_enrich_timeout = 6.0
        self._item_enrich_timeout = 8.0
        self._enable_list_result_cache = True
        self._list_cache_ttl_seconds = 900
        self._prewarm_list_cache_on_startup = True
        self._prewarm_list_methods_limit = 12
        self._workflow_auto_filter_enable = False
        self._workflow_auto_exclude = self._WORKFLOW_AUTO_EXCLUDE_DEFAULT
        self._workflow_auto_min_vote_count = 100
        self._workflow_auto_min_days_since_release = 14
        self._media_chain = MediaChain()
        self._shared_runner = _SharedAsyncRunner()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._tmdb_detail_cache: Dict[Tuple[str, int], Optional[dict]] = {}
        self._tmdb_match_cache: Dict[Tuple[str, str, str], Optional[dict]] = {}
        self._imdb_rating_cache: Dict[str, Optional[float]] = {}
        self._douban_info_cache: Dict[Tuple[str, str, str], Optional[dict]] = {}
        self._douban_web_rating_cache: Dict[str, Optional[float]] = {}
        self._douban_blocked_until: float = 0
        self._douban_block_reason: str = ""
        self._douban_rating_store: Dict[str, Dict[str, Any]] = {}
        self._douban_store_lock = RLock()
        self._douban_rate_lock = Lock()
        self._douban_next_request_at: float = 0
        self._douban_web_quota_lock = RLock()
        self._douban_web_quota_date: str = ""
        self._douban_web_quota_count: int = 0
        self._douban_web_miss_state: Dict[str, int] = {}
        self._db_init_lock = Lock()
        self._db_ready_engine: Optional[Any] = None
        self._list_cache_lock = Lock()
        self._list_result_cache: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        self._list_prewarm_thread: Optional[Thread] = None
        self._list_prewarm_running = False
        self._imdb_blocked_until: float = 0
        self._imdb_block_reason: str = ""
        self._imdb_dataset_status: str = "未启用"
        self._imdb_dataset_meta: Dict[str, Any] = {}
        self._imdb_dataset_lock = Lock()
        self._imdb_dataset_schedule_lock = Lock()
        self._imdb_dataset_building = False
        self._imdb_dataset_build_thread: Optional[Thread] = None
        self._imdb_dataset_build_error = ""
        self._external_douban_status = "未启用"
        self._diagnostic_records: deque = deque(maxlen=self._DIAGNOSTIC_KEEP)
        self._agent_tool_classes: Optional[Tuple[Any, List[Type[Any]]]] = None

    @staticmethod
    def _default_config() -> Dict[str, Any]:
        return {
            "enable": True,
            "enable_imdb": True,
            "enable_douban": True,
            "enable_external_douban": False,
            "external_douban_url_template": "",
            "douban_web_cookie": "",
            "enable_douban_web_fallback": True,
            "douban_web_fallback_detail_only": True,
            "douban_web_daily_limit": 100,
            "enable_diagnostics": False,
            "imdb_source": "auto",
            "imdb_ratings_path": "",
            "omdb_api_key": "",
            "max_items": 30,
            "list_enrich_timeout": 6,
            "item_enrich_timeout": 8,
            "enable_list_result_cache": True,
            "list_cache_ttl_seconds": 900,
            "prewarm_list_cache_on_startup": True,
            "prewarm_list_methods_limit": 12,
            "workflow_auto_filter_enable": False,
            "workflow_auto_exclude": MultiRatingsRecommend._WORKFLOW_AUTO_EXCLUDE_DEFAULT,
            "workflow_auto_min_vote_count": 100,
            "workflow_auto_min_days_since_release": 14,
        }

    def get_database_models(self) -> List[Type[Any]]:
        """声明插件自有数据库模型（豆瓣评分缓存与网页未命中冷却状态）。"""
        return [DoubanRatingRecord, DoubanWebMissRecord]

    def _get_db_handle(self) -> Optional[Any]:
        """获取插件自有数据库句柄，并在宿主建库前按需懒创建表结构。"""
        getter = getattr(self, "get_database", None)
        if not callable(getter):
            return None
        handle = getter()
        if handle is None:
            return None
        engine = getattr(handle, "engine", None)
        if engine is None:
            return None
        if self._db_ready_engine is not engine:
            with self._db_init_lock:
                if self._db_ready_engine is not engine:
                    _PluginDBBase.metadata.create_all(bind=engine, checkfirst=True)
                    self._db_ready_engine = engine
        return handle

    def _clear_legacy_data_key(self, key: str) -> None:
        deleter = getattr(self, "del_data", None)
        if callable(deleter):
            deleter(key)
        else:
            self.save_data(key, {})

    def init_plugin(self, config: dict = None):
        conf = self._default_config()
        conf.update(config or {})
        if conf.get("imdb_source") not in {"auto", "dataset", "omdb"}:
            conf["imdb_source"] = "auto"
        if config != conf:
            self.update_config(conf)
        self._enabled = bool(conf.get("enable"))
        self._enable_imdb = bool(conf.get("enable_imdb"))
        self._enable_douban = bool(conf.get("enable_douban"))
        self._enable_external_douban = bool(conf.get("enable_external_douban"))
        self._external_douban_url_template = str(conf.get("external_douban_url_template") or "").strip()
        self._douban_web_cookie = str(conf.get("douban_web_cookie") or "").strip()
        self._enable_douban_web_fallback = bool(conf.get("enable_douban_web_fallback", True))
        self._douban_web_fallback_detail_only = bool(conf.get("douban_web_fallback_detail_only", True))
        try:
            self._douban_web_daily_limit = max(0, int(conf.get("douban_web_daily_limit", 100) or 0))
        except (TypeError, ValueError):
            self._douban_web_daily_limit = 100
        self._enable_diagnostics = bool(conf.get("enable_diagnostics"))
        self._imdb_source = str(conf.get("imdb_source") or "auto").strip().lower()
        self._imdb_ratings_path = str(conf.get("imdb_ratings_path") or "").strip()
        self._omdb_api_key = (conf.get("omdb_api_key") or "").strip()
        self._max_items = self._read_clamped(
            conf, "max_items", default=30, lo=1, hi=50, cast=int
        )
        self._list_enrich_timeout = self._read_clamped(
            conf, "list_enrich_timeout", default=6.0, lo=1.0, hi=20.0, cast=float
        )
        self._item_enrich_timeout = self._read_clamped(
            conf, "item_enrich_timeout", default=8.0, lo=1.0, hi=30.0, cast=float
        )
        self._enable_list_result_cache = bool(conf.get("enable_list_result_cache", True))
        self._list_cache_ttl_seconds = self._read_clamped(
            conf, "list_cache_ttl_seconds", default=900, lo=60, hi=24 * 3600, cast=int
        )
        self._prewarm_list_cache_on_startup = bool(conf.get("prewarm_list_cache_on_startup", True))
        self._prewarm_list_methods_limit = self._read_clamped(
            conf,
            "prewarm_list_methods_limit",
            default=12,
            lo=1,
            hi=len(self._PREWARM_LIST_METHODS),
            cast=int,
        )
        self._workflow_auto_filter_enable = bool(conf.get("workflow_auto_filter_enable", False))
        self._workflow_auto_exclude = str(
            conf.get("workflow_auto_exclude") or self._WORKFLOW_AUTO_EXCLUDE_DEFAULT
        ).strip()
        self._workflow_auto_min_vote_count = max(
            0,
            self._parse_int(conf.get("workflow_auto_min_vote_count"), default=100),
        )
        self._workflow_auto_min_days_since_release = max(
            0,
            self._parse_int(conf.get("workflow_auto_min_days_since_release"), default=14),
        )
        self._reset_runtime_cache()
        self._load_douban_block_state()
        self._load_douban_rating_store()
        self._load_douban_web_quota_state()
        self._load_douban_web_miss_state()
        self._load_omdb_block_state()
        self._refresh_imdb_dataset_status()
        self._schedule_imdb_dataset_index_build()
        self._trigger_recommend_cache_clear()
        self._schedule_list_cache_prewarm()
        _install_fetch_medias_marker()

    @staticmethod
    def _read_clamped(conf: Dict[str, Any], key: str, *, default, lo, hi, cast):
        """读取并钳制配置数值，异常或假值时回退到默认值。"""
        try:
            value = cast(conf.get(key) or default)
        except (TypeError, ValueError):
            return default
        value = max(lo, value)
        if hi is not None:
            value = min(value, hi)
        return value

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/imdb/status",
                "endpoint": self.api_imdb_status,
                "methods": ["GET"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "获取 IMDb 数据集状态",
                "description": "返回 IMDb 数据集索引和 OMDb 熔断状态",
            },
            {
                "path": "/imdb/rebuild",
                "endpoint": self.api_imdb_rebuild,
                "methods": ["POST"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "重建 IMDb 数据集索引",
                "description": "后台重建 IMDb title.ratings 数据集索引",
            },
            {
                "path": "/imdb/unblock",
                "endpoint": self.api_imdb_unblock,
                "methods": ["POST"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "清除 IMDb 熔断状态",
                "description": "手动清除 OMDb 限流熔断状态，并清空 IMDb 评分内存缓存",
            },
        ]

    def get_module(self) -> Dict[str, Any]:
        if not self.get_state():
            return {}
        modules: Dict[str, Any] = {}
        for method in self._SYNC_MEDIA_ITEM_METHODS:
            modules[method] = functools.partial(self._handle_sync_media_item, method)
        for method in self._ASYNC_MEDIA_ITEM_METHODS:
            modules[method] = functools.partial(self._handle_async_media_item, method)
        for method in self._SYNC_MEDIA_LIST_METHODS:
            modules[method] = functools.partial(self._handle_sync_media_list, method)
        for method in self._ASYNC_MEDIA_LIST_METHODS:
            modules[method] = functools.partial(self._handle_async_media_list, method)
        return modules

    def get_actions(self) -> List[Dict[str, Any]]:
        if not self.get_state():
            return []
        # workflow/plugin/actions 接口会把动作对象直接 JSON 编码；
        # 其中 func 是可调用对象，不能原样返回给接口，否则前端下拉可能 500。
        api_safe = self._is_plugin_actions_api_call()
        action = {
            "id": "filter_medias_keywords",
            "action_id": "filter_medias_keywords",
            "name": "过滤媒体关键词",
        }
        if not api_safe:
            action["func"] = self.action_filter_medias_keywords
        return [
            action
        ]

    @staticmethod
    def _is_plugin_actions_api_call() -> bool:
        """
        区分调用场景：
        - API 列表查询：不返回 func（可序列化）
        - 工作流执行：返回 func（可调用）
        """
        try:
            frame = sys._getframe(1)
        except (ValueError, AttributeError):
            return False
        for _ in range(16):
            if frame is None:
                return False
            code = frame.f_code
            if code.co_name == "list_plugin_actions":
                filename = (code.co_filename or "").replace("\\", "/")
                if filename.endswith("/app/api/endpoints/workflow.py"):
                    return True
            frame = frame.f_back
        return False

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "class": "mb-4",
                },
                "text": (
                    "插件会统一改写推荐页、搜索结果、媒体详情和工作流中的评分。"
                    "卡片右上角优先显示 豆瓣 / TMDB 的低分，两者都缺失时回退 IMDb，再回退 Bangumi；"
                    "详情页会在简介上方显示各平台评分串。IMDb 支持本地数据集优先模式；"
                    "豆瓣支持额外配置外部详情 API 兜底。"
                ),
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "enable",
                    "label": "启用插件",
                    "class": "mb-2",
                },
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "enable_douban",
                    "label": "参与豆瓣评分",
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                },
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "enable_imdb",
                    "label": "参与 IMDb 评分",
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                },
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "enable_external_douban",
                    "label": "启用外部豆瓣详情 API 兜底",
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_douban }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "external_douban_url_template",
                    "label": "外部豆瓣详情 URL 模板",
                    "placeholder": "例如：http://127.0.0.1:8080/douban/subject/{douban_id}",
                    "clearable": True,
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_douban || !enable_external_douban }}",
                    "hint": "支持变量：{douban_id} {media_type} {title} {year}",
                    "persistent-hint": True,
                },
            },
            {
                "component": "VTextarea",
                "props": {
                    "model": "douban_web_cookie",
                    "label": "豆瓣网页 Cookie（可选）",
                    "placeholder": "例如：bid=...; dbcl2=...; ck=...",
                    "rows": 2,
                    "auto-grow": True,
                    "clearable": True,
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_douban }}",
                    "hint": "用于豆瓣网页评分兜底（error code:004 时需要登录态 Cookie）",
                    "persistent-hint": True,
                },
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "enable_douban_web_fallback",
                    "label": "启用豆瓣网页评分兜底",
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_douban }}",
                },
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "douban_web_fallback_detail_only",
                    "label": "仅详情页触发豆瓣网页兜底",
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_douban || !enable_douban_web_fallback }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "douban_web_daily_limit",
                    "label": "豆瓣网页兜底每日请求上限（0=不限）",
                    "type": "number",
                    "min": 0,
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_douban || !enable_douban_web_fallback }}",
                    "hint": "建议 50~200，降低风控风险",
                    "persistent-hint": True,
                },
            },
            {
                "component": "VSelect",
                "props": {
                    "model": "imdb_source",
                    "label": "IMDb 数据来源",
                    "items": [
                        {"title": "本地数据集优先，OMDb 回退（推荐）", "value": "auto"},
                        {"title": "仅本地数据集", "value": "dataset"},
                        {"title": "仅 OMDb", "value": "omdb"},
                    ],
                    "item-title": "title",
                    "item-value": "value",
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_imdb }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "imdb_ratings_path",
                    "label": "IMDb title.ratings.tsv(.gz) 路径",
                    "placeholder": "例如：/config/imdb/title.ratings.tsv.gz",
                    "clearable": True,
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_imdb || imdb_source === 'omdb' }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "omdb_api_key",
                    "label": "OMDb API Key",
                    "placeholder": "例如：your-omdb-key",
                    "clearable": True,
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_imdb || imdb_source === 'dataset' }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "max_items",
                    "label": "每次列表接口最大补分条数",
                    "type": "number",
                    "min": 1,
                    "max": 50,
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "list_enrich_timeout",
                    "label": "列表补分单条超时秒数",
                    "type": "number",
                    "min": 1,
                    "max": 20,
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                    "hint": "超时自动降级为原始评分，避免整行卡住",
                    "persistent-hint": True,
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "item_enrich_timeout",
                    "label": "详情补分超时秒数",
                    "type": "number",
                    "min": 1,
                    "max": 30,
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                    "hint": "超时自动降级为原始详情，避免详情页空白",
                    "persistent-hint": True,
                },
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "enable_list_result_cache",
                    "label": "启用推荐分类服务端缓存",
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "list_cache_ttl_seconds",
                    "label": "推荐分类缓存 TTL 秒数",
                    "type": "number",
                    "min": 60,
                    "max": 86400,
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_list_result_cache }}",
                },
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "prewarm_list_cache_on_startup",
                    "label": "启动时预热推荐分类缓存",
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_list_result_cache }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "prewarm_list_methods_limit",
                    "label": "启动预热分类数量",
                    "type": "number",
                    "min": 1,
                    "max": len(self._PREWARM_LIST_METHODS),
                    "class": "mb-2",
                    "disabled": "{{ !enable || !enable_list_result_cache || !prewarm_list_cache_on_startup }}",
                },
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "enable_diagnostics",
                    "label": "启用补分诊断记录",
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                },
            },
            {
                "component": "VSwitch",
                "props": {
                    "model": "workflow_auto_filter_enable",
                    "label": "工作流自动过滤兜底（仅旧版前端无调用插件节点时开启）",
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "workflow_auto_exclude",
                    "label": "工作流过滤默认排除关键词（调用插件节点留空时使用）",
                    "placeholder": "例如：同性|LGBT|杜比|Dolby\\s*Vision|HDR10\\+",
                    "clearable": True,
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "workflow_auto_min_vote_count",
                    "label": "工作流评分稳定闸门默认值：最低投票人数",
                    "type": "number",
                    "min": 0,
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                },
            },
            {
                "component": "VTextField",
                "props": {
                    "model": "workflow_auto_min_days_since_release",
                    "label": "工作流评分稳定闸门默认值：上映最短天数",
                    "type": "number",
                    "min": 0,
                    "class": "mb-2",
                    "disabled": "{{ !enable }}",
                },
            },
        ], self._default_config()

    def get_page(self) -> Optional[List[dict]]:
        self._sync_douban_web_quota_date()
        page = [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                },
                "text": (
                    f"当前状态：{'已启用' if self._enabled else '未启用'}；"
                    f"豆瓣：{'参与计算' if self._enable_douban else '不参与'}；"
                    f"外部豆瓣：{self._external_douban_status}；"
                    f"IMDb：{'参与计算' if self._enable_imdb else '不参与'}；"
                    f"IMDb 来源：{self._imdb_source}；"
                    f"最大补分条数：{self._max_items}；"
                    f"单条超时：{self._list_enrich_timeout:.1f}s；"
                    f"详情超时：{self._item_enrich_timeout:.1f}s；"
                    f"列表并发：{self._LIST_ENRICH_CONCURRENCY}；"
                    f"工作流自动过滤：{'开启' if self._workflow_auto_filter_enable else '关闭'}"
                    + (
                        f"（{self._workflow_auto_min_vote_count}票/{self._workflow_auto_min_days_since_release}天）"
                        if self._workflow_auto_filter_enable
                        else ""
                    )
                    + "；"
                    f"主评分策略：豆瓣 / TMDB 取低分，缺失时依次回退 IMDb、Bangumi"
                    + (
                        f"；分类缓存：{len(self._list_result_cache)} 条，TTL {self._list_cache_ttl_seconds}s"
                        if self._enable_list_result_cache
                        else "；分类缓存：关闭"
                    )
                    + (f"；豆瓣状态：{self._douban_block_reason}" if self._douban_blocked_until > time.time() else "")
                    + (
                        "；豆瓣网页兜底：关闭"
                        if not self._enable_douban_web_fallback
                        else (
                            f"；豆瓣网页兜底：{'仅详情页' if self._douban_web_fallback_detail_only else '详情+列表'}，"
                            f"今日 {self._douban_web_quota_count}/{self._douban_web_daily_limit if self._douban_web_daily_limit else '∞'}"
                        )
                    )
                    + (f"；IMDb 数据集：{self._imdb_dataset_status}" if self._enable_imdb else "")
                    + (f"；OMDb 状态：{self._imdb_block_reason}" if self._imdb_blocked_until > time.time() else "")
                ),
            }
        ]
        if self._enable_diagnostics:
            page.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "class": "mt-3",
                    },
                    "text": self._diagnostic_summary_text(),
                }
            )
        return page

    def action_filter_medias_keywords(
        self,
        context: Any,
        include: Optional[str] = None,
        exclude: Optional[str] = None,
        min_vote_count: Optional[int] = None,
        min_days_since_release: Optional[int] = None,
    ) -> Tuple[bool, Any]:
        """
        插件工作流动作：按关键词过滤 context.medias。
        - include: 命中才保留
        - exclude: 命中就剔除
        - min_vote_count + min_days_since_release: 新片评分稳定性闸门
          当媒体距离上映不足 min_days_since_release 且 vote_count < min_vote_count 时剔除
        """
        medias = list(getattr(context, "medias", []) or [])
        if not medias:
            return True, context

        include_pattern = str(include or "").strip()
        exclude_pattern = str(exclude or "").strip() or self._workflow_auto_exclude
        min_vote_threshold = self._parse_int(
            min_vote_count,
            default=self._workflow_auto_min_vote_count,
        )
        min_days_threshold = self._parse_int(
            min_days_since_release,
            default=self._workflow_auto_min_days_since_release,
        )
        enable_stability_guard = min_vote_threshold > 0 and min_days_threshold > 0

        kept, blocked_keyword, blocked_unstable = self._filter_media_list(
            medias,
            include=include_pattern,
            exclude=exclude_pattern,
            min_vote_count=min_vote_threshold,
            min_days_since_release=min_days_threshold,
        )

        context.medias = kept
        guard_text = (
            f"，不稳定评分拦截 {blocked_unstable} 条（阈值：{min_vote_threshold} 票 / {min_days_threshold} 天）"
            if enable_stability_guard
            else ""
        )
        logger.info(
            f"媒体过滤后剩余 {len(kept)} 条（原始 {len(medias)} 条，关键词拦截 {blocked_keyword} 条{guard_text}）"
        )
        self._append_workflow_preview_history(context=context, medias=kept)
        return True, context

    def api_imdb_status(self) -> Response[Dict[str, Any]]:
        return Response(success=True, message="", data=self._get_imdb_status_payload())

    def api_imdb_rebuild(self) -> Response[Dict[str, Any]]:
        started = self._schedule_imdb_dataset_index_build(force=True)
        if started:
            message = "已启动 IMDb 索引重建"
        elif self._imdb_dataset_building:
            message = "IMDb 索引正在构建中"
        else:
            message = "未启动 IMDb 索引重建"
        return Response(
            success=bool(started or self._imdb_dataset_building),
            message=message,
            data={
                "started": started,
                "status": self._get_imdb_status_payload(),
            },
        )

    def api_imdb_unblock(self) -> Response[Dict[str, Any]]:
        self._clear_omdb_block_state()
        self._imdb_rating_cache.clear()
        return Response(
            success=True,
            message="已清除 IMDb 熔断状态",
            data={
                "status": self._get_imdb_status_payload(),
            },
        )

    def get_dashboard_meta(self) -> List[Dict[str, str]]:
        return [{"key": "overview", "name": "全平台低分保护状态"}]

    def get_dashboard(
        self,
        key: str = "",
        user_agent: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], List[dict]]]:
        del user_agent, kwargs
        if key not in ("", "overview"):
            return None
        st = self._get_imdb_status_payload()
        cols = {"cols": 12, "md": 6}
        attrs = {
            "title": "全平台低分保护",
            "subtitle": "评分源、熔断配额与缓存状态",
            "refresh": 60,
            "border": True,
        }
        douban_blocked = bool(st.get("douban_blocked"))
        omdb_blocked = bool(st.get("omdb_blocked"))
        quota_text = (
            f"{st.get('douban_web_quota_used', 0)}/{st.get('douban_web_daily_limit') or '∞'}"
            if st.get("douban_web_fallback_enabled")
            else "关闭"
        )
        elements: List[dict] = [
            {
                "component": "VRow",
                "props": {"dense": True},
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 6, "sm": 3},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": "IMDb 索引"},
                            {"component": "div", "props": {"class": "text-h6"}, "text": str(st.get("dataset_record_count", 0))},
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 6, "sm": 3},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": "列表缓存"},
                            {"component": "div", "props": {"class": "text-h6 text-primary"}, "text": f"{st.get('list_cache_entries', 0)} 条"},
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 6, "sm": 3},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": "豆瓣配额"},
                            {
                                "component": "div",
                                "props": {"class": f"text-h6 {'text-error' if douban_blocked else ''}"},
                                "text": "熔断中" if douban_blocked else quota_text,
                            },
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 6, "sm": 3},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": "OMDb"},
                            {
                                "component": "div",
                                "props": {"class": f"text-h6 {'text-error' if omdb_blocked else 'text-success'}"},
                                "text": "熔断中" if omdb_blocked else "正常",
                            },
                        ],
                    },
                ],
            },
            {
                "component": "VAlert",
                "props": {"type": "warning" if (douban_blocked or omdb_blocked) else "info", "variant": "tonal", "density": "compact", "class": "mt-2"},
                "text": (
                    f"IMDb 数据集：{st.get('dataset_status') or '-'} · "
                    f"豆瓣本地库：{st.get('douban_rating_store_size', 0)} 条 · "
                    f"缓存 TTL：{st.get('list_cache_ttl_seconds', 0)}s"
                ),
            },
        ]
        return cols, attrs, elements

    def get_widgets(self) -> List[Dict[str, Any]]:
        return [
            {
                "key": "overview",
                "name": "评分保护状态",
                "description": "展示 IMDb 索引、豆瓣/OMDb 熔断配额与推荐列表缓存状态",
                "kind": "metrics",
                "refresh": 60,
            }
        ]

    def get_widget_data(self, key: str = "") -> Optional[Dict[str, Any]]:
        if key not in ("", "overview"):
            return None
        st = self._get_imdb_status_payload()
        douban_blocked = bool(st.get("douban_blocked"))
        omdb_blocked = bool(st.get("omdb_blocked"))
        quota_text = (
            f"{st.get('douban_web_quota_used', 0)}/{st.get('douban_web_daily_limit') or '∞'}"
            if st.get("douban_web_fallback_enabled")
            else "关闭"
        )
        record_count = int(st.get("dataset_record_count") or 0)
        cache_enabled = bool(st.get("list_cache_enabled"))
        imdb_tone = (
            "warning" if st.get("dataset_building")
            else ("success" if record_count > 0 else "muted")
        )
        douban_tone = (
            "danger" if douban_blocked
            else ("success" if st.get("douban_web_fallback_enabled") else "muted")
        )
        imdb_metric: Dict[str, Any] = {
            "id": "imdb_records",
            "label": "IMDb 索引",
            "value": str(record_count),
            "tone": imdb_tone,
        }
        if st.get("dataset_building"):
            imdb_metric["subValue"] = "构建中"
        cache_metric: Dict[str, Any] = {
            "id": "list_cache",
            "label": "列表缓存",
            "value": f"{int(st.get('list_cache_entries') or 0)} 条" if cache_enabled else "关闭",
            "tone": "primary" if cache_enabled else "muted",
        }
        if cache_enabled:
            cache_metric["subValue"] = f"TTL {int(st.get('list_cache_ttl_seconds') or 0)}s"
        return {
            "title": "全平台低分保护",
            "subtitle": f"IMDb 来源：{st.get('imdb_source') or 'auto'}",
            "kind": "metrics",
            "metrics": [
                imdb_metric,
                cache_metric,
                {
                    "id": "douban_quota",
                    "label": "豆瓣配额",
                    "value": "熔断中" if douban_blocked else quota_text,
                    "tone": douban_tone,
                },
                {
                    "id": "omdb_state",
                    "label": "OMDb 状态",
                    "value": "熔断中" if omdb_blocked else "正常",
                    "tone": "danger" if omdb_blocked else "success",
                },
            ],
            "items": [
                {
                    "id": "imdb-dataset",
                    "title": "IMDb 数据集",
                    "subtitle": str(st.get("dataset_status") or "-")[:160],
                    "trailing": "构建中" if st.get("dataset_building") else "就绪" if record_count > 0 else "未索引",
                },
                {
                    "id": "douban-store",
                    "title": "豆瓣本地评分库",
                    "subtitle": f"已缓存 {int(st.get('douban_rating_store_size') or 0)} 条评分",
                    "trailing": "熔断" if douban_blocked else "正常",
                },
                {
                    "id": "workflow-guard",
                    "title": "工作流自动过滤",
                    "subtitle": f"阈值 {self._workflow_auto_min_vote_count} 票 / {self._workflow_auto_min_days_since_release} 天",
                    "trailing": "开启" if self._workflow_auto_filter_enable else "关闭",
                },
            ],
            "message": "运行正常" if (st.get("enabled") and not douban_blocked and not omdb_blocked) else (
                "存在熔断状态，请留意配额或手动解除" if (douban_blocked or omdb_blocked) else "插件未启用"
            ),
        }

    def get_agent_tools(self) -> List[Type[Any]]:
        try:
            from app.agent.tools.base import MoviePilotTool
        except Exception:
            return []

        cached = self._agent_tool_classes
        if cached is not None and cached[0] is MoviePilotTool:
            return list(cached[1])

        plugin_ref = weakref.ref(self)

        def _get_active_plugin() -> Optional["MultiRatingsRecommend"]:
            inst = plugin_ref()
            if inst is None or not inst.get_state():
                return None
            return inst

        async def _call_blocking(tool_self: Any, func: Any, *args: Any, **kwargs: Any) -> Any:
            runner = getattr(tool_self, "run_blocking", None)
            if callable(runner):
                return await runner("plugin", func, *args, **kwargs)
            return await asyncio.to_thread(func, *args, **kwargs)

        _sensitive_key_tokens = ("key", "token", "secret", "password", "cookie", "authorization")
        _sensitive_query_tokens = ("key", "token", "secret", "password", "passwd", "cookie", "auth", "sig")
        _url_pattern = re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://[^\s\"'<>]+", re.IGNORECASE)
        _max_redact_depth = 4

        def _redact_query_pairs(query: str, _depth: int = 0) -> Tuple[str, bool]:
            if not query:
                return query, False
            segments = query.split("?")
            if len(segments) > 1:
                changed_any = False
                cleaned_segs: List[str] = []
                for seg in segments:
                    new_seg, seg_changed = _redact_query_pairs(seg, _depth=_depth)
                    cleaned_segs.append(new_seg)
                    changed_any = changed_any or seg_changed
                if not changed_any:
                    return query, False
                return "?".join(cleaned_segs), True
            pairs = parse_qsl(query, keep_blank_values=True)
            changed = False
            cleaned_pairs: List[Tuple[str, str]] = []
            for qk, qv in pairs:
                ql = qk.lower()
                if any(tok in ql for tok in _sensitive_query_tokens):
                    if "=" in qk:
                        key_part = qk.split("=", 1)[0]
                        cleaned_pairs.append((key_part, "[REDACTED]"))
                    else:
                        cleaned_pairs.append((qk, "[REDACTED]"))
                    changed = True
                elif "://" in qk and not qv:
                    redacted_qk = _redact_urls_in_text(qk, _depth=_depth + 1)
                    if redacted_qk != qk:
                        cleaned_pairs.append((redacted_qk, qv))
                        changed = True
                    else:
                        cleaned_pairs.append((qk, qv))
                elif "://" in qv:
                    redacted_qv = _redact_urls_in_text(qv, _depth=_depth + 1)
                    if redacted_qv != qv:
                        cleaned_pairs.append((qk, redacted_qv))
                        changed = True
                    else:
                        cleaned_pairs.append((qk, qv))
                else:
                    cleaned_pairs.append((qk, qv))
            if not changed:
                return query, False
            return urlencode(cleaned_pairs), True

        def _redact_single_url(match: re.Match, _depth: int = 0) -> str:
            raw_url = match.group(0)
            if _depth >= _max_redact_depth:
                return "[REDACTED_URL]" if ("@" in raw_url or "=" in raw_url or "://" in raw_url) else raw_url
            try:
                parts = urlsplit(raw_url)
            except ValueError:
                return "[REDACTED_URL]"
            netloc = parts.netloc
            query = parts.query
            fragment = parts.fragment
            changed = False
            if "@" in netloc:
                _, hostport = netloc.rsplit("@", 1)
                netloc = f"[REDACTED]@{hostport}"
                changed = True
            if query:
                new_query, q_changed = _redact_query_pairs(query, _depth=_depth)
                if q_changed:
                    query = new_query
                    changed = True
            if fragment:
                frag_parts = fragment.split("?")
                frag_changed = False
                if "=" in frag_parts[0] or "%3d" in frag_parts[0].lower():
                    new_head, head_changed = _redact_query_pairs(frag_parts[0], _depth=_depth)
                    if head_changed:
                        frag_parts[0] = new_head
                        frag_changed = True
                elif "://" in frag_parts[0]:
                    new_head = _redact_urls_in_text(frag_parts[0], _depth=_depth + 1)
                    if new_head != frag_parts[0]:
                        frag_parts[0] = new_head
                        frag_changed = True
                for idx in range(1, len(frag_parts)):
                    if "=" in frag_parts[idx] or "%3d" in frag_parts[idx].lower():
                        new_seg, seg_changed = _redact_query_pairs(frag_parts[idx], _depth=_depth)
                        if seg_changed:
                            frag_parts[idx] = new_seg
                            frag_changed = True
                    elif "://" in frag_parts[idx]:
                        new_seg = _redact_urls_in_text(frag_parts[idx], _depth=_depth + 1)
                        if new_seg != frag_parts[idx]:
                            frag_parts[idx] = new_seg
                            frag_changed = True
                if frag_changed:
                    fragment = "?".join(frag_parts)
                    changed = True
            if not changed:
                return raw_url
            return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))

        def _redact_urls_in_text(text: str, _depth: int = 0) -> str:
            if not text or "://" not in text:
                return text
            if _depth >= _max_redact_depth:
                return "[REDACTED_URL]"
            return _url_pattern.sub(lambda m: _redact_single_url(m, _depth=_depth), text)

        def _sanitize_tool_data(value: Any) -> Any:
            if isinstance(value, dict):
                out: Dict[str, Any] = {}
                for k, v in value.items():
                    ks = str(k)
                    kl = ks.lower()
                    if any(tok in kl for tok in _sensitive_key_tokens):
                        continue
                    if ks == "dataset_path":
                        out["dataset_configured"] = bool(v)
                        continue
                    out[ks] = _sanitize_tool_data(v)
                return out
            if isinstance(value, list):
                return [_sanitize_tool_data(item) for item in value]
            if isinstance(value, str):
                return _redact_urls_in_text(value)
            return value

        class MultiRatingsStatusTool(MoviePilotTool):
            _plugin_ref: ClassVar[Optional[weakref.ReferenceType[Any]]] = plugin_ref
            required_channel_scopes: ClassVar[tuple[str, ...]] = ()
            name: str = Field(default="multi_ratings_status", description="查询多平台低分保护状态")
            tags: list[str] = Field(default_factory=lambda: ["read", "plugin", "admin"])
            description: str = Field(
                default="只读查询 MultiRatingsRecommend 的 IMDb 数据集索引、豆瓣/OMDb 熔断配额与推荐列表缓存状态（不含密钥）。",
                description="工具用途说明",
            )
            require_admin: bool = Field(default=True, description="仅管理员可调用")
            args_schema: Type[BaseModel] = Field(default=_MultiRatingsStatusInput, description="输入参数")

            def get_tool_message(self, **kwargs: object) -> Optional[str]:
                del kwargs
                return "查询多平台低分保护运行状态"

            async def run(self, include_diagnostics: bool = False, **kwargs: object) -> str:
                del kwargs
                inst = _get_active_plugin()
                if inst is None:
                    return json.dumps({"success": False, "message": "插件未启用或已重载"}, ensure_ascii=False)
                payload = await _call_blocking(self, inst._get_imdb_status_payload)
                safe_payload = _sanitize_tool_data(payload)
                if include_diagnostics and isinstance(safe_payload, dict):
                    diag = await _call_blocking(self, inst._diagnostic_summary_text)
                    safe_payload["diagnostics"] = _redact_urls_in_text(str(diag))
                return json.dumps({"success": True, "data": safe_payload}, ensure_ascii=False, default=str)

        class MultiRatingsRebuildImdbTool(MoviePilotTool):
            _plugin_ref: ClassVar[Optional[weakref.ReferenceType[Any]]] = plugin_ref
            required_channel_scopes: ClassVar[tuple[str, ...]] = ()
            name: str = Field(default="multi_ratings_rebuild_imdb", description="后台重建 IMDb 数据集索引")
            tags: list[str] = Field(default_factory=lambda: ["write", "plugin", "admin"])
            description: str = Field(
                default="触发 MultiRatingsRecommend 在后台重建本地 IMDb title.ratings SQLite 索引。",
                description="工具用途说明",
            )
            require_admin: bool = Field(default=True, description="仅管理员可调用")
            args_schema: Type[BaseModel] = Field(default=_MultiRatingsEmptyInput, description="输入参数")

            def get_tool_message(self, **kwargs: object) -> Optional[str]:
                del kwargs
                return "触发重建 IMDb 索引"

            async def run(self, **kwargs: object) -> str:
                del kwargs
                inst = _get_active_plugin()
                if inst is None:
                    return json.dumps({"success": False, "message": "插件未启用或已重载"}, ensure_ascii=False)
                resp = await _call_blocking(self, inst.api_imdb_rebuild)
                return json.dumps(
                    {
                        "success": bool(getattr(resp, "success", False)),
                        "message": _redact_urls_in_text(str(getattr(resp, "message", ""))),
                        "data": _sanitize_tool_data(getattr(resp, "data", None)),
                    },
                    ensure_ascii=False,
                    default=str,
                )

        class MultiRatingsUnblockOmdbTool(MoviePilotTool):
            _plugin_ref: ClassVar[Optional[weakref.ReferenceType[Any]]] = plugin_ref
            required_channel_scopes: ClassVar[tuple[str, ...]] = ()
            name: str = Field(default="multi_ratings_unblock_omdb", description="解除 OMDb 熔断并清空 IMDb 内存缓存")
            tags: list[str] = Field(default_factory=lambda: ["write", "plugin", "admin"])
            description: str = Field(
                default="手动清除 MultiRatingsRecommend 的 OMDb 限流熔断状态，并清空 IMDb 评分内存缓存。",
                description="工具用途说明",
            )
            require_admin: bool = Field(default=True, description="仅管理员可调用")
            args_schema: Type[BaseModel] = Field(default=_MultiRatingsEmptyInput, description="输入参数")

            def get_tool_message(self, **kwargs: object) -> Optional[str]:
                del kwargs
                return "解除 OMDb 熔断状态"

            async def run(self, **kwargs: object) -> str:
                del kwargs
                inst = _get_active_plugin()
                if inst is None:
                    return json.dumps({"success": False, "message": "插件未启用或已重载"}, ensure_ascii=False)
                resp = await _call_blocking(self, inst.api_imdb_unblock)
                return json.dumps(
                    {
                        "success": bool(getattr(resp, "success", False)),
                        "message": _redact_urls_in_text(str(getattr(resp, "message", ""))),
                        "data": _sanitize_tool_data(getattr(resp, "data", None)),
                    },
                    ensure_ascii=False,
                    default=str,
                )

        classes: List[Type[Any]] = [
            MultiRatingsStatusTool,
            MultiRatingsRebuildImdbTool,
            MultiRatingsUnblockOmdbTool,
        ]
        self._agent_tool_classes = (MoviePilotTool, classes)
        return list(classes)

    def stop_service(self):
        self._agent_tool_classes = None
        self._db_ready_engine = None
        self._reset_runtime_cache()
        self._trigger_recommend_cache_clear(wait=True)
        self._shared_runner.stop()

    def close(self) -> None:
        """释放插件缓存与后台 asyncio 事件循环。"""
        self.stop_service()

    def _reset_runtime_cache(self):
        self._tmdb_detail_cache.clear()
        self._tmdb_match_cache.clear()
        self._imdb_rating_cache.clear()
        self._douban_info_cache.clear()
        self._douban_web_rating_cache.clear()
        self._douban_blocked_until = 0
        self._douban_block_reason = ""
        self._douban_next_request_at = 0
        self._douban_web_quota_date = ""
        self._douban_web_quota_count = 0
        self._clear_list_result_cache()
        self._list_prewarm_running = False
        self._list_prewarm_thread = None
        self._imdb_blocked_until = 0
        self._imdb_block_reason = ""
        self._imdb_dataset_meta = {}
        self._imdb_dataset_status = "未启用"
        self._imdb_dataset_building = False
        self._imdb_dataset_build_thread = None
        self._imdb_dataset_build_error = ""
        self._external_douban_status = "已配置" if self._enable_external_douban and self._external_douban_url_template else (
            "未配置" if self._enable_external_douban else "未启用"
        )
        self._diagnostic_records.clear()

    @staticmethod
    def _freeze(value: Any) -> Any:
        """将任意参数转换为可哈希、顺序稳定的元组键，区分 bool/int 并稳定排序集合。"""
        if isinstance(value, bool):
            return ("__bool__", value)
        if value is None or isinstance(value, (str, int, float)):
            return value
        if isinstance(value, MediaType):
            return value.value
        if isinstance(value, MediaSource):
            return value.value
        if isinstance(value, dict):
            return tuple(
                (str(k), MultiRatingsRecommend._freeze(v))
                for k, v in sorted(value.items(), key=lambda pair: str(pair[0]))
            )
        if isinstance(value, (list, tuple)):
            return tuple(MultiRatingsRecommend._freeze(item) for item in value)
        if isinstance(value, (set, frozenset)):
            frozen_items = [MultiRatingsRecommend._freeze(item) for item in value]
            return ("__set__", tuple(sorted(frozen_items, key=repr)))
        return str(value)

    def _build_list_cache_key(
        self, method: str, args: Sequence[Any], kwargs: Dict[str, Any]
    ) -> Tuple[Any, ...]:
        page = kwargs.get("page", 1) if kwargs else 1
        rest = (
            tuple(
                (str(k), self._freeze(v))
                for k, v in sorted(
                    ((k, v) for k, v in (kwargs or {}).items() if k != "page"),
                    key=lambda pair: str(pair[0]),
                )
            )
            if kwargs
            else ()
        )
        return (
            method,
            tuple(self._freeze(item) for item in (args or ())),
            ("page", self._freeze(page)),
            rest,
        )

    @staticmethod
    def _serialize_media_items(items: Sequence[MediaInfo]) -> List[dict]:
        result: List[dict] = []
        for media in items or []:
            if isinstance(media, MediaInfo):
                result.append(media.to_dict())
        return result

    @staticmethod
    def _deserialize_media_items(payload: Sequence[dict]) -> Tuple[MediaInfo, ...]:
        items: List[MediaInfo] = []
        for data in payload or []:
            if not isinstance(data, dict):
                continue
            media = MediaInfo()
            media.from_dict(data)
            items.append(media)
        return tuple(items)

    def _clear_list_result_cache(self):
        with self._list_cache_lock:
            self._list_result_cache.clear()

    def _get_list_result_cache(self, cache_key: Tuple[Any, ...]) -> Optional[Tuple[MediaInfo, ...]]:
        if not self._enable_list_result_cache:
            return None
        now = time.time()
        with self._list_cache_lock:
            entry = self._list_result_cache.get(cache_key)
            if not entry:
                return None
            ts = float(entry.get("ts") or 0)
            if now - ts > self._list_cache_ttl_seconds:
                self._list_result_cache.pop(cache_key, None)
                return None
            payload = entry.get("items") or []
        return self._deserialize_media_items(payload)

    def _set_list_result_cache(self, cache_key: Tuple[Any, ...], items: Sequence[MediaInfo]):
        if not self._enable_list_result_cache:
            return
        payload = self._serialize_media_items(items)
        with self._list_cache_lock:
            self._list_result_cache[cache_key] = {
                "ts": time.time(),
                "items": payload,
            }
            if len(self._list_result_cache) > self._LIST_RESULT_CACHE_MAX_ENTRIES:
                oldest = min(self._list_result_cache.items(), key=lambda item: float(item[1].get("ts") or 0))[0]
                self._list_result_cache.pop(oldest, None)

    def _schedule_list_cache_prewarm(self):
        if not self._enabled or not self._enable_list_result_cache or not self._prewarm_list_cache_on_startup:
            return
        if self._list_prewarm_thread and self._list_prewarm_thread.is_alive():
            return
        self._list_prewarm_running = True
        thread = Thread(
            target=self._run_list_cache_prewarm,
            daemon=True,
            name="mp-list-cache-prewarm",
        )
        self._list_prewarm_thread = thread
        thread.start()

    def _run_list_cache_prewarm(self):
        try:
            asyncio.run(self._prewarm_list_cache())
        except Exception as err:
            logger.warning(f"推荐分类缓存预热失败：{err}")
        finally:
            self._list_prewarm_running = False

    async def _prewarm_list_cache(self):
        selected_methods = self._PREWARM_LIST_METHODS[: self._prewarm_list_methods_limit]
        for method in selected_methods:
            try:
                medias = await self._async_call_system_method_excluding_self(method)
                result = await self._build_result(medias)
                cache_key = self._build_list_cache_key(method, (), {})
                self._set_list_result_cache(cache_key, result)
            except Exception as err:
                logger.warning(f"预热分类 {method} 失败：{err}")

    @classmethod
    def _is_music_media(cls, media: Any) -> bool:
        """判断媒体对象是否属于音乐实体，音乐对象不参与影视评分接管。"""
        if media is None:
            return False
        if isinstance(media, MusicInfo):
            return True
        return getattr(media, "type", None) == MediaType.MUSIC

    @classmethod
    def _is_music_request(cls, kwargs: Dict[str, Any]) -> bool:
        """判断识别/搜索请求是否显式面向音乐类型或音乐元数据来源。"""
        if not kwargs:
            return False
        if cls._get_media_type(kwargs.get("mtype")) == MediaType.MUSIC:
            return True
        music_sources = {
            s
            for s in (
                getattr(MediaSource, "MusicBrainz", None),
                getattr(MediaSource, "TheAudioDB", None),
                getattr(MediaSource, "DoubanMusic", None),
            )
            if s is not None
        }
        source = cls._normalize_media_source(kwargs.get("media_source"))
        return source in music_sources

    @staticmethod
    def _filter_callable_kwargs(func: Any, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """按目标模块函数签名过滤额外关键字参数，仅保留可按关键字传递的形参。"""
        if not kwargs:
            return {}
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError):
            return kwargs
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return kwargs
        allowed = {
            name
            for name, param in params.items()
            if param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        return {k: v for k, v in kwargs.items() if k in allowed}

    def _handle_sync_media_item(self, method: str, *args, **kwargs):
        media = self._call_system_method(method, *args, **kwargs)
        if self._is_music_request(kwargs) or self._is_music_media(media):
            return media
        if self._is_missing_media(media):
            media = self._run_async(self._fallback_media_item(media, **kwargs))
        if self._is_missing_media(media) or self._is_music_media(media):
            return media
        candidate = self._clone_media(media)
        try:
            return self._run_async(
                asyncio.wait_for(
                    self._enrich_media(candidate, enrich_context="item"),
                    timeout=self._item_enrich_timeout,
                )
            )
        except asyncio.TimeoutError:
            logger.warning(f"详情补分超时，降级原始详情：{media.title or media.tmdb_id or method}")
        except Exception as err:
            logger.warning(f"详情补分失败，降级原始详情：{media.title or media.tmdb_id or method} - {err}")
        original = self._clone_media(media)
        original.overview = self._strip_rating_overview(original.overview)
        original.tagline = self._fallback_rating_tagline(original)
        return original

    async def _handle_async_media_item(self, method: str, *args, **kwargs):
        media = await self._async_call_system_method(method, *args, **kwargs)
        if self._is_music_request(kwargs) or self._is_music_media(media):
            return media
        if self._is_missing_media(media):
            media = await self._fallback_media_item(media, **kwargs)
        if self._is_missing_media(media) or self._is_music_media(media):
            return media
        candidate = self._clone_media(media)
        try:
            return await asyncio.wait_for(
                self._enrich_media(candidate, enrich_context="item"),
                timeout=self._item_enrich_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(f"详情补分超时，降级原始详情：{media.title or media.tmdb_id or method}")
        except Exception as err:
            logger.warning(f"详情补分失败，降级原始详情：{media.title or media.tmdb_id or method} - {err}")
        original = self._clone_media(media)
        original.overview = self._strip_rating_overview(original.overview)
        original.tagline = self._fallback_rating_tagline(original)
        return original

    def _handle_sync_media_list(self, method: str, *args, **kwargs):
        if self._is_music_request(kwargs):
            medias = self._call_system_method(method, *args, **kwargs)
            return tuple(medias) if isinstance(medias, list) else medias
        cache_key = self._build_list_cache_key(method, args, kwargs)
        cached_result = self._get_list_result_cache(cache_key)
        if cached_result is not None:
            return self._apply_workflow_auto_filter(cached_result, method=method, from_cache=True)
        medias = self._call_system_method(method, *args, **kwargs)
        result = self._run_async(self._build_result(medias))
        if result and all(isinstance(item, MediaInfo) and not self._is_music_media(item) for item in result):
            self._set_list_result_cache(cache_key, result)
        return self._apply_workflow_auto_filter(result, method=method, from_cache=False)

    async def _handle_async_media_list(self, method: str, *args, **kwargs):
        if self._is_music_request(kwargs):
            medias = await self._async_call_system_method(method, *args, **kwargs)
            return tuple(medias) if isinstance(medias, list) else medias
        cache_key = self._build_list_cache_key(method, args, kwargs)
        cached_result = self._get_list_result_cache(cache_key)
        if cached_result is not None:
            return self._apply_workflow_auto_filter(cached_result, method=method, from_cache=True)
        medias = await self._async_call_system_method(method, *args, **kwargs)
        result = await self._build_result(medias)
        if result and all(isinstance(item, MediaInfo) and not self._is_music_media(item) for item in result):
            self._set_list_result_cache(cache_key, result)
        return self._apply_workflow_auto_filter(result, method=method, from_cache=False)

    def _call_system_method(self, method: str, *args, **kwargs):
        result = None
        modules = sorted(self.chain.modulemanager.get_running_modules(method), key=lambda module: module.get_priority())
        for module in modules:
            func = getattr(module, method, None)
            if not func:
                continue
            call_kwargs = self._filter_callable_kwargs(func, kwargs)
            if self._is_empty(result):
                result = func(*args, **call_kwargs)
            elif isinstance(result, list):
                temp = func(*args, **call_kwargs)
                if isinstance(temp, list):
                    result.extend(temp)
            else:
                break
        return result

    async def _async_call_system_method(self, method: str, *args, **kwargs):
        result = None
        modules = sorted(self.chain.modulemanager.get_running_modules(method), key=lambda module: module.get_priority())
        for module in modules:
            func = getattr(module, method, None)
            if not func:
                continue
            call_kwargs = self._filter_callable_kwargs(func, kwargs)
            if self._is_empty(result):
                if inspect.iscoroutinefunction(func):
                    result = await func(*args, **call_kwargs)
                else:
                    result = await run_in_threadpool(func, *args, **call_kwargs)
            elif isinstance(result, list):
                if inspect.iscoroutinefunction(func):
                    temp = await func(*args, **call_kwargs)
                else:
                    temp = await run_in_threadpool(func, *args, **call_kwargs)
                if isinstance(temp, list):
                    result.extend(temp)
            else:
                break
        return result

    async def _async_call_system_method_excluding_self(self, method: str, *args, **kwargs):
        result = None
        modules = sorted(self.chain.modulemanager.get_running_modules(method), key=lambda module: module.get_priority())
        for module in modules:
            if module is self:
                continue
            func = getattr(module, method, None)
            if not func:
                continue
            call_kwargs = self._filter_callable_kwargs(func, kwargs)
            if self._is_empty(result):
                if inspect.iscoroutinefunction(func):
                    result = await func(*args, **call_kwargs)
                else:
                    result = await run_in_threadpool(func, *args, **call_kwargs)
            elif isinstance(result, list):
                if inspect.iscoroutinefunction(func):
                    temp = await func(*args, **call_kwargs)
                else:
                    temp = await run_in_threadpool(func, *args, **call_kwargs)
                if isinstance(temp, list):
                    result.extend(temp)
            else:
                break
        return result

    async def _build_result(self, medias: Optional[Sequence[Any]]) -> Tuple[Any, ...]:
        raw_items = list(medias or [])
        if not raw_items:
            return ()
        items = [
            self._clone_media(media)
            if isinstance(media, MediaInfo) and not self._is_music_media(media)
            else media
            for media in raw_items
        ]
        target_count = min(self._max_items, len(items))
        if target_count:
            semaphore = asyncio.Semaphore(min(self._LIST_ENRICH_CONCURRENCY, target_count))

            async def _enrich_with_limit(index: int) -> Any:
                async with semaphore:
                    original = items[index]
                    if not isinstance(original, MediaInfo) or self._is_music_media(original):
                        return original
                    try:
                        return await asyncio.wait_for(
                            self._enrich_media(original, enrich_context="list"),
                            timeout=self._list_enrich_timeout,
                        )
                    except asyncio.TimeoutError:
                        logger.warning(f"列表补分超时，降级原始评分：{original.title or original.tmdb_id or index}")
                    except Exception as err:
                        logger.warning(f"列表补分失败，降级原始评分：{original.title or original.tmdb_id or index} - {err}")
                    original.overview = self._strip_rating_overview(original.overview)
                    original.tagline = self._fallback_rating_tagline(original)
                    return original

            enriched_items = await asyncio.gather(*(_enrich_with_limit(index) for index in range(target_count)))
            items[:target_count] = enriched_items
        for index in range(target_count, len(items)):
            item = items[index]
            if isinstance(item, MediaInfo) and not self._is_music_media(item):
                item.overview = self._strip_rating_overview(item.overview)
        return tuple(items)

    async def _enrich_media(self, media: MediaInfo, enrich_context: str = "item") -> MediaInfo:
        media.overview = self._strip_rating_overview(media.overview)
        media.tagline = ""

        ratings: Dict[str, float] = {}
        diag_on = self._enable_diagnostics
        diagnostic_notes: List[str] = []
        source_label = self._source_label(media)
        media_source, media_identity = self._media_identity(media)
        imdb_source = getattr(MediaSource, "IMDb", None)
        if not media.imdb_id and imdb_source is not None and media_source == imdb_source and media_identity:
            media.imdb_id = self._normalize_imdb_id(media_identity) or media_identity
        current_rating = self._normalize_rating(media.vote_average)
        if source_label and current_rating is not None:
            ratings[source_label] = current_rating
            if diag_on:
                diagnostic_notes.append(f"初始评分：{source_label} {current_rating:.1f}")
            if source_label == "豆瓣":
                douban_id = media.douban_id or (
                    media_identity if media_source == MediaSource.Douban else None
                )
                if douban_id:
                    self._remember_douban_rating(str(douban_id), current_rating, "初始评分")

        tmdb_detail = await self._resolve_tmdb_detail(media)
        if tmdb_detail:
            tmdb_rating = self._normalize_rating(tmdb_detail.get("vote_average"))
            if tmdb_rating is not None:
                ratings["TMDB"] = tmdb_rating
                if diag_on:
                    diagnostic_notes.append(f"TMDB：{tmdb_rating:.1f}")
            imdb_id = self._extract_imdb_id(tmdb_detail)
            if imdb_id:
                media.imdb_id = imdb_id
        elif diag_on:
            diagnostic_notes.append("TMDB：未补到详情")

        douban_info = None
        if self._enable_douban:
            douban_timeout = (
                self._DOUBAN_ENRICH_TIMEOUT_ITEM
                if str(enrich_context or "").strip().lower() == "item"
                else self._DOUBAN_ENRICH_TIMEOUT_LIST
            )
            try:
                douban_info = await asyncio.wait_for(
                    self._resolve_douban_info(media, enrich_context=enrich_context),
                    timeout=douban_timeout,
                )
            except asyncio.TimeoutError:
                if diag_on:
                    diagnostic_notes.append(f"豆瓣：解析超时（>{douban_timeout:.1f}s），跳过")
                douban_info = None
            if douban_info:
                douban_id = douban_info.get("id")
                if douban_id:
                    self._set_media_source_id(media, MediaSource.Douban, douban_id)
                imdb_id_from_douban = self._extract_douban_imdb_id(douban_info)
                if imdb_id_from_douban and not media.imdb_id:
                    media.imdb_id = imdb_id_from_douban
                    if diag_on:
                        diagnostic_notes.append(f"IMDb ID：来自豆瓣 {imdb_id_from_douban}")
                douban_rating = self._extract_douban_rating(douban_info)
                if douban_rating is not None:
                    ratings["豆瓣"] = douban_rating
                    if diag_on:
                        diagnostic_notes.append(
                            f"豆瓣：{douban_rating:.1f}（{douban_info.get('__mr_source') or '内置'}）"
                        )
                elif diag_on:
                    diagnostic_notes.append(
                        f"豆瓣：已命中 {douban_info.get('__mr_source') or '内置'}，但无评分"
                    )
            elif diag_on:
                diagnostic_notes.append("豆瓣：未匹配到")

        if self._enable_imdb and media.imdb_id:
            imdb_rating = await self._get_imdb_rating(media.imdb_id)
            if imdb_rating is not None:
                ratings["IMDb"] = imdb_rating
                if diag_on:
                    diagnostic_notes.append(f"IMDb：{imdb_rating:.1f}")
            elif diag_on:
                if self._imdb_blocked_until > time.time():
                    diagnostic_notes.append("IMDb：OMDb 限额熔断中")
                elif self._imdb_source in {"auto", "dataset"} and self._imdb_dataset_status in {"未配置数据集路径", "数据集路径不存在"}:
                    diagnostic_notes.append(f"IMDb：数据集不可用（{self._imdb_dataset_status}）")
                else:
                    diagnostic_notes.append("IMDb：未命中")
        elif self._enable_imdb and diag_on:
            diagnostic_notes.append("IMDb：无 imdb_id")

        bangumi_rating = self._extract_bangumi_media_rating(
            media,
            fallback_rating=current_rating if source_label == "Bangumi" else None,
        )
        if bangumi_rating is not None and ratings.get("Bangumi") is None:
            ratings["Bangumi"] = bangumi_rating
            if diag_on:
                diagnostic_notes.append(f"Bangumi：{bangumi_rating:.1f}")

        if not ratings:
            if diag_on:
                self._record_diagnostic(media, ratings, None, diagnostic_notes)
            return media

        primary_rating = self._select_primary_rating(ratings)
        display_ratings = self._display_ratings(ratings)
        if primary_rating is not None:
            media.vote_average = primary_rating
        media.tagline = self._merge_rating_tagline(display_ratings)
        if diag_on:
            if primary_rating is not None:
                diagnostic_notes.append(f"主评分：{primary_rating:.1f}")
            self._record_diagnostic(media, ratings, primary_rating, diagnostic_notes)
        return media

    async def _resolve_tmdb_detail(self, media: MediaInfo) -> Optional[dict]:
        media_type = self._get_media_type(media.type)
        media_source, media_id = self._media_identity(media)
        tmdb_id = getattr(media, "tmdb_id", None)
        if not tmdb_id and media_source == MediaSource.TMDB:
            tmdb_id = media_id
        if tmdb_id:
            return await self._get_tmdb_detail(int(tmdb_id), media_type)

        matched_tmdb = None
        douban_id = getattr(media, "douban_id", None)
        if not douban_id and media_source == MediaSource.Douban:
            douban_id = media_id
        bangumi_id = getattr(media, "bangumi_id", None)
        if not bangumi_id and media_source == MediaSource.Bangumi:
            bangumi_id = media_id
        if douban_id:
            matched_tmdb = await self._get_tmdbinfo_by_doubanid(
                str(douban_id), media_type, season=media.season
            )
        elif bangumi_id:
            matched_tmdb = await self._get_tmdbinfo_by_bangumiid(
                int(bangumi_id), media_type, season=media.season
            )
        elif (anilist_source := getattr(MediaSource, "AniList", None)) is not None and media_source == anilist_source and media_id:
            matched_tmdb = await self._get_tmdbinfo_by_anilistid(
                str(media_id), media_type, season=media.season
            )
        if not matched_tmdb:
            matched_tmdb = await self._match_tmdbinfo_by_title(media)

        if not matched_tmdb:
            return None

        tmdb_id = matched_tmdb.get("id")
        if tmdb_id:
            self._set_media_source_id(media, MediaSource.TMDB, tmdb_id)
            return await self._get_tmdb_detail(int(tmdb_id), media_type)
        return matched_tmdb

    async def _fallback_media_item(self, media: Optional[MediaInfo], **kwargs) -> Optional[MediaInfo]:
        current = self._clone_media(media) if isinstance(media, MediaInfo) else MediaInfo()
        media_type = self._get_media_type(kwargs.get("mtype") or current.type)
        kw_source, kw_id = self._resolve_identity_pair(
            media_source=kwargs.get("media_source"),
            media_id=kwargs.get("media_id"),
        )
        media_source, media_id = self._media_identity(current)
        if not media_source and kw_source and kw_id:
            media_source, media_id = kw_source, kw_id
        douban_id = kwargs.get("doubanid") or getattr(current, "douban_id", None)
        if not douban_id and media_source == MediaSource.Douban:
            douban_id = media_id
        if not douban_id and kw_source == MediaSource.Douban:
            douban_id = kw_id
        bangumi_id = kwargs.get("bangumiid") or getattr(current, "bangumi_id", None)
        if not bangumi_id and media_source == MediaSource.Bangumi:
            bangumi_id = media_id
        if not bangumi_id and kw_source == MediaSource.Bangumi:
            bangumi_id = kw_id

        if douban_id:
            douban_info = await self._get_douban_info_by_id(str(douban_id), media_type, current)
            if douban_info:
                current.set_douban_info(douban_info)
                if media_type and not current.type:
                    current.type = media_type
                return current
            matched_tmdb = await self._get_tmdbinfo_by_doubanid(
                str(douban_id), media_type, season=current.season
            )
            if matched_tmdb:
                tmdb_id = matched_tmdb.get("id")
                matched_type = media_type or self._get_media_type(matched_tmdb.get("media_type"))
                detail = await self._get_tmdb_detail(int(tmdb_id), matched_type) if tmdb_id else matched_tmdb
                if detail:
                    fallback = MediaInfo(tmdb_info=detail)
                    self._set_media_source_id(fallback, MediaSource.Douban, douban_id)
                    return fallback

        if bangumi_id:
            bangumi_info = await self._media_chain.async_bangumi_info(bangumiid=int(bangumi_id))
            if bangumi_info:
                current.set_bangumi_info(bangumi_info)
                return current

        return media

    async def _resolve_douban_info(self, media: MediaInfo, enrich_context: str = "item") -> Optional[dict]:
        media_type = self._get_media_type(media.type)
        allow_web_fallback = self._should_use_douban_web_fallback(enrich_context=enrich_context)
        media_source, media_id = self._media_identity(media)
        douban_info = None
        douban_id = getattr(media, "douban_id", None)
        if not douban_id and media_source == MediaSource.Douban:
            douban_id = media_id
        if douban_id:
            douban_info = await self._get_douban_info_by_id(
                str(douban_id),
                media_type,
                media,
                allow_web_fallback=allow_web_fallback,
                enrich_context=enrich_context,
            )
            if douban_info and self._extract_douban_rating(douban_info) is not None:
                return douban_info

        tmdb_id = getattr(media, "tmdb_id", None)
        if not tmdb_id and media_source == MediaSource.TMDB:
            tmdb_id = media_id
        bangumi_id = getattr(media, "bangumi_id", None)
        if not bangumi_id and media_source == MediaSource.Bangumi:
            bangumi_id = media_id
        if tmdb_id:
            douban_info = self._prefer_douban_info(
                douban_info,
                await self._get_doubaninfo_by_tmdbid(
                    int(tmdb_id), media_type, season=media.season
                ),
            )
        elif bangumi_id:
            douban_info = self._prefer_douban_info(
                douban_info,
                await self._get_doubaninfo_by_bangumiid(
                    int(bangumi_id), media_type, season=media.season
                ),
            )
        if (not douban_info or self._extract_douban_rating(douban_info) is None) and (
            media.imdb_id or self._candidate_titles(media)
        ):
            douban_info = self._prefer_douban_info(
                douban_info,
                await self._match_douban_info(
                    media,
                    media.imdb_id,
                    allow_web_fallback=allow_web_fallback,
                    enrich_context=enrich_context,
                ),
            )
        douban_id = douban_info.get("id") if douban_info else None
        if douban_id and self._extract_douban_rating(douban_info) is None:
            detail = await self._get_douban_info_by_id(
                str(douban_id),
                media_type,
                media,
                allow_web_fallback=allow_web_fallback,
                enrich_context=enrich_context,
            )
            if detail:
                douban_info = detail

        return douban_info

    async def _get_tmdb_detail(self, tmdb_id: int, media_type: Optional[MediaType]) -> Optional[dict]:
        if not tmdb_id or not media_type:
            return None
        cache_key = (media_type.value, int(tmdb_id))
        if cache_key in self._tmdb_detail_cache:
            return self._tmdb_detail_cache[cache_key]
        detail = await self._media_chain.async_tmdb_info(tmdbid=int(tmdb_id), mtype=media_type)
        self._tmdb_detail_cache[cache_key] = detail
        return detail

    async def _get_tmdbinfo_by_doubanid(
        self,
        douban_id: str,
        media_type: Optional[MediaType],
        season: Optional[int] = None,
    ) -> Optional[dict]:
        cache_key = (
            "douban",
            str(douban_id),
            f"{media_type.value if media_type else ''}:{season or ''}",
        )
        if cache_key in self._tmdb_match_cache:
            return self._tmdb_match_cache[cache_key]
        info = await self._media_chain.async_convert_media_identity(
            target_source=MediaSource.TMDB,
            media_source=MediaSource.Douban,
            media_id=str(douban_id),
            mtype=media_type,
            season=season,
        )
        self._tmdb_match_cache[cache_key] = info
        return info

    async def _get_tmdbinfo_by_bangumiid(
        self,
        bangumi_id: int,
        media_type: Optional[MediaType] = None,
        season: Optional[int] = None,
    ) -> Optional[dict]:
        cache_key = ("bangumi", str(bangumi_id), f"{media_type.value if media_type else ''}:{season or ''}")
        if cache_key in self._tmdb_match_cache:
            return self._tmdb_match_cache[cache_key]
        info = await self._media_chain.async_convert_media_identity(
            target_source=MediaSource.TMDB,
            media_source=MediaSource.Bangumi,
            media_id=str(bangumi_id),
            mtype=media_type,
            season=season,
        )
        self._tmdb_match_cache[cache_key] = info
        return info

    async def _get_tmdbinfo_by_anilistid(
        self,
        anilist_id: str,
        media_type: Optional[MediaType] = None,
        season: Optional[int] = None,
    ) -> Optional[dict]:
        cache_key = ("anilist", str(anilist_id), f"{media_type.value if media_type else ''}:{season or ''}")
        if cache_key in self._tmdb_match_cache:
            return self._tmdb_match_cache[cache_key]
        info = await self._media_chain.async_convert_media_identity(
            target_source=MediaSource.TMDB,
            media_source=MediaSource.AniList,
            media_id=str(anilist_id),
            mtype=media_type,
            season=season,
        )
        self._tmdb_match_cache[cache_key] = info
        return info

    async def _match_tmdbinfo_by_title(self, media: MediaInfo) -> Optional[dict]:
        media_type = self._get_media_type(media.type)
        if not media_type:
            return None
        names = self._candidate_titles(media)
        if not names:
            return None
        cache_key = ("title", "|".join(names), str(media.year or ""), media_type.value)
        if cache_key in self._tmdb_match_cache:
            return self._tmdb_match_cache[cache_key]
        info = None
        for name in names:
            info = await self._media_chain.async_match_tmdbinfo(
                name=name,
                mtype=media_type,
                year=media.year,
                season=media.season,
            )
            if info:
                break
        self._tmdb_match_cache[cache_key] = info
        return info

    async def _get_doubaninfo_by_tmdbid(
        self,
        tmdb_id: int,
        media_type: Optional[MediaType],
        season: Optional[int] = None,
    ) -> Optional[dict]:
        cache_key = (
            "tmdb",
            str(tmdb_id),
            f"{media_type.value if media_type else ''}:{season or ''}",
        )
        if cache_key in self._douban_info_cache:
            return self._douban_info_cache[cache_key]
        if self._is_douban_blocked():
            self._douban_info_cache[cache_key] = None
            return None
        info = self._annotate_douban_info(
            await self._call_douban_service(
                f"豆瓣TMDB映射:{tmdb_id}",
                lambda: self._media_chain.async_convert_media_identity(
                    target_source=MediaSource.Douban,
                    media_source=MediaSource.TMDB,
                    media_id=str(tmdb_id),
                    mtype=media_type,
                    season=season,
                ),
            ),
            "TMDB映射",
        )
        info = self._enrich_with_cached_douban_rating(info)
        self._remember_douban_rating_from_info(info)
        self._douban_info_cache[cache_key] = info
        return info

    async def _get_doubaninfo_by_bangumiid(
        self,
        bangumi_id: int,
        media_type: Optional[MediaType] = None,
        season: Optional[int] = None,
    ) -> Optional[dict]:
        cache_key = (
            "bangumi",
            str(bangumi_id),
            f"{media_type.value if media_type else ''}:{season or ''}",
        )
        if cache_key in self._douban_info_cache:
            return self._douban_info_cache[cache_key]
        if self._is_douban_blocked():
            self._douban_info_cache[cache_key] = None
            return None
        info = self._annotate_douban_info(
            await self._call_douban_service(
                f"豆瓣Bangumi映射:{bangumi_id}",
                lambda: self._media_chain.async_convert_media_identity(
                    target_source=MediaSource.Douban,
                    media_source=MediaSource.Bangumi,
                    media_id=str(bangumi_id),
                    mtype=media_type,
                    season=season,
                ),
            ),
            "Bangumi映射",
        )
        info = self._enrich_with_cached_douban_rating(info)
        self._remember_douban_rating_from_info(info)
        self._douban_info_cache[cache_key] = info
        return info

    async def _get_douban_info_by_id(
        self,
        douban_id: str,
        media_type: Optional[MediaType],
        media: Optional[MediaInfo] = None,
        allow_web_fallback: bool = True,
        enrich_context: str = "item",
    ) -> Optional[dict]:
        cache_key = ("id", str(douban_id), media_type.value if media_type else "")
        if cache_key in self._douban_info_cache:
            return self._douban_info_cache[cache_key]
        cached_info = self._build_cached_douban_info(str(douban_id))
        info = cached_info

        if not self._is_douban_blocked():
            detail_info = self._annotate_douban_info(
                await self._call_douban_service(
                    f"豆瓣详情:{douban_id}",
                    lambda: self._media_chain.async_douban_info(
                        doubanid=str(douban_id),
                        mtype=media_type,
                        raise_exception=False,
                    ),
                ),
                "内置详情",
            )
            info = self._prefer_douban_info(info, detail_info)
            if not detail_info and media_type:
                fallback_key = ("id", str(douban_id), "")
                if fallback_key in self._douban_info_cache:
                    info = self._prefer_douban_info(info, self._douban_info_cache[fallback_key])
                else:
                    fallback_info = self._annotate_douban_info(
                        await self._call_douban_service(
                            f"豆瓣详情(无类型):{douban_id}",
                            lambda: self._media_chain.async_douban_info(
                                doubanid=str(douban_id),
                                mtype=None,
                                raise_exception=False,
                            ),
                        ),
                        "内置详情",
                    )
                    self._douban_info_cache[fallback_key] = fallback_info
                    info = self._prefer_douban_info(info, fallback_info)

            if not info or self._extract_douban_rating(info) is None:
                recognized = await self._async_call_system_method_excluding_self(
                    "async_recognize_media",
                    media_source=MediaSource.Douban,
                    media_id=str(douban_id),
                    mtype=media_type,
                    cache=False,
                )
                recognized_info = self._annotate_douban_info(
                    getattr(recognized, "douban_info", None) if recognized else None,
                    "豆瓣识别",
                )
                info = self._prefer_douban_info(info, recognized_info)

            if (not info or self._extract_douban_rating(info) is None) and allow_web_fallback:
                web_rating = await self._get_douban_web_rating_by_id(
                    str(douban_id),
                    enrich_context=enrich_context,
                )
                if web_rating is not None:
                    base = dict(info or {})
                    base["id"] = str(base.get("id") or douban_id)
                    rating = base.get("rating") if isinstance(base.get("rating"), dict) else {}
                    rating["value"] = web_rating
                    base["rating"] = rating
                    info = self._annotate_douban_info(base, "豆瓣网页")
        if (not info or self._extract_douban_rating(info) is None) and cached_info:
            info = self._prefer_douban_info(info, cached_info)
        if (not info or self._extract_douban_rating(info) is None) and self._enable_external_douban:
            external_info = await self._get_external_douban_info_by_id(str(douban_id), media_type, media)
            info = self._prefer_douban_info(info, external_info)
        if info and not info.get("id"):
            info["id"] = str(douban_id)
        self._remember_douban_rating_from_info(info)
        self._douban_info_cache[cache_key] = info
        return info

    async def _get_douban_web_rating_by_id(self, douban_id: str, enrich_context: str = "item") -> Optional[float]:
        douban_id = str(douban_id or "").strip()
        if not douban_id:
            return None
        if douban_id in self._douban_web_rating_cache:
            return self._douban_web_rating_cache[douban_id]
        cached_info = self._build_cached_douban_info(douban_id)
        cached_rating = self._extract_douban_rating(cached_info)
        if cached_rating is not None:
            self._douban_web_rating_cache[douban_id] = cached_rating
            return cached_rating
        if self._is_recent_douban_web_miss(douban_id):
            self._douban_web_rating_cache[douban_id] = None
            return None
        if not self._should_use_douban_web_fallback(enrich_context=enrich_context):
            self._douban_web_rating_cache[douban_id] = cached_rating
            return cached_rating
        if self._is_douban_blocked():
            self._douban_web_rating_cache[douban_id] = cached_rating
            return cached_rating
        if not self._try_consume_douban_web_quota():
            self._douban_web_rating_cache[douban_id] = cached_rating
            return cached_rating
        await self._wait_douban_slot()
        url = f"https://movie.douban.com/subject/{douban_id}/"
        try:
            html = await AsyncRequestUtils(
                timeout=8,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/122.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "referer": "https://movie.douban.com/",
                },
                cookies=self._douban_web_cookie or None,
            ).get(url)
            if not html:
                if cached_rating is not None:
                    self._douban_web_rating_cache[douban_id] = cached_rating
                    return cached_rating
                self._mark_douban_web_miss(douban_id)
                self._douban_web_rating_cache[douban_id] = None
                return None
            if self._is_douban_block_message(html):
                self._trip_douban_block(f"豆瓣网页:{douban_id}")
                self._douban_web_rating_cache[douban_id] = cached_rating
                return cached_rating
            rating = self._extract_douban_rating_from_html(html)
            if rating is not None:
                self._remember_douban_rating(douban_id, rating, "豆瓣网页")
                self._clear_douban_web_miss(douban_id)
            else:
                self._mark_douban_web_miss(douban_id)
            self._douban_web_rating_cache[douban_id] = rating
            return rating
        except Exception as err:
            if self._is_douban_block_message(str(err)):
                self._trip_douban_block(f"豆瓣网页:{douban_id}：{err}")
            else:
                logger.warning(f"豆瓣网页评分获取失败：{douban_id} - {err}")
                self._mark_douban_web_miss(douban_id)
            self._douban_web_rating_cache[douban_id] = cached_rating
            return cached_rating

    @classmethod
    def _extract_douban_rating_from_html(cls, html: str) -> Optional[float]:
        text = str(html or "")
        patterns = (
            r'property="v:average">\\s*([0-9]+(?:\\.[0-9]+)?)\\s*<',
            r'"ratingValue"\\s*:\\s*"([0-9]+(?:\\.[0-9]+)?)"',
            r'class="rating_num"[^>]*>\\s*([0-9]+(?:\\.[0-9]+)?)\\s*<',
        )
        for pattern in patterns:
            matched = re.search(pattern, text, flags=re.IGNORECASE)
            if matched:
                return cls._normalize_rating(matched.group(1))
        return None

    async def _match_douban_info(
        self,
        media: MediaInfo,
        imdb_id: Optional[str],
        allow_web_fallback: bool = True,
        enrich_context: str = "item",
    ) -> Optional[dict]:
        titles = self._candidate_titles(media)
        cache_key = (
            "match",
            imdb_id or "",
            "|".join(titles),
            str(media.year or ""),
            str(media.season or ""),
            self._get_media_type(media.type).value if self._get_media_type(media.type) else "",
        )
        if cache_key in self._douban_info_cache:
            return self._douban_info_cache[cache_key]
        if self._is_douban_blocked():
            self._douban_info_cache[cache_key] = None
            return None
        info = None
        media_type = self._get_media_type(media.type)
        for title in titles or [media.title or ""]:
            attempts = self._build_douban_match_attempts(
                title=title or media.title or "",
                media_type=media_type,
                year=media.year,
                season=media.season,
                imdb_id=imdb_id,
            )
            for attempt in attempts:
                matched = await self._call_douban_service(
                    f"豆瓣匹配:{attempt['title']}",
                    lambda attempt=attempt: self._media_chain.async_match_doubaninfo(
                        name=attempt["title"],
                        imdbid=attempt["imdbid"],
                        mtype=attempt["media_type"],
                        year=attempt["year"],
                        season=attempt["season"],
                        raise_exception=False,
                    ),
                )
                matched = self._annotate_douban_info(matched, attempt["source"])
                matched = self._enrich_with_cached_douban_rating(matched)
                douban_id = matched.get("id") if matched else None
                if douban_id:
                    detail = await self._get_douban_info_by_id(
                        str(douban_id),
                        media_type,
                        media,
                        allow_web_fallback=allow_web_fallback,
                        enrich_context=enrich_context,
                    )
                    if detail:
                        if not detail.get("id"):
                            detail["id"] = str(douban_id)
                        matched = self._prefer_douban_info(matched, detail)
                info = self._prefer_douban_info(info, matched)
                self._remember_douban_rating_from_info(info)
                if info and self._extract_douban_rating(info) is not None:
                    self._douban_info_cache[cache_key] = info
                    return info
        self._douban_info_cache[cache_key] = info
        return info

    @staticmethod
    def _build_douban_match_attempts(
        title: str,
        media_type: Optional[MediaType],
        year: Optional[str],
        season: Optional[int],
        imdb_id: Optional[str],
    ) -> List[Dict[str, Any]]:
        attempts: List[Dict[str, Any]] = []
        normalized_title = str(title or "").strip()
        if not normalized_title:
            return attempts

        def add_attempt(
            source: str,
            imdb_value: Optional[str],
            year_value: Optional[str],
            season_value: Optional[int],
        ) -> None:
            key = (normalized_title, imdb_value or "", year_value or "", season_value or 0, media_type.value if media_type else "")
            if any(item.get("_key") == key for item in attempts):
                return
            attempts.append(
                {
                    "_key": key,
                    "title": normalized_title,
                    "imdbid": imdb_value,
                    "media_type": media_type,
                    "year": year_value,
                    "season": season_value,
                    "source": source,
                }
            )

        add_attempt(f"标题匹配:{normalized_title}", imdb_id, year, season)
        add_attempt(f"标题匹配(无IMDb):{normalized_title}", None, year, season)
        add_attempt(f"标题宽松:{normalized_title}", None, year, None)
        add_attempt(f"标题宽松(无年份):{normalized_title}", None, None, None)
        for attempt in attempts:
            attempt.pop("_key", None)
        return attempts

    async def _get_external_douban_info_by_id(
        self,
        douban_id: str,
        media_type: Optional[MediaType],
        media: Optional[MediaInfo] = None,
    ) -> Optional[dict]:
        cache_key = ("external", str(douban_id), media_type.value if media_type else "")
        if cache_key in self._douban_info_cache:
            return self._douban_info_cache[cache_key]
        if not self._enable_external_douban or not self._external_douban_url_template:
            self._external_douban_status = "未配置"
            self._douban_info_cache[cache_key] = None
            return None
        media_type_value = media_type.value if media_type else ""
        try:
            title = media.title if media else ""
            year = media.year if media else ""
            url = self._external_douban_url_template.format(
                douban_id=str(douban_id),
                media_type=media_type_value,
                title=quote_plus(str(title or "")),
                year=quote_plus(str(year or "")),
            )
        except Exception as err:
            self._external_douban_status = f"模板错误：{err}"
            logger.warning(f"外部豆瓣 URL 模板错误：{err}")
            self._douban_info_cache[cache_key] = None
            return None
        try:
            payload = await AsyncRequestUtils(timeout=8).get_json(url)
            info = self._normalize_external_douban_info(payload, douban_id)
            info = self._enrich_with_cached_douban_rating(info)
            if info:
                self._external_douban_status = "已配置且可用"
                self._remember_douban_rating_from_info(info)
                self._douban_info_cache[cache_key] = info
                return info
            self._external_douban_status = "已配置但未返回有效详情"
        except Exception as err:
            self._external_douban_status = f"最近错误：{err}"
            logger.warning(f"外部豆瓣详情请求失败：{douban_id} - {err}")
        self._douban_info_cache[cache_key] = None
        return None

    def _normalize_external_douban_info(self, payload: Any, douban_id: str) -> Optional[dict]:
        data = payload
        visited = set()
        while isinstance(data, dict):
            next_data = None
            for key in ("data", "result", "subject", "item"):
                value = data.get(key)
                if value and id(value) not in visited:
                    next_data = value
                    visited.add(id(value))
                    break
            if next_data is None:
                break
            data = next_data
        if isinstance(data, list):
            if not data:
                return None
            rated_item = None
            for item in data:
                normalized = self._normalize_external_douban_info(item, douban_id)
                if normalized and self._extract_douban_rating(normalized) is not None:
                    rated_item = normalized
                    break
            if rated_item:
                return rated_item
            data = data[0]
        if not isinstance(data, dict):
            return None
        info = dict(data)
        if not info.get("id"):
            info["id"] = str(info.get("douban_id") or douban_id)
        rating = info.get("rating")
        if isinstance(rating, (int, float, str)):
            normalized = self._normalize_rating(rating)
            info["rating"] = {"value": normalized} if normalized is not None else {}
        elif isinstance(rating, dict):
            if "value" not in rating:
                for key in ("average", "score", "rating"):
                    normalized = self._normalize_rating(rating.get(key))
                    if normalized is not None:
                        info["rating"] = {"value": normalized}
                        break
        else:
            for key in ("score", "average_rating", "average"):
                normalized = self._normalize_rating(info.get(key))
                if normalized is not None:
                    info["rating"] = {"value": normalized}
                    break
        if not info.get("title") and info.get("name"):
            info["title"] = info.get("name")
        if not info.get("original_title") and info.get("original_name"):
            info["original_title"] = info.get("original_name")
        if not info.get("intro") and info.get("summary"):
            info["intro"] = info.get("summary")
        if not info.get("pubdate") and info.get("release_date"):
            info["pubdate"] = [info.get("release_date")]
        if not info.get("countries") and info.get("country"):
            country = info.get("country")
            info["countries"] = country if isinstance(country, list) else [country]
        if not info.get("genres") and info.get("genre"):
            genre = info.get("genre")
            info["genres"] = genre if isinstance(genre, list) else [genre]
        if not info.get("durations") and info.get("duration"):
            duration = info.get("duration")
            info["durations"] = duration if isinstance(duration, list) else [duration]
        return self._annotate_douban_info(info, "外部API")

    async def _get_imdb_rating(self, imdb_id: str) -> Optional[float]:
        if not imdb_id:
            return None
        if self._imdb_blocked_until and self._imdb_blocked_until <= time.time():
            self._clear_omdb_block_state()
        if imdb_id in self._imdb_rating_cache:
            return self._imdb_rating_cache[imdb_id]
        if self._imdb_source in {"auto", "dataset"}:
            dataset_rating = await self._get_imdb_rating_from_dataset(imdb_id)
            if dataset_rating is not None:
                self._imdb_rating_cache[imdb_id] = dataset_rating
                return dataset_rating
            if self._imdb_source == "dataset":
                return None
        if not self._omdb_api_key:
            return None
        if self._imdb_blocked_until > time.time():
            return None
        data = await AsyncRequestUtils(timeout=10).get_json(
            "https://www.omdbapi.com/",
            params={
                "i": imdb_id,
                "apikey": self._omdb_api_key,
            },
        )
        rating = None
        if data and data.get("Response") == "True":
            rating = self._normalize_rating(data.get("imdbRating"))
            if rating is not None:
                self._imdb_rating_cache[imdb_id] = rating
                return rating
        elif data and data.get("Error"):
            error_message = str(data.get("Error"))
            if "limit" in error_message.lower():
                self._set_omdb_block_state(time.time() + 12 * 3600, error_message)
                logger.warning(f"IMDb 评分接口已触发限额熔断：{error_message}")
        # Do not cache OMDb misses/limit errors as None.
        # This avoids stale miss cache keeping IMDb score empty after quota recovers.
        return rating

    async def _get_imdb_rating_from_dataset(self, imdb_id: str) -> Optional[float]:
        if not imdb_id:
            return None
        if imdb_id in self._imdb_rating_cache:
            return self._imdb_rating_cache[imdb_id]
        if not self._imdb_ratings_path:
            self._imdb_dataset_status = "未配置数据集路径"
            return None
        return await run_in_threadpool(self._lookup_imdb_rating_from_dataset, imdb_id)

    def _lookup_imdb_rating_from_dataset(self, imdb_id: str) -> Optional[float]:
        dataset_path = self._get_imdb_dataset_source_path()
        if not dataset_path:
            self._imdb_dataset_status = "数据集路径不存在"
            return None
        try:
            db_path = self._get_imdb_dataset_db_path()
            meta = self._load_imdb_dataset_meta()
            if db_path.exists() and meta and self._is_imdb_dataset_meta_current(meta, dataset_path):
                self._imdb_dataset_meta = meta
                self._imdb_dataset_status = f"已索引 {meta.get('record_count', 0)} 条"
            else:
                if self._imdb_dataset_building:
                    self._imdb_dataset_status = "正在建立索引"
                    return None
                db_path = self._ensure_imdb_dataset_index(dataset_path)
            if not db_path or not db_path.exists():
                self._imdb_dataset_status = "数据集索引不可用"
                return None
            with sqlite3.connect(db_path) as conn:
                row = conn.execute(
                    "SELECT average_rating FROM ratings WHERE imdb_id = ?",
                    (imdb_id,),
                ).fetchone()
            if row:
                rating = self._normalize_rating(row[0])
                self._imdb_rating_cache[imdb_id] = rating
                return rating
            return None
        except Exception as err:
            self._imdb_dataset_status = f"索引失败：{err}"
            logger.error(f"IMDb 数据集查询失败：{err}")
            return None

    def _refresh_imdb_dataset_status(self):
        if not self._enable_imdb:
            self._imdb_dataset_status = "未启用"
            return
        if self._imdb_source == "omdb":
            self._imdb_dataset_status = "未使用"
            return
        source_path = self._get_imdb_dataset_source_path()
        if not source_path:
            self._imdb_dataset_status = "未配置数据集路径"
            return
        meta = self._load_imdb_dataset_meta()
        if meta and self._is_imdb_dataset_meta_current(meta, source_path):
            self._imdb_dataset_meta = meta
            self._imdb_dataset_status = f"已索引 {meta.get('record_count', 0)} 条"
        else:
            self._imdb_dataset_status = "待建立索引"

    def _schedule_imdb_dataset_index_build(self, force: bool = False) -> bool:
        if not self._enable_imdb or self._imdb_source == "omdb":
            return False
        source_path = self._get_imdb_dataset_source_path()
        if not source_path:
            return False
        with self._imdb_dataset_schedule_lock:
            if not force:
                meta = self._load_imdb_dataset_meta()
                if meta and self._is_imdb_dataset_meta_current(meta, source_path):
                    self._imdb_dataset_meta = meta
                    self._imdb_dataset_status = f"已索引 {meta.get('record_count', 0)} 条"
                    return False
            if self._imdb_dataset_building and self._imdb_dataset_build_thread and self._imdb_dataset_build_thread.is_alive():
                return False
            self._imdb_dataset_building = True
            self._imdb_dataset_build_error = ""
            self._imdb_dataset_status = "正在建立索引"
            thread = Thread(
                target=self._run_imdb_dataset_index_build,
                args=(source_path, force),
                daemon=True,
                name="mp-imdb-index",
            )
            self._imdb_dataset_build_thread = thread
            try:
                thread.start()
            except Exception as err:
                self._imdb_dataset_building = False
                self._imdb_dataset_build_thread = None
                self._imdb_dataset_build_error = str(err)
                self._imdb_dataset_status = f"索引失败：{err}"
                raise
            return True

    def _run_imdb_dataset_index_build(self, source_path: Path, force: bool):
        try:
            self._ensure_imdb_dataset_index(source_path, force=force)
        except Exception as err:
            self._imdb_dataset_build_error = str(err)
            self._imdb_dataset_status = f"索引失败：{err}"
            logger.error(f"IMDb 数据集后台建索引失败：{err}")
        finally:
            with self._imdb_dataset_schedule_lock:
                self._imdb_dataset_building = False
            if not self._imdb_dataset_build_error:
                self._refresh_imdb_dataset_status()

    def _get_imdb_dataset_source_path(self) -> Optional[Path]:
        if not self._imdb_ratings_path:
            return None
        dataset_path = Path(self._imdb_ratings_path).expanduser()
        if dataset_path.exists() and dataset_path.is_file():
            return dataset_path
        return None

    def _get_imdb_dataset_db_path(self) -> Path:
        return self.get_data_path() / "imdb_ratings.sqlite3"

    def _get_imdb_dataset_meta_path(self) -> Path:
        return self.get_data_path() / "imdb_ratings_meta.json"

    def _load_imdb_dataset_meta(self) -> Dict[str, Any]:
        meta_path = self._get_imdb_dataset_meta_path()
        if not meta_path.exists():
            return {}
        try:
            return json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_imdb_dataset_meta(self, meta: Dict[str, Any]):
        self._get_imdb_dataset_meta_path().write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _load_douban_block_state(self):
        data = self.get_data(self._DOUBAN_BLOCK_STATE_KEY) or {}
        blocked_until = float(data.get("blocked_until") or 0)
        if blocked_until > time.time():
            self._douban_blocked_until = blocked_until
            self._douban_block_reason = str(data.get("reason") or "命中豆瓣风控")
            return
        self._clear_douban_block_state()

    def _set_douban_block_state(self, blocked_until: float, reason: str):
        reason_text = str(reason or "").strip() or "命中豆瓣风控"
        self._douban_blocked_until = blocked_until
        self._douban_block_reason = reason_text
        self.save_data(
            self._DOUBAN_BLOCK_STATE_KEY,
            {
                "blocked_until": blocked_until,
                "reason": reason_text,
            },
        )

    def _clear_douban_block_state(self):
        self._douban_blocked_until = 0
        self._douban_block_reason = ""
        self.del_data(self._DOUBAN_BLOCK_STATE_KEY)

    def _is_douban_blocked(self) -> bool:
        if self._douban_blocked_until and self._douban_blocked_until <= time.time():
            self._clear_douban_block_state()
            return False
        return self._douban_blocked_until > time.time()

    @classmethod
    def _is_douban_block_message(cls, text: str) -> bool:
        lowered = str(text or "").strip().lower()
        if not lowered:
            return False
        compact = lowered.replace(" ", "")
        for marker in cls._DOUBAN_BLOCK_MARKERS:
            marker_lower = marker.lower()
            marker_compact = marker_lower.replace(" ", "")
            if marker_lower in lowered or marker_compact in compact:
                return True
        return False

    @classmethod
    def _payload_contains_douban_block(cls, payload: Any) -> bool:
        if payload in (None, ""):
            return False
        if isinstance(payload, (dict, list, tuple)):
            try:
                text = json.dumps(payload, ensure_ascii=False)
            except Exception:
                text = str(payload)
        else:
            text = str(payload)
        return cls._is_douban_block_message(text)

    def _trip_douban_block(self, reason: str):
        blocked_until = time.time() + self._DOUBAN_BLOCK_HOURS * 3600
        self._set_douban_block_state(blocked_until, reason)
        logger.warning(f"检测到豆瓣风控，熔断 {self._DOUBAN_BLOCK_HOURS} 小时：{reason}")

    async def _wait_douban_slot(self):
        interval = max(float(self._DOUBAN_MIN_INTERVAL_SECONDS), 0)
        if interval <= 0:
            return
        while True:
            now = time.monotonic()
            with self._douban_rate_lock:
                if now >= self._douban_next_request_at:
                    self._douban_next_request_at = now + interval
                    return
                wait_seconds = self._douban_next_request_at - now
            await asyncio.sleep(min(max(wait_seconds, 0), interval))

    async def _call_douban_service(self, context: str, request_fn):
        if self._is_douban_blocked():
            return None
        await self._wait_douban_slot()
        try:
            payload = await request_fn()
        except Exception as err:
            if self._is_douban_block_message(str(err)):
                self._trip_douban_block(f"{context}：{err}")
            else:
                logger.warning(f"{context} 失败：{err}")
            return None
        if self._payload_contains_douban_block(payload):
            self._trip_douban_block(f"{context}：返回风控页面")
            return None
        return payload

    def _load_douban_rating_store(self):
        with self._douban_store_lock:
            handle = self._get_db_handle()
            legacy_raw = self.get_data(self._DOUBAN_RATING_STORE_KEY)
            if handle is not None:
                has_legacy = isinstance(legacy_raw, dict) and bool(legacy_raw)
                with handle.session() as session:
                    try:
                        if has_legacy:
                            existing_map = {
                                row.douban_id: row
                                for row in session.execute(select(DoubanRatingRecord)).scalars().all()
                            }
                            for raw_id, raw_value in legacy_raw.items():
                                douban_id = str(raw_id or "").strip()[:64]
                                if not douban_id:
                                    continue
                                rating = None
                                updated_at = 0
                                source = ""
                                if isinstance(raw_value, dict):
                                    rating = self._normalize_rating(raw_value.get("rating"))
                                    try:
                                        updated_at = int(raw_value.get("updated_at") or 0)
                                    except (TypeError, ValueError):
                                        updated_at = 0
                                    source = str(raw_value.get("source") or "")
                                else:
                                    rating = self._normalize_rating(raw_value)
                                if rating is None:
                                    continue
                                existing = existing_map.get(douban_id)
                                if existing is None:
                                    rec = DoubanRatingRecord(
                                        douban_id=douban_id[:64],
                                        rating=float(rating),
                                        source=source[:128],
                                        updated_at=updated_at,
                                    )
                                    session.add(rec)
                                    existing_map[douban_id[:64]] = rec
                                elif updated_at > int(existing.updated_at or 0):
                                    existing.rating = float(rating)
                                    existing.source = source[:128]
                                    existing.updated_at = updated_at
                            session.flush()
                        rows = session.execute(
                            select(DoubanRatingRecord).order_by(DoubanRatingRecord.updated_at.desc())
                        ).scalars().all()
                        if len(rows) > self._DOUBAN_RATING_STORE_LIMIT:
                            evict_ids = [r.douban_id for r in rows[self._DOUBAN_RATING_STORE_LIMIT:]]
                            session.execute(
                                delete(DoubanRatingRecord).where(DoubanRatingRecord.douban_id.in_(evict_ids))
                            )
                            rows = rows[: self._DOUBAN_RATING_STORE_LIMIT]
                            session.commit()
                        elif has_legacy:
                            session.commit()
                        self._douban_rating_store = {
                            row.douban_id: {
                                "rating": self._normalize_rating(row.rating),
                                "updated_at": int(row.updated_at or 0),
                                "source": str(row.source or ""),
                            }
                            for row in rows
                            if self._normalize_rating(row.rating) is not None
                        }
                    except Exception:
                        session.rollback()
                        raise
                if has_legacy:
                    self._clear_legacy_data_key(self._DOUBAN_RATING_STORE_KEY)
                return

            data = legacy_raw or {}
            store: Dict[str, Dict[str, Any]] = {}
            if isinstance(data, dict):
                for raw_id, raw_value in data.items():
                    douban_id = str(raw_id or "").strip()[:64]
                    if not douban_id:
                        continue
                    rating = None
                    updated_at = 0
                    source = ""
                    if isinstance(raw_value, dict):
                        rating = self._normalize_rating(raw_value.get("rating"))
                        try:
                            updated_at = int(raw_value.get("updated_at") or 0)
                        except (TypeError, ValueError):
                            updated_at = 0
                        source = str(raw_value.get("source") or "")
                    else:
                        rating = self._normalize_rating(raw_value)
                    if rating is None:
                        continue
                    existing = store.get(douban_id)
                    if existing is None or updated_at >= int(existing.get("updated_at") or 0):
                        store[douban_id] = {
                            "rating": rating,
                            "updated_at": updated_at,
                            "source": source,
                        }
            self._douban_rating_store = store
            self._trim_douban_rating_store()

    def _load_douban_web_quota_state(self):
        data = self.get_data(self._DOUBAN_WEB_QUOTA_KEY) or {}
        if isinstance(data, dict):
            self._douban_web_quota_date = str(data.get("date") or "")
            try:
                self._douban_web_quota_count = max(0, int(data.get("count") or 0))
            except (TypeError, ValueError):
                self._douban_web_quota_count = 0
        else:
            self._douban_web_quota_date = ""
            self._douban_web_quota_count = 0
        self._sync_douban_web_quota_date()

    def _load_douban_web_miss_state(self):
        with self._douban_store_lock:
            handle = self._get_db_handle()
            legacy_raw = self.get_data(self._DOUBAN_WEB_MISS_STATE_KEY)
            now = int(time.time())
            threshold = max(now - self._DOUBAN_WEB_MISS_COOLDOWN_SECONDS, 0)
            if handle is not None:
                has_legacy = isinstance(legacy_raw, dict) and bool(legacy_raw)
                with handle.session() as session:
                    try:
                        session.execute(
                            delete(DoubanWebMissRecord).where(DoubanWebMissRecord.missed_at < threshold)
                        )
                        if has_legacy:
                            existing_map = {
                                row.douban_id: row
                                for row in session.execute(select(DoubanWebMissRecord)).scalars().all()
                            }
                            for raw_id, raw_ts in legacy_raw.items():
                                douban_id = str(raw_id or "").strip()[:64]
                                if not douban_id:
                                    continue
                                try:
                                    ts = int(raw_ts or 0)
                                except (TypeError, ValueError):
                                    ts = 0
                                if ts < threshold or ts <= 0:
                                    continue
                                existing = existing_map.get(douban_id)
                                if existing is None:
                                    rec = DoubanWebMissRecord(douban_id=douban_id, missed_at=ts)
                                    session.add(rec)
                                    existing_map[douban_id] = rec
                                elif ts > int(existing.missed_at or 0):
                                    existing.missed_at = ts
                            session.flush()
                        rows = session.execute(
                            select(DoubanWebMissRecord).order_by(DoubanWebMissRecord.missed_at.desc())
                        ).scalars().all()
                        if len(rows) > self._DOUBAN_WEB_MISS_STORE_LIMIT:
                            evict_ids = [r.douban_id for r in rows[self._DOUBAN_WEB_MISS_STORE_LIMIT:]]
                            session.execute(
                                delete(DoubanWebMissRecord).where(DoubanWebMissRecord.douban_id.in_(evict_ids))
                            )
                            rows = rows[: self._DOUBAN_WEB_MISS_STORE_LIMIT]
                        session.commit()
                        self._douban_web_miss_state = {
                            row.douban_id: int(row.missed_at or 0) for row in rows
                        }
                    except Exception:
                        session.rollback()
                        raise
                if has_legacy:
                    self._clear_legacy_data_key(self._DOUBAN_WEB_MISS_STATE_KEY)
                return

            data = legacy_raw or {}
            state: Dict[str, int] = {}
            if isinstance(data, dict):
                for raw_id, raw_ts in data.items():
                    douban_id = str(raw_id or "").strip()[:64]
                    if not douban_id:
                        continue
                    try:
                        ts = int(raw_ts or 0)
                    except (TypeError, ValueError):
                        ts = 0
                    if ts > 0 and ts >= state.get(douban_id, 0):
                        state[douban_id] = ts
            self._douban_web_miss_state = state
            self._trim_douban_web_miss_state()

    def _save_douban_web_quota_state(self):
        self.save_data(
            self._DOUBAN_WEB_QUOTA_KEY,
            {
                "date": self._douban_web_quota_date,
                "count": self._douban_web_quota_count,
            },
        )

    def _save_douban_web_miss_state(self):
        if not self._douban_web_miss_state:
            self.del_data(self._DOUBAN_WEB_MISS_STATE_KEY)
            return
        self.save_data(self._DOUBAN_WEB_MISS_STATE_KEY, self._douban_web_miss_state)

    @staticmethod
    def _today_str() -> str:
        return time.strftime("%Y-%m-%d", time.localtime())

    def _sync_douban_web_quota_date(self):
        with self._douban_web_quota_lock:
            today = self._today_str()
            if self._douban_web_quota_date != today:
                self._douban_web_quota_date = today
                self._douban_web_quota_count = 0
                self._save_douban_web_quota_state()

    def _try_consume_douban_web_quota(self) -> bool:
        with self._douban_web_quota_lock:
            self._sync_douban_web_quota_date()
            if self._douban_web_daily_limit > 0 and self._douban_web_quota_count >= self._douban_web_daily_limit:
                return False
            self._douban_web_quota_count += 1
            self._save_douban_web_quota_state()
            return True

    def _trim_douban_rating_store(self) -> List[str]:
        with self._douban_store_lock:
            if len(self._douban_rating_store) <= self._DOUBAN_RATING_STORE_LIMIT:
                return []
            ordered_items = sorted(
                self._douban_rating_store.items(),
                key=lambda item: int(item[1].get("updated_at") or 0),
                reverse=True,
            )
            kept = ordered_items[: self._DOUBAN_RATING_STORE_LIMIT]
            evicted = [k for k, _ in ordered_items[self._DOUBAN_RATING_STORE_LIMIT:]]
            self._douban_rating_store = dict(kept)
            return evicted

    def _trim_douban_web_miss_state(self) -> List[str]:
        with self._douban_store_lock:
            if not self._douban_web_miss_state:
                return []
            now = int(time.time())
            threshold = max(now - self._DOUBAN_WEB_MISS_COOLDOWN_SECONDS, 0)
            active = {
                key: ts for key, ts in self._douban_web_miss_state.items()
                if int(ts or 0) >= threshold
            }
            if len(active) > self._DOUBAN_WEB_MISS_STORE_LIMIT:
                ordered_items = sorted(active.items(), key=lambda item: int(item[1] or 0), reverse=True)
                active = dict(ordered_items[: self._DOUBAN_WEB_MISS_STORE_LIMIT])
            evicted = [k for k in self._douban_web_miss_state if k not in active]
            self._douban_web_miss_state = active
            return evicted

    def _is_recent_douban_web_miss(self, douban_id: str) -> bool:
        key = str(douban_id or "").strip()[:64]
        with self._douban_store_lock:
            ts = int(self._douban_web_miss_state.get(key) or 0)
        if ts <= 0:
            return False
        return (int(time.time()) - ts) < self._DOUBAN_WEB_MISS_COOLDOWN_SECONDS

    def _mark_douban_web_miss(self, douban_id: str):
        key = str(douban_id or "").strip()[:64]
        if not key:
            return
        with self._douban_store_lock:
            now_ts = int(time.time())
            threshold = max(now_ts - self._DOUBAN_WEB_MISS_COOLDOWN_SECONDS, 0)
            candidate = dict(self._douban_web_miss_state)
            candidate[key] = now_ts
            active = {
                k: ts for k, ts in candidate.items()
                if int(ts or 0) >= threshold
            }
            if len(active) > self._DOUBAN_WEB_MISS_STORE_LIMIT:
                ordered_items = sorted(active.items(), key=lambda item: int(item[1] or 0), reverse=True)
                active = dict(ordered_items[: self._DOUBAN_WEB_MISS_STORE_LIMIT])
            evicted = [k for k in candidate if k not in active]
            handle = self._get_db_handle()
            if handle is None:
                self._douban_web_miss_state = active
                self._save_douban_web_miss_state()
                return
            with handle.session() as session:
                try:
                    existing = session.get(DoubanWebMissRecord, key)
                    if existing is not None:
                        existing.missed_at = now_ts
                    else:
                        session.add(DoubanWebMissRecord(douban_id=key, missed_at=now_ts))
                    if evicted:
                        session.execute(
                            delete(DoubanWebMissRecord).where(DoubanWebMissRecord.douban_id.in_(evicted))
                        )
                    session.execute(
                        delete(DoubanWebMissRecord).where(DoubanWebMissRecord.missed_at < threshold)
                    )
                    session.commit()
                except Exception:
                    session.rollback()
                    raise
            self._douban_web_miss_state = active

    def _clear_douban_web_miss(self, douban_id: str):
        key = str(douban_id or "").strip()[:64]
        if not key:
            return
        with self._douban_store_lock:
            handle = self._get_db_handle()
            if handle is None:
                existed = self._douban_web_miss_state.pop(key, None) is not None
                if existed:
                    self._save_douban_web_miss_state()
                return
            with handle.session() as session:
                try:
                    session.execute(
                        delete(DoubanWebMissRecord).where(DoubanWebMissRecord.douban_id == key)
                    )
                    session.commit()
                except Exception:
                    session.rollback()
                    raise
            self._douban_web_miss_state.pop(key, None)

    def _save_douban_rating_store(self):
        with self._douban_store_lock:
            handle = self._get_db_handle()
            if handle is None:
                if not self._douban_rating_store:
                    self.del_data(self._DOUBAN_RATING_STORE_KEY)
                    return
                self.save_data(self._DOUBAN_RATING_STORE_KEY, self._douban_rating_store)
                return
            normalized: Dict[str, Dict[str, Any]] = {}
            for raw_did, rec in self._douban_rating_store.items():
                did = str(raw_did or "").strip()[:64]
                if not did or not isinstance(rec, dict):
                    continue
                existing_rec = normalized.get(did)
                try:
                    rec_ts = int(rec.get("updated_at") or 0)
                except (TypeError, ValueError):
                    rec_ts = 0
                existing_ts = int(existing_rec.get("updated_at") or 0) if existing_rec else -1
                if existing_rec is None or rec_ts >= existing_ts:
                    normalized[did] = rec
            with handle.session() as session:
                try:
                    existing = {
                        r.douban_id: r
                        for r in session.execute(select(DoubanRatingRecord)).scalars().all()
                    }
                    for old_id in list(existing.keys()):
                        if old_id not in normalized:
                            session.delete(existing[old_id])
                    for did, rec in normalized.items():
                        rating = self._normalize_rating(rec.get("rating"))
                        if rating is None:
                            continue
                        updated_at = int(rec.get("updated_at") or 0)
                        source = str(rec.get("source") or "")[:128]
                        if did in existing:
                            cur = existing[did]
                            cur.rating = float(rating)
                            cur.source = source
                            cur.updated_at = updated_at
                        else:
                            session.add(
                                DoubanRatingRecord(
                                    douban_id=did,
                                    rating=float(rating),
                                    source=source,
                                    updated_at=updated_at,
                                )
                            )
                    session.commit()
                except Exception:
                    session.rollback()
                    raise

    def _remember_douban_rating(self, douban_id: str, rating: Any, source: str = ""):
        normalized_rating = self._normalize_rating(rating)
        douban_id = str(douban_id or "").strip()[:64]
        if not douban_id or normalized_rating is None:
            return
        source_text = str(source or "").strip()[:128]
        with self._douban_store_lock:
            old_value = self._douban_rating_store.get(douban_id)
            if old_value and old_value.get("rating") == normalized_rating and old_value.get("source") == source_text:
                return
            now_ts = int(time.time())
            candidate = dict(self._douban_rating_store)
            candidate[douban_id] = {
                "rating": normalized_rating,
                "updated_at": now_ts,
                "source": source_text,
            }
            evicted: List[str] = []
            if len(candidate) > self._DOUBAN_RATING_STORE_LIMIT:
                ordered_items = sorted(
                    candidate.items(),
                    key=lambda item: int(item[1].get("updated_at") or 0),
                    reverse=True,
                )
                evicted = [k for k, _ in ordered_items[self._DOUBAN_RATING_STORE_LIMIT:]]
                candidate = dict(ordered_items[: self._DOUBAN_RATING_STORE_LIMIT])
            handle = self._get_db_handle()
            if handle is None:
                self._douban_rating_store = candidate
                self._save_douban_rating_store()
                return
            with handle.session() as session:
                try:
                    existing = session.get(DoubanRatingRecord, douban_id)
                    if existing is not None:
                        existing.rating = float(normalized_rating)
                        existing.source = source_text
                        existing.updated_at = now_ts
                    else:
                        session.add(
                            DoubanRatingRecord(
                                douban_id=douban_id,
                                rating=float(normalized_rating),
                                source=source_text,
                                updated_at=now_ts,
                            )
                        )
                    if evicted:
                        session.execute(
                            delete(DoubanRatingRecord).where(DoubanRatingRecord.douban_id.in_(evicted))
                        )
                    session.commit()
                except Exception:
                    session.rollback()
                    raise
            self._douban_rating_store = candidate

    def _remember_douban_rating_from_info(self, info: Optional[dict]):
        if not info:
            return
        douban_id = str(info.get("id") or "").strip()
        rating = self._extract_douban_rating(info)
        if douban_id and rating is not None:
            self._remember_douban_rating(douban_id, rating, str(info.get("__mr_source") or "未知来源"))

    def _enrich_with_cached_douban_rating(self, info: Optional[dict]) -> Optional[dict]:
        if not info:
            return info
        if self._extract_douban_rating(info) is not None:
            return info
        douban_id = str(info.get("id") or "").strip()
        if not douban_id:
            return info
        cached_info = self._build_cached_douban_info(douban_id)
        cached_rating = self._extract_douban_rating(cached_info)
        if cached_rating is None:
            return info
        merged = dict(info)
        merged["id"] = douban_id
        merged["rating"] = {"value": cached_rating}
        source = str(info.get("__mr_source") or "未知来源")
        return self._annotate_douban_info(merged, f"{source}+缓存")

    def _should_use_douban_web_fallback(self, enrich_context: str = "item") -> bool:
        if not self._enable_douban or not self._enable_douban_web_fallback:
            return False
        if self._douban_web_fallback_detail_only and str(enrich_context or "").strip().lower() != "item":
            return False
        return True

    def _build_cached_douban_info(self, douban_id: str) -> Optional[dict]:
        douban_id = str(douban_id or "").strip()[:64]
        if not douban_id:
            return None
        with self._douban_store_lock:
            record = self._douban_rating_store.get(douban_id)
            record = dict(record) if isinstance(record, dict) else None
        if not record:
            return None
        rating = self._normalize_rating(record.get("rating"))
        if rating is None:
            return None
        return self._annotate_douban_info(
            {
                "id": douban_id,
                "rating": {"value": rating},
            },
            "本地缓存",
        )

    def _load_omdb_block_state(self):
        data = self.get_data(self._OMDB_BLOCK_STATE_KEY) or {}
        blocked_until = float(data.get("blocked_until") or 0)
        if blocked_until > time.time():
            self._imdb_blocked_until = blocked_until
            self._imdb_block_reason = str(data.get("reason") or "")
        else:
            self._clear_omdb_block_state()

    def _set_omdb_block_state(self, blocked_until: float, reason: str):
        self._imdb_blocked_until = blocked_until
        self._imdb_block_reason = str(reason or "")
        self.save_data(
            self._OMDB_BLOCK_STATE_KEY,
            {
                "blocked_until": blocked_until,
                "reason": self._imdb_block_reason,
            },
        )

    def _clear_omdb_block_state(self):
        self._imdb_blocked_until = 0
        self._imdb_block_reason = ""
        self.del_data(self._OMDB_BLOCK_STATE_KEY)

    def _get_imdb_status_payload(self) -> Dict[str, Any]:
        self._sync_douban_web_quota_date()
        built_at = self._imdb_dataset_meta.get("built_at")
        with self._douban_store_lock:
            douban_store_size = len(self._douban_rating_store)
        return {
            "enabled": self._enabled,
            "imdb_enabled": self._enable_imdb,
            "imdb_source": self._imdb_source,
            "external_douban_enabled": self._enable_external_douban,
            "external_douban_status": self._external_douban_status,
            "douban_blocked": self._douban_blocked_until > time.time(),
            "douban_blocked_until": int(self._douban_blocked_until) if self._douban_blocked_until else 0,
            "douban_block_reason": self._douban_block_reason,
            "douban_rating_store_size": douban_store_size,
            "douban_web_fallback_enabled": self._enable_douban_web_fallback,
            "douban_web_fallback_detail_only": self._douban_web_fallback_detail_only,
            "douban_web_daily_limit": self._douban_web_daily_limit,
            "douban_web_quota_date": self._douban_web_quota_date,
            "douban_web_quota_used": self._douban_web_quota_count,
            "list_cache_enabled": self._enable_list_result_cache,
            "list_cache_entries": len(self._list_result_cache),
            "list_cache_ttl_seconds": self._list_cache_ttl_seconds,
            "list_cache_prewarm_running": self._list_prewarm_running,
            "dataset_path": self._imdb_ratings_path,
            "dataset_status": self._imdb_dataset_status,
            "dataset_building": self._imdb_dataset_building,
            "dataset_error": self._imdb_dataset_build_error,
            "dataset_record_count": self._imdb_dataset_meta.get("record_count", 0),
            "dataset_built_at": built_at,
            "omdb_blocked": self._imdb_blocked_until > time.time(),
            "omdb_blocked_until": int(self._imdb_blocked_until) if self._imdb_blocked_until else 0,
            "omdb_block_reason": self._imdb_block_reason,
        }

    @staticmethod
    def _is_imdb_dataset_meta_current(meta: Dict[str, Any], source_path: Path) -> bool:
        try:
            stat = source_path.stat()
        except FileNotFoundError:
            return False
        return (
            meta.get("source_path") == str(source_path)
            and meta.get("source_size") == stat.st_size
            and meta.get("source_mtime_ns") == stat.st_mtime_ns
        )

    def _ensure_imdb_dataset_index(self, source_path: Path, force: bool = False) -> Path:
        with self._imdb_dataset_lock:
            db_path = self._get_imdb_dataset_db_path()
            meta = self._load_imdb_dataset_meta()
            if not force and db_path.exists() and meta and self._is_imdb_dataset_meta_current(meta, source_path):
                self._imdb_dataset_meta = meta
                self._imdb_dataset_status = f"已索引 {meta.get('record_count', 0)} 条"
                return db_path
            self._build_imdb_dataset_index(source_path, db_path)
            meta = self._load_imdb_dataset_meta()
            self._imdb_dataset_meta = meta
            self._imdb_dataset_status = f"已索引 {meta.get('record_count', 0)} 条"
            return db_path

    def _build_imdb_dataset_index(self, source_path: Path, db_path: Path):
        self._imdb_dataset_status = "正在建立索引"
        tmp_path = db_path.with_suffix(".tmp.sqlite3")
        if tmp_path.exists():
            tmp_path.unlink()

        record_count = 0
        with sqlite3.connect(tmp_path) as conn:
            conn.execute("PRAGMA journal_mode=MEMORY")
            conn.execute("PRAGMA synchronous=OFF")
            conn.execute(
                "CREATE TABLE ratings (imdb_id TEXT PRIMARY KEY, average_rating REAL NOT NULL, num_votes INTEGER NOT NULL)"
            )
            batch: List[Tuple[str, float, int]] = []
            with self._open_imdb_dataset(source_path) as handle:
                next(handle, None)
                for line in handle:
                    parts = line.rstrip("\n").split("\t")
                    if len(parts) < 3:
                        continue
                    imdb_id = parts[0].strip()
                    rating = self._normalize_rating(parts[1].strip())
                    if not imdb_id or rating is None:
                        continue
                    try:
                        num_votes = int(parts[2].strip() or 0)
                    except ValueError:
                        num_votes = 0
                    batch.append((imdb_id, rating, num_votes))
                    if len(batch) >= 20000:
                        conn.executemany(
                            "INSERT OR REPLACE INTO ratings (imdb_id, average_rating, num_votes) VALUES (?, ?, ?)",
                            batch,
                        )
                        record_count += len(batch)
                        batch.clear()
                if batch:
                    conn.executemany(
                        "INSERT OR REPLACE INTO ratings (imdb_id, average_rating, num_votes) VALUES (?, ?, ?)",
                        batch,
                    )
                    record_count += len(batch)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ratings_votes ON ratings (num_votes DESC)")
            conn.commit()

        tmp_path.replace(db_path)
        stat = source_path.stat()
        self._save_imdb_dataset_meta(
            {
                "source_path": str(source_path),
                "source_size": stat.st_size,
                "source_mtime_ns": stat.st_mtime_ns,
                "record_count": record_count,
                "built_at": int(time.time()),
            }
        )

    @staticmethod
    def _open_imdb_dataset(source_path: Path):
        if source_path.suffix.lower() == ".gz":
            return gzip.open(source_path, "rt", encoding="utf-8", newline="")
        return source_path.open("r", encoding="utf-8", newline="")

    @staticmethod
    def _clone_media(media: MediaInfo) -> MediaInfo:
        cloned = MediaInfo()
        cloned.from_dict(media.to_dict())
        return cloned

    @staticmethod
    def _is_empty(result: Any) -> bool:
        if isinstance(result, tuple):
            return all(value is None for value in result)
        return result is None

    @staticmethod
    def _normalize_rating(value: Any) -> Optional[float]:
        if value in (None, "", "N/A"):
            return None
        try:
            normalized = round(float(value), 1)
        except (TypeError, ValueError):
            return None
        if normalized <= 0:
            return None
        return normalized

    @staticmethod
    def _annotate_douban_info(info: Optional[dict], source: str) -> Optional[dict]:
        if not info:
            return None
        annotated = dict(info)
        annotated["__mr_source"] = source
        return annotated

    @staticmethod
    def _candidate_titles(media: MediaInfo) -> List[str]:
        names: List[str] = []
        for value in [media.title, media.original_title, media.en_title, *(media.names or [])]:
            title = str(value or "").strip()
            if not title:
                continue
            if title not in names:
                names.append(title)
            title_no_season = re.sub(r"(?:第\s*[一二三四五六七八九十0-9]+\s*季|season\s*\d+)$", "", title, flags=re.I).strip()
            if title_no_season and title_no_season not in names:
                names.append(title_no_season)
        return names

    def _record_diagnostic(
        self,
        media: MediaInfo,
        ratings: Dict[str, float],
        primary_rating: Optional[float],
        notes: List[str],
    ):
        if not self._enable_diagnostics:
            return
        media_source, media_id = self._media_identity(media)
        primary_identity = (
            f"{media_source.value}:{media_id}"
            if media_source and media_id
            else "-"
        )
        record = {
            "time": time.strftime("%m-%d %H:%M:%S", time.localtime()),
            "title": media.title or media.original_title or media.en_title or "未知条目",
            "ids": (
                f"media:{primary_identity} tmdb:{media.tmdb_id or '-'} "
                f"douban:{media.douban_id or '-'} imdb:{media.imdb_id or '-'} "
                f"bgm:{media.bangumi_id or '-'}"
            ),
            "ratings": self._merge_rating_tagline(self._display_ratings(ratings)) if ratings else "无评分",
            "primary": f"{primary_rating:.1f}" if primary_rating is not None else "-",
            "notes": "；".join(note for note in notes if note),
        }
        self._diagnostic_records.appendleft(record)

    def _diagnostic_summary_text(self) -> str:
        if not self._diagnostic_records:
            return "诊断记录：暂无数据。"
        lines = [
            f"{item['time']} {item['title']} | 主评分 {item['primary']} | {item['ratings']} | {item['notes']}"
            for item in islice(self._diagnostic_records, 8)
        ]
        return "最近诊断： " + " || ".join(lines)

    @classmethod
    def _prefer_douban_info(cls, current: Optional[dict], candidate: Optional[dict]) -> Optional[dict]:
        if not candidate:
            return current
        if not current:
            return candidate
        current_has_rating = cls._extract_douban_rating(current) is not None
        candidate_has_rating = cls._extract_douban_rating(candidate) is not None
        if candidate_has_rating and not current_has_rating:
            return candidate
        if current_has_rating and not candidate_has_rating:
            return current
        current_size = sum(1 for value in current.values() if value)
        candidate_size = sum(1 for value in candidate.values() if value)
        if candidate_size > current_size:
            return candidate
        return current

    @classmethod
    def _label_priority(cls, label: str) -> int:
        return cls._RATING_ORDER.get(label, 99)

    @classmethod
    def _is_missing_media(cls, media: Any) -> bool:
        if media is None:
            return True
        if not isinstance(media, MediaInfo):
            return False
        return not any([
            getattr(media, "title", None),
            cls._media_identity(media)[1],
            getattr(media, "tmdb_id", None),
            getattr(media, "douban_id", None),
            getattr(media, "bangumi_id", None),
        ])

    @staticmethod
    def _build_media_keyword_text(media: Any) -> str:
        if not media:
            return ""
        keys = (
            "title",
            "original_title",
            "title_year",
            "year",
            "overview",
            "tagline",
            "source",
            "type",
        )
        parts: List[str] = []
        for key in keys:
            value = getattr(media, key, None)
            if value:
                parts.append(str(value))
        return " ".join(parts)

    @staticmethod
    def _compile_regex_pattern(pattern: Optional[str], label: str) -> Optional[re.Pattern]:
        raw = str(pattern or "").strip()
        if not raw:
            return None
        try:
            return re.compile(raw, re.I)
        except re.error:
            logger.warning(f"媒体关键词过滤 {label} 非法正则，已降级字面匹配：{raw}")
            return re.compile(re.escape(raw), re.I)

    @classmethod
    def _filter_media_list(
        cls,
        medias: Sequence[Any],
        include: Optional[str] = None,
        exclude: Optional[str] = None,
        min_vote_count: int = 0,
        min_days_since_release: int = 0,
    ) -> Tuple[List[Any], int, int]:
        include_re = cls._compile_regex_pattern(include, "include")
        exclude_re = cls._compile_regex_pattern(exclude, "exclude")
        min_vote_threshold = cls._parse_int(min_vote_count, default=0)
        min_days_threshold = cls._parse_int(min_days_since_release, default=0)
        enable_stability_guard = min_vote_threshold > 0 and min_days_threshold > 0

        kept: List[Any] = []
        blocked_keyword = 0
        blocked_unstable = 0
        for media in list(medias or []):
            searchable = cls._build_media_keyword_text(media)
            if include_re and not include_re.search(searchable):
                continue
            if exclude_re and exclude_re.search(searchable):
                blocked_keyword += 1
                continue
            if enable_stability_guard and cls._is_unstable_media_rating(
                media,
                min_vote_count=min_vote_threshold,
                min_days_since_release=min_days_threshold,
            ):
                blocked_unstable += 1
                continue
            kept.append(media)
        return kept, blocked_keyword, blocked_unstable

    @staticmethod
    def _is_workflow_fetch_call() -> bool:
        if _WORKFLOW_FETCH_ACTIVE.get():
            return True
        if _FETCH_MEDIAS_WRAPPED:
            return False
        try:
            frame = sys._getframe(1)
        except (ValueError, AttributeError):
            return False
        for _ in range(12):
            if frame is None:
                return False
            code = frame.f_code
            if code.co_name == "execute":
                filename = (code.co_filename or "").replace("\\", "/")
                if filename.endswith("/app/workflow/actions/fetch_medias.py"):
                    return True
            frame = frame.f_back
        return False

    def _apply_workflow_auto_filter(self, medias: Any, method: str, from_cache: bool) -> Any:
        if not self._workflow_auto_filter_enable or not self._is_workflow_fetch_call():
            return medias
        if not isinstance(medias, (list, tuple)):
            return medias
        kept, blocked_keyword, blocked_unstable = self._filter_media_list(
            medias,
            exclude=self._workflow_auto_exclude,
            min_vote_count=self._workflow_auto_min_vote_count,
            min_days_since_release=self._workflow_auto_min_days_since_release,
        )
        logger.info(
            f"工作流自动过滤[{method}]{'(缓存)' if from_cache else '(实时)'}："
            f"{len(medias)} 条 -> {len(kept)} 条（关键词 {blocked_keyword}，不稳定评分 {blocked_unstable}）"
        )
        if isinstance(medias, tuple):
            return tuple(kept)
        return kept

    @staticmethod
    def _parse_int(value: Any, default: int = 0) -> int:
        if value in (None, ""):
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _parse_media_date(value: Any) -> Optional[date]:
        text = str(value or "").strip()
        if not text:
            return None
        match = re.search(r"(\\d{4})[-/.](\\d{1,2})[-/.](\\d{1,2})", text)
        if match:
            try:
                return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                return None
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
        return None

    @classmethod
    def _media_days_since_release(cls, media: Any) -> Optional[int]:
        for key in ("release_date", "first_air_date"):
            media_date = cls._parse_media_date(getattr(media, key, None))
            if media_date:
                return (date.today() - media_date).days
        return None

    @classmethod
    def _is_unstable_media_rating(
        cls,
        media: Any,
        min_vote_count: int,
        min_days_since_release: int,
    ) -> bool:
        vote_count = cls._parse_int(getattr(media, "vote_count", 0), default=0)
        days_since_release = cls._media_days_since_release(media)
        vote_ok = True if min_vote_count <= 0 else vote_count > min_vote_count
        days_ok = True
        if min_days_since_release > 0:
            # 无上映日期时不启用天数门槛，仅使用投票人数门槛
            days_ok = True if days_since_release is None else days_since_release > min_days_since_release
        # 只有两个门槛同时满足才放行，任一不满足都视为不稳定评分
        return not (vote_ok and days_ok)

    @staticmethod
    def _append_workflow_preview_history(context: Any, medias: Sequence[Any], max_items: int = 20) -> None:
        """
        往工作流执行历史追加一条媒体名单，便于发送消息动作直接输出具体名称。
        """
        history = getattr(context, "execute_history", None)
        if not isinstance(history, list):
            return
        items: List[str] = []
        for media in list(medias or [])[:max_items]:
            title = (
                getattr(media, "title_year", None)
                or getattr(media, "title", None)
                or getattr(media, "original_title", None)
                or getattr(media, "en_title", None)
                or f"tmdb:{getattr(media, 'tmdb_id', '-')}"
            )
            title = str(title).replace("\n", " ").strip()
            if title:
                items.append(title)
        if not items:
            message = "媒体名单：0 条"
        else:
            message = "媒体名单：" + "、".join(items)
            if len(medias or []) > len(items):
                message += f"（其余 {len(medias) - len(items)} 条省略）"
        if len(message) > 1200:
            message = f"{message[:1200]}..."
        history.append(ActionExecution(action="媒体过滤结果", result=True, message=message))

    @classmethod
    def _select_primary_rating(cls, ratings: Dict[str, float]) -> Optional[float]:
        douban_rating = ratings.get("豆瓣")
        tmdb_rating = ratings.get("TMDB")
        if douban_rating is not None and tmdb_rating is not None:
            return min(douban_rating, tmdb_rating)
        if douban_rating is not None:
            return douban_rating
        if tmdb_rating is not None:
            return tmdb_rating
        imdb_rating = ratings.get("IMDb")
        if imdb_rating is not None:
            return imdb_rating
        bangumi_rating = ratings.get("Bangumi")
        if bangumi_rating is not None:
            return bangumi_rating
        return None

    @classmethod
    def _display_ratings(cls, ratings: Dict[str, float]) -> List[Tuple[str, float]]:
        return [
            (label, ratings[label])
            for label in ("TMDB", "豆瓣", "IMDb", "Bangumi")
            if ratings.get(label) is not None
        ]

    @staticmethod
    def _normalize_media_source(value: Any) -> Optional[MediaSource]:
        if isinstance(value, MediaSource):
            return value
        if value is None:
            return None
        try:
            resolved = normalize_media_source(value)
            if isinstance(resolved, MediaSource):
                return resolved
        except Exception:
            pass
        normalized = str(value or "").strip().casefold()
        if not normalized:
            return None
        aliases = {
            k: v
            for k, v in {
                "tmdb": MediaSource.TMDB,
                "themoviedb": MediaSource.TMDB,
                "douban": MediaSource.Douban,
                "bangumi": MediaSource.Bangumi,
                "anilist": getattr(MediaSource, "AniList", None),
                "imdb": getattr(MediaSource, "IMDb", None),
            }.items()
            if v is not None
        }
        if normalized in aliases:
            return aliases[normalized]
        try:
            return MediaSource(normalized)
        except ValueError:
            return None

    @classmethod
    def _resolve_identity_pair(
        cls,
        media: Any = None,
        media_source: Any = None,
        media_id: Any = None,
    ) -> Tuple[Optional[MediaSource], Optional[str]]:
        try:
            resolved_source, resolved_id = resolve_media_identity(
                media=media,
                media_source=media_source,
                media_id=media_id,
            )
            norm_source = cls._normalize_media_source(resolved_source)
            text_resolved = str(resolved_id or "").strip()
            if norm_source and text_resolved and text_resolved != "0":
                return norm_source, text_resolved
        except Exception:
            pass
        source = cls._normalize_media_source(
            media_source if media_source is not None else getattr(media, "media_source", None)
        )
        raw_id = media_id if media_id is not None else getattr(media, "media_id", "")
        text_id = str(raw_id or "").strip()
        if source and text_id and text_id != "0":
            return source, text_id
        return None, None

    @classmethod
    def _media_identity(cls, media: Any) -> Tuple[Optional[MediaSource], Optional[str]]:
        source, media_id = cls._resolve_identity_pair(media=media)
        if source and media_id:
            return source, media_id
        for candidate_source, attribute in (
            (MediaSource.TMDB, "tmdb_id"),
            (MediaSource.Douban, "douban_id"),
            (MediaSource.Bangumi, "bangumi_id"),
        ):
            candidate_id = str(getattr(media, attribute, "") or "").strip()
            if candidate_id and candidate_id != "0":
                return candidate_source, candidate_id
        return None, None

    @classmethod
    def _set_media_source_id(
        cls,
        media: MediaInfo,
        source: MediaSource,
        media_id: Any,
    ) -> None:
        normalized_source = cls._normalize_media_source(source)
        normalized_id = str(media_id or "").strip()
        if not media or not normalized_source or not normalized_id or normalized_id == "0":
            return
        current_source = cls._normalize_media_source(getattr(media, "media_source", None))
        current_id = str(getattr(media, "media_id", "") or "").strip()
        has_primary_identity = bool(current_source and current_id and current_id != "0")
        if normalized_source == MediaSource.TMDB:
            try:
                media.tmdb_id = int(normalized_id)
            except (TypeError, ValueError):
                return
        elif normalized_source == MediaSource.Douban:
            media.douban_id = normalized_id
        elif normalized_source == MediaSource.Bangumi:
            try:
                media.bangumi_id = int(normalized_id)
            except (TypeError, ValueError):
                return
        if not has_primary_identity:
            media.media_source = normalized_source
            media.media_id = normalized_id

    @classmethod
    def _source_label(cls, media: MediaInfo) -> Optional[str]:
        source, _ = cls._media_identity(media)
        if source == MediaSource.TMDB:
            return "TMDB"
        if source == MediaSource.Douban:
            return "豆瓣"
        if source == MediaSource.Bangumi:
            return "Bangumi"
        return None

    @staticmethod
    def _get_media_type(media_type: Any) -> Optional[MediaType]:
        if isinstance(media_type, MediaType):
            return media_type
        value = str(media_type or "").strip().lower()
        if value in {"电影", "movie"}:
            return MediaType.MOVIE
        if value in {"电视剧", "tv", "show"}:
            return MediaType.TV
        if value in {"音乐", "music"}:
            return getattr(MediaType, "MUSIC", None)
        return None

    @staticmethod
    def _extract_imdb_id(detail: Optional[dict]) -> Optional[str]:
        if not detail:
            return None
        return detail.get("external_ids", {}).get("imdb_id") or detail.get("imdb_id")

    @staticmethod
    def _extract_douban_rating(douban_info: Optional[dict]) -> Optional[float]:
        if not douban_info:
            return None
        rating = douban_info.get("rating")
        if not isinstance(rating, dict):
            return None
        return MultiRatingsRecommend._normalize_rating(rating.get("value"))

    @classmethod
    def _extract_douban_imdb_id(cls, douban_info: Optional[dict]) -> Optional[str]:
        if not isinstance(douban_info, dict):
            return None
        for key in ("imdb", "imdb_id", "imdbid", "imdbId"):
            imdb_id = cls._normalize_imdb_id(douban_info.get(key))
            if imdb_id:
                return imdb_id
        return None

    @staticmethod
    def _normalize_imdb_id(value: Any) -> Optional[str]:
        text = str(value or "").strip()
        if not text:
            return None
        matched = re.search(r"(tt\d{5,})", text, flags=re.IGNORECASE)
        if matched:
            return matched.group(1).lower()
        return None

    @classmethod
    def _extract_bangumi_media_rating(
        cls,
        media: Optional[MediaInfo],
        fallback_rating: Optional[float] = None,
    ) -> Optional[float]:
        if not media:
            return None
        bangumi_info = getattr(media, "bangumi_info", None)
        if isinstance(bangumi_info, dict):
            rating = bangumi_info.get("rating")
            if isinstance(rating, dict):
                for key in ("score", "value", "average"):
                    normalized = cls._normalize_rating(rating.get(key))
                    if normalized is not None:
                        return normalized
            else:
                normalized = cls._normalize_rating(rating)
                if normalized is not None:
                    return normalized
            for key in ("score", "average_score", "average", "vote_average"):
                normalized = cls._normalize_rating(bangumi_info.get(key))
                if normalized is not None:
                    return normalized
        fallback = cls._normalize_rating(fallback_rating)
        if fallback is not None:
            return fallback
        return None

    @classmethod
    def _strip_rating_overview(cls, overview: Optional[str]) -> str:
        lines = [line.strip() for line in str(overview or "").splitlines() if line.strip()]
        while lines and lines[0].startswith(cls._OVERVIEW_PREFIXES):
            lines.pop(0)
        return "\n".join(lines).strip()

    @classmethod
    def _merge_rating_tagline(cls, ratings: List[Tuple[str, float]]) -> str:
        rating_line = " / ".join(f"{label} {value:.1f}" for label, value in ratings)
        return rating_line

    @classmethod
    def _fallback_rating_tagline(cls, media: Optional[MediaInfo]) -> str:
        if not media:
            return ""
        ratings: Dict[str, float] = {}
        source_label = cls._source_label(media)
        current_rating = cls._normalize_rating(getattr(media, "vote_average", None))
        if source_label and current_rating is not None:
            ratings[source_label] = current_rating
        bangumi_rating = cls._extract_bangumi_media_rating(
            media,
            fallback_rating=current_rating if source_label == "Bangumi" else None,
        )
        if bangumi_rating is not None and ratings.get("Bangumi") is None:
            ratings["Bangumi"] = bangumi_rating
        if not ratings:
            return ""
        return cls._merge_rating_tagline(cls._display_ratings(ratings))

    @classmethod
    def _strip_rating_tagline(cls, tagline: Optional[str]) -> str:
        text = str(tagline or "").strip()
        if not text:
            return ""
        return cls._RATING_TAGLINE_PATTERN.sub("", text).strip(" ·")

    def _run_async(self, awaitable: Awaitable[Any]) -> Any:
        """通过实例级共享后台 loop 执行协程。"""
        return self._shared_runner.run(awaitable)

    def _trigger_recommend_cache_clear(self, *, wait: bool = False):
        self._clear_list_result_cache()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            task = loop.create_task(self._clear_recommend_cache())
            self._bg_tasks.add(task)

            def _on_done(done_task: asyncio.Task[Any]) -> None:
                self._bg_tasks.discard(done_task)
                if done_task.cancelled():
                    return
                try:
                    exc = done_task.exception()
                except Exception:
                    return
                if exc is not None:
                    logger.warning(f"清理推荐缓存任务异常：{exc}")

            task.add_done_callback(_on_done)
            return
        if wait:
            try:
                ran = self._shared_runner.run_if_running(self._clear_recommend_cache(), timeout=2.0)
                if not ran:
                    asyncio.run(self._clear_recommend_cache())
            except Exception as err:
                logger.warning(f"清理推荐缓存失败：{err}")
            return
        self._shared_runner.submit(self._clear_recommend_cache())

    async def _clear_recommend_cache(self):
        try:
            for _name, member in inspect.getmembers(RecommendChain):
                clear_fn = getattr(member, "cache_clear", None)
                if not clear_fn:
                    continue
                if inspect.iscoroutinefunction(clear_fn):
                    await clear_fn()
                else:
                    clear_fn()
        except Exception as err:
            logger.warning(f"清理推荐缓存失败：{err}")
