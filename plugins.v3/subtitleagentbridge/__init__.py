from __future__ import annotations

import asyncio
import hmac
import json
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import weakref
import zipfile
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from typing import Any, ClassVar, Dict, Iterator, List, Optional, Tuple, Type
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from fastapi import Request as FastAPIRequest
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import String, Text, delete, select
from sqlalchemy.orm import Mapped, mapped_column
from app.schemas.response import Response
from app.schemas.types import EventType, MediaSource, MediaType, MessageType, NotificationChannel
from app.sdk.config import settings
from app.sdk.database import plugin_declarative_base
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.media import resolve_media_identity
from app.sdk.plugin import _PluginBase
from app.sdk.services import StorageHelper

_USER_MESSAGE_EVENT = getattr(EventType, "UserMessage", None)
_PluginDBBase = plugin_declarative_base()


class SubtitleManualJob(_PluginDBBase):
    """插件自有数据库中的手动下载/回填/导入任务表。"""

    __tablename__ = "subtitle_manual_jobs"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    media_name: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    title: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    job_type: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="", index=True)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False, default="", index=True)


class SubtitleCaptchaTask(_PluginDBBase):
    """插件自有数据库中的待处理验证码任务表。"""

    __tablename__ = "subtitle_captcha_tasks"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    challenge_id: Mapped[str] = mapped_column(String(128), nullable=False, default="", index=True)
    web_token: Mapped[str] = mapped_column(String(128), nullable=False, default="", index=True)
    media_name: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, default="", index=True)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False, default="", index=True)


# 不传任务编号时查询整体运行状态。
class _SubtitleStatusInput(BaseModel):
    job_id: str = Field(default="", description="可选，指定要查询的手动任务ID；留空则返回汇总与最近任务")


# 描述单个影视条目的检索条件与可选写入目标。
class _SubtitleDownloadInput(BaseModel):
    title: str = Field(..., min_length=1, description="影视标题")
    media_type: str = Field(default="movie", description="媒体类型：movie 或 tv")
    year: Optional[int] = Field(default=None, description="发行年份")
    season: Optional[int] = Field(default=None, description="季号（剧集适用）")
    episode: Optional[int] = Field(default=None, description="集号（剧集适用）")
    target_file: str = Field(default="", description="可选，目标视频文件路径")
    languages: str = Field(default="", description="可选，语言列表如 zh-cn,zh-tw")


# 限制批量扫描规模，默认预演以避免直接写文件。
class _SubtitleBackfillInput(BaseModel):
    directory: str = Field(..., min_length=1, description="待扫描的媒体目录路径")
    recursive: bool = Field(default=True, description="是否递归扫描子目录")
    media_type: str = Field(default="", description="可选媒体类型筛选：movie 或 tv")
    name_contains: str = Field(default="", description="可选文件名关键词过滤")
    overwrite: bool = Field(default=False, description="是否覆盖已有字幕")
    max_files: int = Field(default=20, ge=1, le=200, description="单次最多处理的视频文件数（1-200）")
    dry_run: bool = Field(default=True, description="默认仅预演扫描不写入；确认需实际下载时设为 false")


class SubtitleAgentBridge(_PluginBase):
    """
    对接外部 MoviePilot Subtitle Agent，自动为入库媒体下载字幕。
    """

    plugin_name = "Subtitle Agent Bridge"
    plugin_desc = "调用外部 MoviePilot Subtitle Agent 自动检索并下载字幕。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.2.1"
    plugin_author = "jun9100"
    author_url = "https://github.com/jun9100/moviepilot-subtitleagentbridge"
    plugin_config_prefix = "subtitleagentbridge_"
    plugin_order = 50
    auth_level = 1
    supports_storage_instances = True

    _enabled: bool = False
    _host: str = ""
    _web_base_url: str = ""
    _runtime_web_base_url: str = ""
    _search_path: str = "/api/v1/moviepilot/subtitles/search"
    _languages: str = "zh-cn,zh-tw"
    _limit: int = 5
    _timeout: int = 60
    _overwrite: bool = False
    _notify: bool = True
    _include_paths: str = ""
    _exclude_paths: str = ""
    _exclude_keywords: str = "整理前,刷流,strm,stream,downloads,download,incoming,temp,cache"
    _manual_skip_keywords: str = ""
    _embedded_subtitle_skip_mode: str = "chinese"
    _title_aliases: str = ""
    _auto_timing_sync: bool = True
    _auto_timing_max_offset_seconds: int = 120
    _manual_notice_cache: set[str] = set()
    _periodic_enabled: bool = False
    _periodic_mode: str = "interval"
    _periodic_interval_hours: int = 24
    _periodic_daily_time: str = "03:30"
    _periodic_max_files: int = 200
    _periodic_recursive: bool = True
    _periodic_overwrite: bool = False
    _periodic_thread: Optional[threading.Thread] = None
    _periodic_stop_event: Optional[threading.Event] = None
    _periodic_run_lock = threading.Lock()
    _manual_job_lock = threading.RLock()
    _captcha_task_lock = threading.RLock()
    _db_init_lock = threading.Lock()
    _db_ready_engine: Optional[Any] = None
    _legacy_db_migrated: bool = False
    _MAX_DB_PK_LEN: int = 64
    _chat_backfill_lock_wait_seconds: int = 180
    _media_probe_cache: Dict[str, Dict[str, Any]] = {}
    _nfo_chinese_cache: Dict[str, bool] = {}
    _season_embedded_hint_cache: Dict[str, bool] = {}
    _dry_run_detail_limit: int = 500
    _auto_skip_cjk_documentary: bool = True
    _notify_success_detail_limit: int = 5
    _captcha_task_ttl_hours: int = 6
    _manual_job_ttl_hours: int = 24
    _captcha_submit_dedup_seconds: float = 2.0
    _recent_captcha_submit_lock = threading.Lock()
    _recent_captcha_submits: Dict[str, float] = {}
    _refresh_code_keywords = {"refresh", "reload", "new", "again"}
    _target_resolve_scan_limit: int = 3000
    _manual_subtitle_inbox_dir: str = ""
    _manual_subtitle_recent_minutes: int = 180
    _agent_tool_classes: Optional[Tuple[Any, List[Type[Any]]]] = None

    _subtitle_suffixes = {".srt", ".ass", ".ssa", ".sub", ".vtt"}
    _subtitle_archive_suffixes = {".zip", ".rar", ".7z"}
    _chinese_audio_lang_aliases = {
        "zh",
        "zho",
        "chi",
        "chs",
        "cht",
        "cmn",
        "yue",
        "zh-cn",
        "zh-tw",
        "zh-hans",
        "zh-hant",
    }
    _chinese_audio_title_markers = {"中文", "国语", "普通话", "mandarin", "chinese", "cantonese", "粤语"}
    _chinese_subtitle_lang_aliases = {
        "zh",
        "zho",
        "chi",
        "chs",
        "cht",
        "cmn",
        "yue",
        "zh-cn",
        "zh-tw",
        "zh-hans",
        "zh-hant",
    }
    _chinese_subtitle_title_markers = {
        "中文",
        "中文字幕",
        "简中",
        "繁中",
        "简体",
        "繁体",
        "中字",
        "chs",
        "cht",
        "chi",
        "zho",
        "chinese",
    }
    _chinese_library_markers = {
        "/国产剧/",
        "/国产电影/",
        "/华语电影/",
        "/华语剧/",
        "/国语/",
        "/大陆剧/",
        "/中国/",
        "/国漫/",
    }
    _chinese_library_keywords = {
        "国产剧",
        "国产电影",
        "华语",
        "国语",
        "大陆剧",
        "内地剧",
        "中国",
        "国漫",
        "央视",
        "cctv",
        "中配",
        "国配",
    }
    _subtitle_name_noise_tokens = {
        "chi",
        "zho",
        "chs",
        "cht",
        "zh",
        "zhcn",
        "zhtw",
        "cn",
        "tw",
        "eng",
        "en",
        "jpn",
        "jp",
        "kor",
        "kr",
        "sub",
        "subs",
        "subtitle",
        "subtitles",
        "srt",
        "ass",
        "ssa",
        "vtt",
        "简体",
        "繁体",
        "简繁",
        "双语",
        "中字",
        "字幕",
    }
    _nfo_chinese_country_markers = {"china", "cn", "中国", "中国大陆", "大陆", "hong kong", "香港", "taiwan", "台湾"}
    _nfo_chinese_language_markers = {
        "zh",
        "zho",
        "chi",
        "chs",
        "cht",
        "cmn",
        "yue",
        "chinese",
        "mandarin",
        "国语",
        "普通话",
        "中文",
        "粤语",
    }
    _foreign_library_markers = {
        "/日韩剧/",
        "/欧美剧/",
        "/韩剧/",
        "/日剧/",
        "/美剧/",
        "/英剧/",
        "/外语电影/",
        "/欧美电影/",
        "/日本/",
        "/韩国/",
        "/japan/",
        "/korea/",
    }
    _anime_library_markers = {
        "/日番/",
        "/番剧/",
        "/anime/",
    }
    _probe_command_timeout_seconds = 15
    _season_episode_pattern = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,3})")
    _year_pattern = re.compile(r"\b(19\d{2}|20\d{2})\b")

    # 为每个实例单独初始化任务状态和同步对象。
    def __init__(self) -> None:
        super().__init__()
        self._manual_job_lock = threading.RLock()
        self._captcha_task_lock = threading.RLock()
        self._db_init_lock = threading.Lock()
        self._db_ready_engine: Optional[Any] = None
        self._legacy_db_migrated: bool = False
        self._periodic_run_lock = threading.Lock()
        self._recent_captcha_submit_lock = threading.Lock()
        self._periodic_thread: Optional[threading.Thread] = None
        self._periodic_stop_event: Optional[threading.Event] = None
        self._manual_notice_cache: set[str] = set()
        self._media_probe_cache: Dict[str, Dict[str, Any]] = {}
        self._nfo_chinese_cache: Dict[str, bool] = {}
        self._season_embedded_hint_cache: Dict[str, bool] = {}
        self._recent_captcha_submits: Dict[str, float] = {}
        self._agent_tool_classes: Optional[Tuple[Any, List[Type[Any]]]] = None

    def get_database_models(self) -> List[Type[Any]]:
        """声明插件自有数据库模型，由宿主在启动时统一建表与释放连接池。"""
        return [SubtitleManualJob, SubtitleCaptchaTask]

    # 应用配置并按当前开关调整定时扫描。
    def init_plugin(self, config: dict = None):
        self.__stop_periodic_worker()
        if not config:
            return

        self._enabled = bool(config.get("enabled"))
        self._host = self.__normalize_host(config.get("host"))
        self._web_base_url = self.__normalize_host(config.get("web_base_url"))
        self._runtime_web_base_url = ""
        self._search_path = str(config.get("search_path") or "/api/v1/moviepilot/subtitles/search")
        self._languages = str(config.get("languages") or "zh-cn,zh-tw")
        self._limit = int(config.get("limit") or 5)
        # Some providers may respond slowly in NAS environments; keep a safe minimum timeout.
        self._timeout = max(int(config.get("timeout") or 60), 60)
        self._overwrite = bool(config.get("overwrite"))
        self._notify = bool(config.get("notify", True))
        self._include_paths = str(config.get("include_paths") or "")
        self._exclude_paths = str(config.get("exclude_paths") or "")
        self._exclude_keywords = str(
            config.get("exclude_keywords") or "整理前,刷流,strm,stream,downloads,download,incoming,temp,cache"
        )
        self._manual_skip_keywords = str(config.get("manual_skip_keywords") or "")
        self._manual_subtitle_inbox_dir = str(config.get("manual_subtitle_inbox_dir") or "")
        recent_minutes = self.__to_int(config.get("manual_subtitle_recent_minutes"))
        self._manual_subtitle_recent_minutes = max(5, min(recent_minutes or 180, 10080))
        raw_embedded_mode = config.get("embedded_subtitle_skip_mode")
        if raw_embedded_mode is None and "skip_embedded_subtitle" in config:
            raw_embedded_mode = "any" if self.__to_bool(config.get("skip_embedded_subtitle"), default=True) else "off"
        self._embedded_subtitle_skip_mode = self.__normalize_embedded_subtitle_skip_mode(raw_embedded_mode)
        self._title_aliases = str(config.get("title_aliases") or "")
        self._auto_skip_cjk_documentary = self.__to_bool(config.get("auto_skip_cjk_documentary"), default=True)
        self._auto_timing_sync = self.__to_bool(config.get("auto_timing_sync"), default=True)
        max_offset = self.__to_int(config.get("auto_timing_max_offset_seconds"))
        self._auto_timing_max_offset_seconds = max(10, min(max_offset or 120, 600))
        self._periodic_enabled = self.__to_bool(config.get("periodic_enabled"), default=False)
        self._periodic_mode = self.__normalize_periodic_mode(config.get("periodic_mode"))
        periodic_hours = self.__to_int(config.get("periodic_interval_hours"))
        self._periodic_interval_hours = max(1, min(periodic_hours or 24, 168))
        self._periodic_daily_time = self.__normalize_daily_time(config.get("periodic_daily_time"))
        periodic_max_files = self.__to_int(config.get("periodic_max_files"))
        self._periodic_max_files = max(1, min(periodic_max_files or 200, 2000))
        self._periodic_recursive = self.__to_bool(config.get("periodic_recursive"), default=True)
        self._periodic_overwrite = self.__to_bool(config.get("periodic_overwrite"), default=False)
        self._manual_notice_cache = set()
        self._media_probe_cache = {}
        self._nfo_chinese_cache = {}
        self._season_embedded_hint_cache = {}
        self._recent_captcha_submits = {}
        self._legacy_db_migrated = False
        self.__migrate_legacy_plugin_data()
        self.__cleanup_captcha_tasks()
        self.__cleanup_manual_jobs()
        self.__start_periodic_worker()

    # 向宿主报告插件启用状态。
    def get_state(self) -> bool:
        return self._enabled

    # 将聊天指令映射到插件动作事件。
    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [
            {
                "cmd": "/sub",
                "event": EventType.PluginAction,
                "desc": "字幕助手主命令: /sub help|status|cap|scan|import",
                "category": "字幕",
                "data": {"action": "subtitle_agent_sub"},
            },
            {
                "cmd": "/subcap",
                "event": EventType.PluginAction,
                "desc": "提交字幕验证码(兼容): /subcap 任务ID 验证码",
                "category": "字幕",
                "data": {"action": "subtitle_agent_subcap"},
            },
            {
                "cmd": "/substatus",
                "event": EventType.PluginAction,
                "desc": "查询字幕任务状态: /substatus [任务ID]",
                "category": "字幕",
                "data": {"action": "subtitle_agent_substatus"},
            },
        ]

    # 声明各接口的请求方法和鉴权方式，验证码页单独校验令牌。
    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/download_subtitle",
                "endpoint": self.download_subtitle,
                "methods": ["GET"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "手动下载字幕",
                "description": "按标题信息调用 Subtitle Agent 搜索并下载字幕。",
            },
            {
                "path": "/download_subtitle_async",
                "endpoint": self.download_subtitle_async,
                "methods": ["GET"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "异步下载字幕",
                "description": "异步触发字幕搜索下载任务，立即返回任务ID，避免长耗时请求超时。",
            },
            {
                "path": "/job_status",
                "endpoint": self.job_status,
                "methods": ["GET"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "查看任务状态",
                "description": "查询异步字幕任务的执行状态和结果。",
            },
            {
                "path": "/notify_status",
                "endpoint": self.notify_status,
                "methods": ["GET"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "发送状态通知",
                "description": "通过 MoviePilot 通知渠道推送进度或结果消息。",
            },
            {
                "path": "/submit_captcha",
                "endpoint": self.submit_captcha,
                "methods": ["GET"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "提交字幕验证码",
                "description": "为待处理的 SubHD 验证码任务提交验证码并继续下载字幕。",
            },
            {
                "path": "/captcha_web",
                "endpoint": self.captcha_web,
                "methods": ["GET"],
                "allow_anonymous": True,
                "response_class": HTMLResponse,
                "responses": {
                    200: {"content": {"text/html": {}}},
                    401: {"content": {"text/html": {}}},
                    404: {"content": {"text/html": {}}},
                },
                "summary": "验证码网页回填",
                "description": "凭短期 web_token 或 API Key 打开网页查看最新验证码并提交，无需在TG手动输入命令。",
            },
            {
                "path": "/backfill_directory",
                "endpoint": self.backfill_directory,
                "methods": ["GET"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "补齐目录字幕",
                "description": "扫描目录中缺失字幕的视频文件并批量下载字幕。支持仅扫描刮削后目录，并排除整理前/刷流目录。",
            },
            {
                "path": "/debug_subtitle_presence",
                "endpoint": self.debug_subtitle_presence,
                "methods": ["GET"],
                "auth": "apikey",
                "response_model": Response[Dict[str, Any]],
                "summary": "调试字幕判定",
                "description": "返回指定媒体文件的字幕存在判定细节，便于排查误判。",
            },
        ]

    # 定时回填使用插件自身的工作线程，无需注册宿主任务。
    def get_service(self) -> List[Dict[str, Any]]:
        return []

    # 提供配置表单及初次加载时使用的默认值。
    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "overwrite", "label": "覆盖已有字幕"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "notify", "label": "发送结果通知"},
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "web_base_url",
                                            "label": "网页回填基地址(可选)",
                                            "placeholder": "http://<moviepilot-host>:5010",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "manual_subtitle_inbox_dir",
                                            "label": "手动字幕收件箱目录",
                                            "placeholder": "/media/downloads/subtitles_inbox",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "manual_subtitle_recent_minutes",
                                            "label": "收件箱最近时间窗口(分钟)",
                                            "type": "number",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "periodic_overwrite",
                                            "label": "定时任务覆盖已有字幕",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "periodic_enabled", "label": "启用定期自动补字幕"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "periodic_mode",
                                            "label": "执行方式",
                                            "items": [
                                                {"title": "每隔 N 小时（推荐）", "value": "interval"},
                                                {"title": "每天固定时间", "value": "daily"},
                                            ],
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "periodic_interval_hours",
                                            "label": "循环间隔(小时)",
                                            "type": "number",
                                            "placeholder": "24",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "periodic_daily_time",
                                            "label": "每日执行时间(HH:MM)",
                                            "placeholder": "03:30",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "periodic_max_files",
                                            "label": "单次最多扫描文件数",
                                            "type": "number",
                                            "placeholder": "200",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "periodic_recursive", "label": "扫描子目录(递归)"},
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "定期任务使用说明：执行方式选“每隔 N 小时”时只看“循环间隔”；选“每天固定时间”时只看“每日执行时间”。其余配置建议保持默认即可。",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "auto_timing_sync", "label": "自动校正字幕时间轴"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "auto_timing_max_offset_seconds",
                                            "label": "自动校时最大偏移(秒)",
                                            "type": "number",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "include_paths",
                                            "label": "仅扫描目录(刮削后)",
                                            "placeholder": "/media/library/tv,/media/library/movie",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "exclude_paths",
                                            "label": "回填排除目录",
                                            "placeholder": "/media/downloads,/media/整理前,/media/刷流",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "auto_skip_cjk_documentary",
                                            "label": "自动跳过中文纪录片",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "embedded_subtitle_skip_mode",
                                            "label": "内封字幕跳过策略",
                                            "items": [
                                                {"title": "仅内封中文字幕才跳过（推荐）", "value": "chinese"},
                                                {"title": "任意内封字幕都跳过（旧行为）", "value": "any"},
                                                {"title": "不因内封字幕跳过", "value": "off"},
                                            ],
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "manual_skip_keywords",
                                            "label": "手动跳过媒体关键词",
                                            "placeholder": "哈尔的移动城堡,无需字幕示例片名",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "title_aliases",
                                            "label": "标题别名映射",
                                            "placeholder": "短剧开始啦=コントが始まる; 黄石：法警小队=Marshals",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "exclude_keywords",
                                            "label": "回填排除关键词",
                                            "placeholder": "整理前,刷流,strm,stream,downloads,download,incoming,temp,cache",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "host",
                                            "label": "Subtitle Agent 地址",
                                            "placeholder": "http://127.0.0.1:8178",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "search_path",
                                            "label": "搜索接口路径",
                                            "placeholder": "/api/v1/moviepilot/subtitles/search",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "languages",
                                            "label": "字幕语言",
                                            "placeholder": "zh-cn,zh-tw",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "limit",
                                            "label": "单文件候选数量",
                                            "type": "number",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "timeout",
                                            "label": "HTTP超时(秒)",
                                            "type": "number",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "插件监听 transfer.complete 事件。建议配置“仅扫描目录”为刮削后媒体库路径，避免字幕写入下载/未整理目录。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "host": "http://127.0.0.1:8178",
            "web_base_url": "",
            "search_path": "/api/v1/moviepilot/subtitles/search",
            "languages": "zh-cn,zh-tw",
            "limit": 5,
            "timeout": 60,
            "overwrite": False,
            "notify": True,
            "include_paths": "",
            "exclude_paths": "",
            "exclude_keywords": "整理前,刷流,strm,stream,downloads,download,incoming,temp,cache",
            "manual_skip_keywords": "",
            "manual_subtitle_inbox_dir": "",
            "manual_subtitle_recent_minutes": 180,
            "embedded_subtitle_skip_mode": "chinese",
            "title_aliases": "",
            "auto_skip_cjk_documentary": True,
            "auto_timing_sync": True,
            "auto_timing_max_offset_seconds": 120,
            "periodic_enabled": False,
            "periodic_mode": "interval",
            "periodic_interval_hours": 24,
            "periodic_daily_time": "03:30",
            "periodic_max_files": 200,
            "periodic_recursive": True,
            "periodic_overwrite": False,
        }

    # 组装插件详情页展示的状态和使用说明。
    def get_page(self) -> List[dict]:
        last_result = self.get_data("last_result") or {}

        lines = [
            f"最近执行时间: {last_result.get('time') or '-'}",
            f"处理文件数: {last_result.get('total') or 0}",
            f"成功数: {last_result.get('success') or 0}",
            f"跳过数: {last_result.get('skipped') or 0}",
            f"排除数: {last_result.get('excluded') or 0}",
            f"失败数: {last_result.get('failed') or 0}",
        ]
        success_details = last_result.get("success_details") or []
        if success_details:
            lines.append("成功详情:")
            lines.extend(success_details[:10])
        errors = last_result.get("errors") or []
        if errors:
            lines.append("失败详情:")
            lines.extend(errors[:10])

        return [
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": [
                            {
                                "component": "VAlert",
                                "props": {
                                    "type": "info",
                                    "variant": "tonal",
                                    "text": "\n".join(lines),
                                },
                            }
                        ],
                    }
                ],
            }
        ]

    def __build_status_snapshot(self) -> Dict[str, Any]:
        """构建脱敏后的运行状态快照，供仪表板、桌面小组件与 Agent 只读工具共用。"""
        last_result = self.get_data("last_result") or {}
        if not isinstance(last_result, dict):
            last_result = {}
        captcha_tasks = self.__load_captcha_tasks()
        captcha_items: List[Dict[str, str]] = []
        for task_id, payload in sorted(
            captcha_tasks.items(),
            key=lambda pair: str((pair[1] or {}).get("updated_at") or (pair[1] or {}).get("created_at") or ""),
            reverse=True,
        ):
            if not isinstance(payload, dict):
                continue
            captcha_items.append({
                "task_id": str(task_id),
                "media_name": str(payload.get("media_name") or "未知媒体"),
                "updated_at": str(payload.get("updated_at") or payload.get("created_at") or ""),
            })
            if len(captcha_items) >= 6:
                break

        with self._manual_job_lock:
            self.__cleanup_manual_jobs()
            raw_jobs = self.__load_manual_jobs()
        recent_jobs: List[Dict[str, str]] = []
        for payload in sorted(
            raw_jobs.values(),
            key=lambda item: str((item or {}).get("updated_at") or ""),
            reverse=True,
        ):
            if not isinstance(payload, dict):
                continue
            recent_jobs.append({
                "job_id": str(payload.get("job_id") or ""),
                "media_name": str(payload.get("media_name") or payload.get("title") or "未知任务"),
                "status": str(payload.get("status") or ""),
                "message": str(payload.get("message") or ""),
                "updated_at": str(payload.get("updated_at") or ""),
            })
            if len(recent_jobs) >= 10:
                break

        mode = self.__normalize_periodic_mode(self._periodic_mode)
        schedule_text = (
            f"每日 {self._periodic_daily_time}"
            if mode == "daily"
            else f"每 {self._periodic_interval_hours} 小时"
        )
        return {
            "enabled": bool(self._enabled),
            "host_configured": bool(str(self._host or "").strip()),
            "periodic_enabled": bool(self._periodic_enabled),
            "periodic_schedule": schedule_text,
            "last_time": str(last_result.get("time") or "-"),
            "last_total": int(last_result.get("total") or 0),
            "last_success": int(last_result.get("success") or 0),
            "last_skipped": int(last_result.get("skipped") or 0),
            "last_excluded": int(last_result.get("excluded") or 0),
            "last_failed": int(last_result.get("failed") or 0),
            "pending_captchas": len(captcha_tasks),
            "captcha_items": captcha_items,
            "recent_jobs": recent_jobs,
        }

    # 声明仪表板可用的字幕概览卡片。
    def get_dashboard_meta(self) -> List[Dict[str, str]]:
        return [{"key": "overview", "name": "Subtitle Agent 状态"}]

    # 生成概览卡片内容及刷新配置。
    def get_dashboard(
        self,
        key: str = "",
        user_agent: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], List[dict]]]:
        del user_agent, kwargs
        if key not in ("", "overview"):
            return None
        snap = self.__build_status_snapshot()
        cols = {"cols": 12, "md": 6}
        attrs = {
            "title": "Subtitle Agent 状态",
            "subtitle": f"最近执行：{snap['last_time']}",
            "refresh": 60,
            "border": True,
        }
        status_chip_color = "success" if snap["enabled"] and snap["host_configured"] else "warning"
        status_text = (
            "运行中" if snap["enabled"] and snap["host_configured"]
            else ("未配置服务地址" if snap["enabled"] else "已停用")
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
                            {
                                "component": "VChip",
                                "props": {"color": status_chip_color, "variant": "tonal", "size": "small"},
                                "text": status_text,
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 6, "sm": 3},
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-caption text-medium-emphasis"},
                                "text": "成功",
                            },
                            {
                                "component": "div",
                                "props": {"class": "text-h6 text-success"},
                                "text": str(snap["last_success"]),
                            },
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 6, "sm": 3},
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-caption text-medium-emphasis"},
                                "text": "失败",
                            },
                            {
                                "component": "div",
                                "props": {"class": f"text-h6 {'text-error' if snap['last_failed'] > 0 else ''}"},
                                "text": str(snap["last_failed"]),
                            },
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 6, "sm": 3},
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-caption text-medium-emphasis"},
                                "text": "待验证",
                            },
                            {
                                "component": "div",
                                "props": {"class": f"text-h6 {'text-warning' if snap['pending_captchas'] > 0 else ''}"},
                                "text": str(snap["pending_captchas"]),
                            },
                        ],
                    },
                ],
            },
            {
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal", "density": "compact", "class": "mt-2"},
                "text": (
                    f"定时补字幕：{'开启（' + snap['periodic_schedule'] + '）' if snap['periodic_enabled'] else '关闭'}"
                    f" · 最近处理 {snap['last_total']} 个（跳过 {snap['last_skipped']} / 排除 {snap['last_excluded']}）"
                ),
            },
        ]
        summary_lines = [
            f"[待验证] {item['media_name']} ({item['task_id']})"
            for item in snap["captcha_items"][:3]
        ] + [
            f"[{job['status'] or 'unknown'}] {job['media_name']}"
            for job in snap["recent_jobs"][:3]
        ]
        if summary_lines:
            elements.append(
                {
                    "component": "div",
                    "props": {"class": "text-body-2 mt-2"},
                    "text": "；".join(summary_lines[:5]),
                }
            )
        return cols, attrs, elements

    # 注册移动端字幕概览小组件。
    def get_widgets(self) -> List[Dict[str, Any]]:
        return [
            {
                "key": "overview",
                "name": "字幕助手状态",
                "description": "展示最近补字幕结果、待处理验证码数量与定时任务状态",
                "kind": "metrics",
                "refresh": 60,
            }
        ]

    # 为小组件汇总运行状态和任务统计。
    def get_widget_data(self, key: str = "") -> Optional[Dict[str, Any]]:
        if key not in ("", "overview"):
            return None
        snap = self.__build_status_snapshot()
        items: List[Dict[str, Any]] = []
        for cap in snap["captcha_items"]:
            items.append({
                "id": f"cap-{cap['task_id']}",
                "title": cap["media_name"][:120],
                "subtitle": f"任务 {cap['task_id']}",
                "trailing": "待验证",
            })
            if len(items) >= 6:
                break
        if len(items) < 6:
            for job in snap["recent_jobs"]:
                items.append({
                    "id": f"job-{job['job_id'] or len(items)}",
                    "title": job["media_name"][:120],
                    "subtitle": job["message"][:160] or None,
                    "trailing": (job["status"] or "unknown")[:32],
                })
                if len(items) >= 6:
                    break
        if snap["enabled"] and snap["host_configured"]:
            message = "运行正常" if snap["last_failed"] == 0 else f"最近有 {snap['last_failed']} 项失败"
        elif snap["enabled"]:
            message = "已启用但未配置服务地址"
        else:
            message = "插件未启用"
        return {
            "title": "Subtitle Agent Bridge",
            "subtitle": f"最近执行 {snap['last_time']}",
            "kind": "metrics",
            "metrics": [
                {
                    "id": "last_success",
                    "label": "最近成功",
                    "value": str(snap["last_success"]),
                    "subValue": f"共 {snap['last_total']} 项",
                    "tone": "success",
                },
                {
                    "id": "last_failed",
                    "label": "最近失败",
                    "value": str(snap["last_failed"]),
                    "tone": "danger" if snap["last_failed"] > 0 else "muted",
                },
                {
                    "id": "pending_captchas",
                    "label": "待处理验证码",
                    "value": str(snap["pending_captchas"]),
                    "tone": "warning" if snap["pending_captchas"] > 0 else "success",
                },
                {
                    "id": "periodic_mode",
                    "label": "定时补字幕",
                    "value": "开启" if snap["periodic_enabled"] else "关闭",
                    "subValue": snap["periodic_schedule"] if snap["periodic_enabled"] else None,
                    "tone": "primary" if snap["periodic_enabled"] else "muted",
                },
            ],
            "items": items,
            "message": message,
        }

    # 声明下载、验证码与回填汇总通知类型。
    def get_notification_types(self) -> Optional[List[Any]]:
        try:
            from app.schemas.message import PluginNotificationSample, PluginNotificationType
        except Exception:
            return None
        return [
            PluginNotificationType(
                type="subtitle_downloaded",
                name="字幕下载结果",
                description="自动入库或手动触发字幕下载完成/失败时发送",
                sample=PluginNotificationSample(
                    title="Subtitle Agent 字幕下载结果",
                    text="媒体: Dune (2021)\n成功: 1，跳过: 0，失败: 0",
                ),
            ),
            PluginNotificationType(
                type="subtitle_captcha_required",
                name="验证码/人工处理提醒",
                description="字幕源触发人工验证码或需手动导入字幕包时发送",
                sample=PluginNotificationSample(
                    title="Subtitle Agent 需要人工处理",
                    text="媒体: 示例电影\n请通过通知中的验证码链接或 /sub import 完成处理",
                ),
            ),
            PluginNotificationType(
                type="subtitle_backfill_summary",
                name="目录补字幕汇总",
                description="目录扫描或定时补字幕任务完成时发送汇总结果",
                sample=PluginNotificationSample(
                    title="Subtitle Agent 补字幕结果",
                    text="共扫描 20 个视频，成功 3 个，跳过 17 个，排除 0 个，失败 0 个",
                ),
            ),
        ]

    # 为当前插件实例注册管理员可用的字幕工具。
    def get_agent_tools(self) -> List[Type[Any]]:
        try:
            from app.agent.tools.base import MoviePilotTool
        except Exception:
            return []

        cached = self._agent_tool_classes
        if cached is not None and cached[0] is MoviePilotTool:
            return list(cached[1])

        plugin_ref = weakref.ref(self)

        # 通过弱引用检查插件是否仍然有效且已启用。
        def _get_active_plugin() -> Optional["SubtitleAgentBridge"]:
            inst = plugin_ref()
            if inst is None or not inst.get_state():
                return None
            return inst

        # 优先交给宿主调度阻塞操作，避免占用事件循环。
        async def _call_blocking(tool_self: Any, func: Any, *args: Any, **kwargs: Any) -> Any:
            runner = getattr(tool_self, "run_blocking", None)
            if callable(runner):
                return await runner("plugin", func, *args, **kwargs)
            return await asyncio.to_thread(func, *args, **kwargs)

        _sensitive_keys = {
            "apikey",
            "api_key",
            "token",
            "web_token",
            "password",
            "cookie",
            "cookies",
            "authorization",
            "secret",
        }
        _sensitive_query_tokens = (
            "key",
            "token",
            "secret",
            "password",
            "passwd",
            "cookie",
            "auth",
            "sig",
        )
        _url_pattern = re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://[^\s\"'<>]+", re.IGNORECASE)
        _max_redact_depth = 4
        _truncate_list_keys = {"items", "skipped_files", "missing_files", "errors", "downloaded"}

        # 对查询参数中的敏感字段做遮蔽处理。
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
                if any(tok in qk.lower() for tok in _sensitive_query_tokens):
                    if "=" in qk:
                        cleaned_pairs.append((qk.split("=", 1)[0], "[REDACTED]"))
                    else:
                        cleaned_pairs.append((qk, "[REDACTED]"))
                    changed = True
                elif "://" in qk and not qv:
                    redacted_qk = _redact_url_value(qk, _depth=_depth + 1)
                    if redacted_qk != qk:
                        cleaned_pairs.append((redacted_qk, qv))
                        changed = True
                    else:
                        cleaned_pairs.append((qk, qv))
                elif "://" in qv:
                    redacted_qv = _redact_url_value(qv, _depth=_depth + 1)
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

        # 清除单个链接中的凭据及敏感参数。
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
                    new_head = _redact_url_value(frag_parts[0], _depth=_depth + 1)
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
                        new_seg = _redact_url_value(frag_parts[idx], _depth=_depth + 1)
                        if new_seg != frag_parts[idx]:
                            frag_parts[idx] = new_seg
                            frag_changed = True
                if frag_changed:
                    fragment = "?".join(frag_parts)
                    changed = True
            if not changed:
                return raw_url
            return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))

        # 处理工具输出中可能包含链接的字符串。
        def _redact_url_value(value: str, _depth: int = 0) -> str:
            if not value or "://" not in value:
                return value
            if _depth >= _max_redact_depth:
                return "[REDACTED_URL]"
            return _url_pattern.sub(lambda m: _redact_single_url(m, _depth=_depth), value)

        # 限制递归深度并清理嵌套结果中的敏感信息。
        def _sanitize_tool_data(value: Any, *, truncate_lists: bool = False) -> Any:
            if isinstance(value, dict):
                out: Dict[str, Any] = {}
                for k, v in value.items():
                    ks = str(k)
                    if ks.lower() in _sensitive_keys:
                        continue
                    if truncate_lists and isinstance(v, list) and ks in _truncate_list_keys:
                        out[ks] = [_sanitize_tool_data(item, truncate_lists=False) for item in v[:20]]
                    else:
                        out[ks] = _sanitize_tool_data(v, truncate_lists=False)
                return out
            if isinstance(value, list):
                return [_sanitize_tool_data(item, truncate_lists=False) for item in value]
            if isinstance(value, str):
                return _redact_url_value(value)
            return value

        # 只读查询字幕代理概况或指定任务。
        class SubtitleAgentStatusTool(MoviePilotTool):
            _plugin_ref: ClassVar[Optional[weakref.ReferenceType[Any]]] = plugin_ref
            required_channel_scopes: ClassVar[tuple[str, ...]] = ()
            name: str = Field(default="subtitle_agent_status", description="查询 Subtitle Agent Bridge 运行状态与任务")
            tags: list[str] = Field(default_factory=lambda: ["read", "plugin", "admin"])
            description: str = Field(
                default="只读查询 SubtitleAgentBridge 的运行状态、最近补字幕统计、待处理验证码数量及手动任务状态。",
                description="工具用途说明",
            )
            require_admin: bool = Field(default=True, description="仅管理员可调用")
            args_schema: Type[BaseModel] = Field(default=_SubtitleStatusInput, description="输入参数")

            # 提供查询状态时的工具进度提示。
            def get_tool_message(self, **kwargs: object) -> Optional[str]:
                job_id = str(kwargs.get("job_id") or "").strip()
                return f"查询字幕任务 {job_id} 状态" if job_id else "查询 Subtitle Agent Bridge 运行状态"

            # 按任务编号选择查询范围并清理返回数据。
            async def run(self, job_id: str = "", **kwargs: object) -> str:
                del kwargs
                inst = _get_active_plugin()
                if inst is None:
                    return json.dumps({"success": False, "message": "插件未启用或已重载"}, ensure_ascii=False)
                normalized = str(job_id or "").strip()
                if normalized:
                    resp = await _call_blocking(self, inst.job_status, job_id=normalized)
                    return json.dumps(
                        {
                            "success": bool(getattr(resp, "success", False)),
                            "message": _redact_url_value(str(getattr(resp, "message", ""))),
                            "data": _sanitize_tool_data(getattr(resp, "data", None)),
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                snap = await _call_blocking(self, inst._SubtitleAgentBridge__build_status_snapshot)
                return json.dumps({"success": True, "data": _sanitize_tool_data(snap)}, ensure_ascii=False, default=str)

        # 为管理员提供单条字幕下载能力。
        class SubtitleAgentDownloadTool(MoviePilotTool):
            _plugin_ref: ClassVar[Optional[weakref.ReferenceType[Any]]] = plugin_ref
            required_channel_scopes: ClassVar[tuple[str, ...]] = ()
            name: str = Field(default="subtitle_agent_download", description="异步触发字幕下载任务")
            tags: list[str] = Field(default_factory=lambda: ["write", "plugin", "admin"])
            description: str = Field(
                default="为指定影视异步提交 SubtitleAgentBridge 字幕搜索下载任务，返回任务 ID（不返回敏感密钥）。",
                description="工具用途说明",
            )
            require_admin: bool = Field(default=True, description="仅管理员可调用")
            args_schema: Type[BaseModel] = Field(default=_SubtitleDownloadInput, description="输入参数")

            # 提供本次下载的工具进度提示。
            def get_tool_message(self, **kwargs: object) -> Optional[str]:
                title = str(kwargs.get("title") or "").strip()
                return f"提交字幕下载任务：{title}" if title else "提交字幕下载任务"

            # 在已启用的实例上提交下载并清理返回数据。
            async def run(
                self,
                title: str,
                media_type: str = "movie",
                year: Optional[int] = None,
                season: Optional[int] = None,
                episode: Optional[int] = None,
                target_file: str = "",
                languages: str = "",
                **kwargs: object,
            ) -> str:
                del kwargs
                inst = _get_active_plugin()
                if inst is None:
                    return json.dumps({"success": False, "message": "插件未启用或已重载"}, ensure_ascii=False)
                resp = await _call_blocking(
                    self,
                    inst.download_subtitle_async,
                    title=title,
                    media_type=media_type,
                    year=year,
                    season=season,
                    episode=episode,
                    target_file=target_file,
                    languages=languages,
                )
                return json.dumps(
                    {
                        "success": bool(getattr(resp, "success", False)),
                        "message": _redact_url_value(str(getattr(resp, "message", ""))),
                        "data": _sanitize_tool_data(getattr(resp, "data", None)),
                    },
                    ensure_ascii=False,
                    default=str,
                )

        # 为管理员提供可预演的目录回填能力。
        class SubtitleAgentBackfillTool(MoviePilotTool):
            _plugin_ref: ClassVar[Optional[weakref.ReferenceType[Any]]] = plugin_ref
            required_channel_scopes: ClassVar[tuple[str, ...]] = ()
            name: str = Field(default="subtitle_agent_backfill", description="扫描目录并补齐缺失字幕")
            tags: list[str] = Field(default_factory=lambda: ["write", "plugin", "admin"])
            description: str = Field(
                default="扫描指定媒体目录并查漏补齐缺失字幕，默认 dry_run=true 仅预演扫描，单次最多 200 个文件。",
                description="工具用途说明",
            )
            require_admin: bool = Field(default=True, description="仅管理员可调用")
            args_schema: Type[BaseModel] = Field(default=_SubtitleBackfillInput, description="输入参数")

            # 提供本次扫描的工具进度提示。
            def get_tool_message(self, **kwargs: object) -> Optional[str]:
                directory = str(kwargs.get("directory") or "").strip()
                action = "预演扫描" if kwargs.get("dry_run", True) else "补齐字幕"
                return f"{action}目录：{directory}" if directory else f"{action}目录"

            # 按文件上限和预演开关执行回填。
            async def run(
                self,
                directory: str,
                recursive: bool = True,
                media_type: str = "",
                name_contains: str = "",
                overwrite: bool = False,
                max_files: int = 20,
                dry_run: bool = True,
                **kwargs: object,
            ) -> str:
                del kwargs
                inst = _get_active_plugin()
                if inst is None:
                    return json.dumps({"success": False, "message": "插件未启用或已重载"}, ensure_ascii=False)
                raw_max = 20 if max_files is None else int(max_files)
                bounded_max = max(1, min(raw_max, 200))
                resp = await _call_blocking(
                    self,
                    inst.backfill_directory,
                    directory=directory,
                    recursive=bool(recursive),
                    media_type=media_type,
                    name_contains=name_contains,
                    overwrite=bool(overwrite),
                    max_files=bounded_max,
                    dry_run=bool(dry_run),
                )
                return json.dumps(
                    {
                        "success": bool(getattr(resp, "success", False)),
                        "message": _redact_url_value(str(getattr(resp, "message", ""))),
                        "data": _sanitize_tool_data(getattr(resp, "data", None), truncate_lists=True),
                    },
                    ensure_ascii=False,
                    default=str,
                )

        classes: List[Type[Any]] = [
            SubtitleAgentStatusTool,
            SubtitleAgentDownloadTool,
            SubtitleAgentBackfillTool,
        ]
        self._agent_tool_classes = (MoviePilotTool, classes)
        return list(classes)

    # 停止后台任务并释放实例关联的资源。
    def stop_service(self):
        self._agent_tool_classes = None
        self._db_ready_engine = None
        self.__stop_periodic_worker()

    def close(self) -> None:
        """释放后台定时补字幕线程资源。"""
        self.stop_service()

    # 依据扫描配置启动后台线程，避免重复调度。
    def __start_periodic_worker(self) -> None:
        if not self._enabled or not self._periodic_enabled:
            return
        if not self._host:
            logger.warning("[SubtitleAgentBridge] 定期补字幕已启用但未配置 Subtitle Agent 地址，已跳过启动")
            return
        include_paths = self.__merge_csv_values(self._include_paths)
        if not include_paths:
            logger.warning("[SubtitleAgentBridge] 定期补字幕已启用但未配置仅扫描目录，已跳过启动")
            return

        stop_event = threading.Event()
        thread = threading.Thread(
            target=self.__periodic_worker_loop,
            args=(stop_event,),
            name="SubtitleAgentBridgePeriodic",
            daemon=True,
        )
        self._periodic_stop_event = stop_event
        self._periodic_thread = thread
        thread.start()
        mode = self.__normalize_periodic_mode(self._periodic_mode)
        if mode == "daily":
            logger.info(
                f"[SubtitleAgentBridge] 定期补字幕任务已启动: 每日 {self._periodic_daily_time} 执行，"
                f"单次最多扫描 {self._periodic_max_files} 个文件"
            )
        else:
            logger.info(
                f"[SubtitleAgentBridge] 定期补字幕任务已启动: 每 {self._periodic_interval_hours} 小时执行一次，"
                f"单次最多扫描 {self._periodic_max_files} 个文件"
            )

    # 通知工作线程退出并等待停止。
    def __stop_periodic_worker(self) -> None:
        stop_event = self._periodic_stop_event
        thread = self._periodic_thread
        if stop_event is not None:
            stop_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)
        self._periodic_stop_event = None
        self._periodic_thread = None

    # 按间隔或每日时刻等待下一轮回填。
    def __periodic_worker_loop(self, stop_event: threading.Event) -> None:
        mode = self.__normalize_periodic_mode(self._periodic_mode)
        if mode == "daily":
            while not stop_event.is_set():
                wait_seconds = self.__seconds_until_daily_run(self._periodic_daily_time)
                if stop_event.wait(wait_seconds):
                    break
                self.__run_periodic_backfill_once()
            return

        interval_seconds = max(3600, int(self._periodic_interval_hours) * 3600)
        while not stop_event.is_set():
            self.__run_periodic_backfill_once()
            if stop_event.wait(interval_seconds):
                break

    # 使用定时任务配置执行一轮目录扫描。
    def __run_periodic_backfill_once(self) -> None:
        if not self._enabled or not self._periodic_enabled:
            return
        if not self._host:
            return

        include_paths = self.__merge_csv_values(self._include_paths)
        if not include_paths:
            return
        start_offset = max(0, self.__to_int(self.get_data("periodic_scan_offset")) or 0)

        if not self._periodic_run_lock.acquire(blocking=False):
            logger.info("[SubtitleAgentBridge] 定期补字幕任务仍在执行中，跳过本轮")
            return

        try:
            response = self.backfill_directory(
                apikey=settings.API_TOKEN,
                directory=include_paths[0],
                recursive=self._periodic_recursive,
                media_type="",
                languages=self._languages,
                name_contains="",
                include_paths="",
                exclude_paths="",
                exclude_keywords="",
                title_aliases="",
                overwrite=self._periodic_overwrite,
                max_files=self._periodic_max_files,
                limit=self._limit,
                start_offset=start_offset,
            )
            if isinstance(getattr(response, "data", None), dict):
                next_offset = max(0, self.__to_int(response.data.get("next_offset")) or 0)
                self.save_data("periodic_scan_offset", next_offset)
            elif start_offset:
                self.save_data("periodic_scan_offset", 0)
            success = bool(getattr(response, "success", False))
            message = str(getattr(response, "message", ""))
            if success:
                logger.info(f"[SubtitleAgentBridge] 定期补字幕完成: {message}")
            else:
                logger.warning(f"[SubtitleAgentBridge] 定期补字幕失败: {message}")
        except Exception as err:
            logger.error(f"[SubtitleAgentBridge] 定期补字幕异常: {str(err)}")
        finally:
            self._periodic_run_lock.release()

    if _USER_MESSAGE_EVENT is not None:
        # 从用户消息识别字幕指令和验证码回复。
        @eventmanager.register(_USER_MESSAGE_EVENT)
        def handle_user_message(self, event: Event):
            if not self._enabled or not self._host:
                return

            event_data = event.event_data or {}
            text = self.__extract_user_message_text(event_data)
            if not text:
                return

            message_context = self.__extract_message_context(event_data)
            if self.__is_sub_ascii_command(text):
                self.__handle_sub_ascii_command(
                    text=text,
                    message_context=message_context,
                )
                return
            if self.__is_subtitle_zh_command(text):
                self.__handle_subtitle_zh_command(
                    text=text,
                    message_context=message_context,
                )
                return

            parsed = self.__parse_captcha_reply(text)
            if parsed is None:
                if re.match(r"^\s*/?substatus\s+(?:scan|subscan|查漏|补字幕|补全)\b", text, re.IGNORECASE):
                    scan_arg = re.sub(
                        r"^\s*/?substatus\s+(?:scan|subscan|查漏|补字幕|补全)\b",
                        "",
                        text,
                        flags=re.IGNORECASE,
                    ).strip()
                    self.__handle_subtitle_zh_command(
                        text=f"/字幕 查漏 {scan_arg}".strip(),
                        message_context=message_context,
                    )
                    return
                if re.match(r"^\s*/?subscan(?:\s+.*)?\s*$", text, re.IGNORECASE):
                    scan_arg = re.sub(r"^\s*/?subscan\b", "", text, flags=re.IGNORECASE).strip()
                    self.__handle_subtitle_zh_command(
                        text=f"/字幕 查漏 {scan_arg}".strip(),
                        message_context=message_context,
                    )
                    return
                if re.match(r"^\s*/?substatus(?:\s+[A-Za-z0-9]{4,32})?\s*$", text, re.IGNORECASE):
                    job_id_match = re.match(r"^\s*/?substatus(?:\s+([A-Za-z0-9]{4,32}))?\s*$", text, re.IGNORECASE)
                    job_id = job_id_match.group(1) if job_id_match else ""
                    self.__post_message_to_context(
                        title="Subtitle Agent 任务状态",
                        text=self.__render_manual_job_status(job_id=job_id),
                        message_context=message_context,
                    )
                    return
                if re.match(r"^\s*/?subcap(?:tcha)?\b", text, re.IGNORECASE):
                    self.__post_message_to_context(
                        title="Subtitle Agent 验证码格式错误",
                        text=self.__subtitle_command_help_text(error_only=True),
                        message_context=message_context,
                    )
                    return
                if re.match(r"^\s*/?subhelp\s*$", text, re.IGNORECASE) or re.match(
                    r"^\s*/?subcap(?:tcha)?\s*$", text, re.IGNORECASE
                ):
                    self.__post_message_to_context(
                        title="Subtitle Agent 验证码帮助",
                        text=self.__subtitle_command_help_text(),
                        message_context=message_context,
                    )
                return

            task_id, code = parsed
            if self.__is_duplicate_captcha_submit(
                task_id=task_id,
                code=code,
                message_context=message_context,
            ):
                return
            self.__submit_captcha_task(
                task_id=task_id,
                code=code,
                message_context=message_context,
            )

    # 将已注册的插件动作分发给对应指令处理器。
    @eventmanager.register(EventType.PluginAction)
    def handle_plugin_action(self, event: Event):
        if not self._enabled or not self._host or not event or not event.event_data:
            return

        event_data = event.event_data or {}
        action = str(event_data.get("action") or "").strip().lower()
        if action not in {
            "subtitle_agent_sub",
            "subtitle_agent_subcap",
            "subtitle_agent_substatus",
            "subtitle_agent_zhcmd",
        }:
            return

        message_context = self.__extract_message_context(event_data)
        arg_str = str(event_data.get("arg_str") or "").strip()
        fallback_text = self.__extract_user_message_text(event_data)

        if action == "subtitle_agent_sub":
            full_text = str(fallback_text or "").strip()
            if not full_text:
                full_text = f"/sub {arg_str}".strip()
            if not self.__is_sub_ascii_command(full_text):
                full_text = f"/sub {arg_str}".strip()
            self.__handle_sub_ascii_command(
                text=full_text,
                message_context=message_context,
            )
            return

        if action == "subtitle_agent_zhcmd":
            full_text = str(fallback_text or "").strip()
            if not full_text:
                full_text = f"/字幕 {arg_str}".strip()
            if not self.__is_subtitle_zh_command(full_text):
                full_text = f"/字幕 {arg_str}".strip()
            self.__handle_subtitle_zh_command(
                text=full_text,
                message_context=message_context,
            )
            return

        if action == "subtitle_agent_substatus":
            status_arg = self.__extract_command_args(
                command="substatus",
                arg_str=arg_str,
                fallback_text=fallback_text,
            )
            scan_trigger = re.match(r"^(?:scan|subscan|查漏|补字幕|补全)(?:\s+(.*))?\s*$", status_arg or "", re.IGNORECASE)
            if scan_trigger:
                extra = str(scan_trigger.group(1) or "").strip()
                self.__handle_subtitle_zh_command(
                    text=f"/字幕 查漏 {extra}".strip(),
                    message_context=message_context,
                )
                return
            job_id_match = re.match(r"^([A-Za-z0-9]{4,32})", status_arg or "")
            job_id = job_id_match.group(1) if job_id_match else ""
            self.__post_message_to_context(
                title="Subtitle Agent 任务状态",
                text=self.__render_manual_job_status(job_id=job_id),
                message_context=message_context,
            )
            return

        cap_arg = self.__extract_command_args(
            command="subcap",
            arg_str=arg_str,
            fallback_text=fallback_text,
        )
        parsed = self.__parse_captcha_reply(cap_arg) or self.__parse_captcha_reply(f"/字幕 验证码 {cap_arg}")
        if parsed is None:
            self.__post_message_to_context(
                title="Subtitle Agent 验证码格式错误",
                text=self.__subtitle_command_help_text(error_only=True),
                message_context=message_context,
            )
            return

        task_id, code = parsed
        if self.__is_duplicate_captcha_submit(
            task_id=task_id,
            code=code,
            message_context=message_context,
        ):
            return
        self.__submit_captcha_task(
            task_id=task_id,
            code=code,
            message_context=message_context,
        )

    # 仅对符合条件的本地视频入库事件尝试下载字幕。
    @eventmanager.register(EventType.TransferComplete)
    def download_on_transfer_complete(self, event: Event):
        if not self._enabled:
            return
        if not self._host:
            logger.warning("[SubtitleAgentBridge] 未配置 Subtitle Agent 地址")
            return

        event_data = event.event_data or {}
        mediainfo = event_data.get("mediainfo")
        transferinfo = event_data.get("transferinfo")
        meta = event_data.get("meta")

        if not mediainfo or not transferinfo:
            return

        # MoviePilot V3 会广播音乐整理事件，字幕插件仅处理影视文件。
        if (
            getattr(mediainfo, "type", None) == MediaType.MUSIC
            or type(mediainfo).__name__ == "MusicInfo"
        ):
            return

        target_item = getattr(transferinfo, "target_item", None)
        target_diritem = getattr(transferinfo, "target_diritem", None)
        target_storage = (
            getattr(target_item, "storage", None)
            or getattr(target_diritem, "storage", None)
        )
        if not self.__is_local_storage(target_storage):
            logger.info(
                f"[SubtitleAgentBridge] 跳过非本地存储入库事件: storage={target_storage}"
            )
            return

        file_list = getattr(transferinfo, "file_list_new", None) or []
        if not file_list:
            return

        total = 0
        success = 0
        skipped = 0
        errors = []
        success_details = []
        include_paths = self.__merge_csv_values(self._include_paths)
        excluded_paths = self.__merge_csv_values(self._exclude_paths)
        excluded_keywords = self.__merge_csv_values(self._exclude_keywords)

        for media_file in file_list:
            if not self.__is_video_file(media_file):
                continue
            media_path = Path(media_file)
            if not self.__is_included_path(media_path, include_paths):
                logger.info(f"[SubtitleAgentBridge] 跳过非库目录文件: {media_file}")
                continue
            if self.__is_excluded_path(media_path, excluded_paths, excluded_keywords):
                logger.info(f"[SubtitleAgentBridge] 跳过排除目录文件: {media_file}")
                continue
            parsed_context = self.__parse_media_context_from_file(
                media_path,
                forced_media_type="series" if getattr(mediainfo, "type", None) == MediaType.TV else "movie",
            )
            skip_reason = self.__skip_reason_for_media(media_path, parsed_context)
            if skip_reason:
                skipped += 1
                logger.info(f"[SubtitleAgentBridge] 跳过无需补字幕文件: {media_file} ({skip_reason})")
                continue
            total += 1
            state, message = self.__download_for_media_file(
                media_file=media_file,
                mediainfo=mediainfo,
                meta=meta,
            )
            if state:
                success += 1
                success_details.append(
                    f"{Path(media_file).name} -> {self.__format_success_target(message)}"
                )
            else:
                errors.append(f"{Path(media_file).name}: {message}")

        if total == 0:
            return

        failed = max(total - success, 0)
        result = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total": total,
            "success": success,
            "skipped": skipped,
            "failed": failed,
            "success_details": success_details[:200],
            "errors": errors,
        }
        self.save_data("last_result", result)

        if self._notify:
            text = f"处理 {total} 个视频，成功 {success} 个，跳过 {skipped} 个，失败 {failed} 个"
            success_lines = self.__render_success_details(success_details)
            if success_lines:
                text = f"{text}\n成功详情:\n" + "\n".join(success_lines)
            if errors:
                text = f"{text}\n" + "\n".join(errors[:5])
            self.post_message(
                mtype=MessageType.Plugin,
                notice_type="subtitle_downloaded",
                title="Subtitle Agent 字幕下载结果",
                text=text,
            )

    def download_subtitle(
        self,
        title: str,
        apikey: Optional[str] = None,
        media_type: str = "movie",
        year: Optional[int] = None,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        target_file: str = "",
        languages: str = "",
        request: FastAPIRequest = None,
    ) -> Response:
        """
        手动触发字幕下载，可由插件API调用：
        /api/v1/plugin/SubtitleAgentBridge/download_subtitle
        """
        if apikey and not self.__safe_eq(apikey, settings.API_TOKEN):
            return Response(success=False, message="API密钥错误")
        self.__remember_web_base_url(request)

        # 手动/API 触发时，尽量先解析 target_file 到媒体库真实文件，
        # 与入库/回填流程保持一致的“无需补字幕”跳过规则。
        target_file = self.__resolve_target_file_for_write(
            target_file=target_file,
            title=title,
            media_type=media_type,
            year=year,
            season=season,
            episode=episode,
        )
        if target_file:
            target_path = Path(target_file)
            if target_path.exists() and target_path.is_file() and self.__is_video_file(str(target_path)):
                normalized_type = self.__normalize_media_type(media_type)
                parsed_context = self.__parse_media_context_from_file(
                    target_path,
                    forced_media_type=normalized_type,
                )
                skip_reason = self.__skip_reason_for_media(target_path, parsed_context)
                if skip_reason:
                    return Response(
                        success=True,
                        message=f"跳过下载: {skip_reason}",
                        data={
                            "skipped": True,
                            "reason": skip_reason,
                            "target_file": str(target_path),
                        },
                    )

        payload = {
            "title": title,
            "type": "series" if media_type in ["tv", "series", "show"] else "movie",
            "year": year,
            "season": season,
            "episode": episode,
            "language": languages or self._languages,
            "limit": self._limit,
        }

        items, message = self.__search_items(payload)
        if not items:
            return Response(
                success=False,
                message=self.__normalize_failure_message(message, "未找到可用字幕"),
            )

        selected = self.__pick_item(
            items,
            preferred_languages=self.__split_languages(languages or self._languages),
        )
        content, subtitle_format, message, error_data = self.__download_item(selected)
        if not content:
            failure_message = self.__normalize_failure_message(message, "下载字幕失败")
            self.__maybe_notify_manual_download(
                media_name=self.__format_media_name(
                    title=title,
                    media_type=media_type,
                    year=year,
                    season=season,
                    episode=episode,
                ),
                failure_message=failure_message,
                items=items,
                target_file=target_file,
                preferred_languages=self.__split_languages(languages or self._languages),
                error_data=error_data,
                title=title,
                media_type=media_type,
                year=year,
                season=season,
                episode=episode,
            )
            response_data = self.__captcha_task_response_data(
                error_data=error_data,
                media_name=self.__format_media_name(
                    title=title,
                    media_type=media_type,
                    year=year,
                    season=season,
                    episode=episode,
                ),
                target_file=target_file,
                title=title,
                media_type=media_type,
                year=year,
                season=season,
                episode=episode,
                subtitle_language=(self.__split_languages(languages or self._languages)[:1] or ["zh"])[0],
            )
            return Response(success=False, message=failure_message, data=response_data)

        if not target_file:
            return Response(
                success=True,
                message="字幕下载成功（未写入文件，因 target_file 为空）",
                data={
                    "provider": selected.get("provider"),
                    "subtitle_id": selected.get("subtitle_id"),
                    "size": len(content),
                },
            )

        subtitle_language = selected.get("language") or (self.__split_languages(languages or self._languages)[:1] or ["zh"])[0]
        subtitle_path = self.__build_subtitle_path(
            target_file,
            subtitle_format,
            language=subtitle_language,
        )
        sync_note = ""
        try:
            subtitle_file = Path(subtitle_path)
            subtitle_file.parent.mkdir(parents=True, exist_ok=True)
            content, sync_note = self.__maybe_auto_sync_timing(
                content=content,
                subtitle_format=subtitle_format,
                media_file=Path(target_file),
                subtitle_file=subtitle_file,
            )
            subtitle_file.write_bytes(content)
        except Exception as err:
            return Response(success=False, message=f"写入字幕失败: {str(err)}")

        message = f"字幕下载完成: {subtitle_path}"
        if sync_note:
            message = f"{message}（{sync_note}）"

        return Response(
            success=True,
            message=message,
            data={
                "path": subtitle_path,
                "provider": selected.get("provider"),
                "subtitle_id": selected.get("subtitle_id"),
                "size": len(content),
                "sync": sync_note,
            },
        )

    # 创建后台下载任务并返回可供查询的编号。
    def download_subtitle_async(
        self,
        title: str,
        apikey: Optional[str] = None,
        media_type: str = "movie",
        year: Optional[int] = None,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        target_file: str = "",
        languages: str = "",
        request: FastAPIRequest = None,
    ) -> Response:
        if apikey and not self.__safe_eq(apikey, settings.API_TOKEN):
            return Response(success=False, message="API密钥错误")
        self.__remember_web_base_url(request)

        media_name = self.__format_media_name(
            title=title,
            media_type=media_type,
            year=year,
            season=season,
            episode=episode,
        )
        job_id = uuid4().hex[:8]
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        job_payload = {
            "job_id": job_id,
            "status": "queued",
            "title": title,
            "media_type": media_type,
            "year": year,
            "season": season,
            "episode": episode,
            "target_file": target_file,
            "languages": languages or self._languages,
            "media_name": media_name,
            "message": "任务排队中",
            "created_at": now_text,
            "updated_at": now_text,
        }
        self.__save_manual_job(job_id=job_id, payload=job_payload)

        worker = threading.Thread(
            target=self.__run_manual_download_job,
            kwargs={
                "job_id": job_id,
                "title": title,
                "media_type": media_type,
                "year": year,
                "season": season,
                "episode": episode,
                "target_file": target_file,
                "languages": languages or self._languages,
                "media_name": media_name,
            },
            daemon=True,
            name=f"subtitleagentbridge-manual-{job_id}",
        )
        worker.start()

        if self._notify:
            self.post_message(
                mtype=MessageType.Plugin,
                notice_type="subtitle_downloaded",
                title="Subtitle Agent 异步任务已提交",
                text=f"任务ID: {job_id}\n媒体: {media_name}",
            )

        return Response(
            success=True,
            message=f"任务已提交: {job_id}",
            data={
                "job_id": job_id,
                "status": "queued",
                "media_name": media_name,
            },
        )

    # 查询指定手动下载任务的进度。
    def job_status(self, apikey: Optional[str] = None, job_id: str = "") -> Response:
        if apikey and not self.__safe_eq(apikey, settings.API_TOKEN):
            return Response(success=False, message="API密钥错误")

        with self._manual_job_lock:
            self.__cleanup_manual_jobs()
            jobs = self.__load_manual_jobs()
        normalized_job_id = str(job_id or "").strip()
        if normalized_job_id:
            payload = jobs.get(normalized_job_id)
            if not isinstance(payload, dict):
                return Response(success=False, message="任务不存在或已过期")
            return Response(success=True, message="ok", data=payload)

        entries = list(jobs.values())
        entries.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
        return Response(success=True, message="ok", data={"total": len(entries), "jobs": entries[:30]})

    # 通过通知渠道报告当前运行状态。
    def notify_status(self, apikey: Optional[str] = None, text: str = "", title: str = "Subtitle Agent 状态") -> Response:
        if apikey and not self.__safe_eq(apikey, settings.API_TOKEN):
            return Response(success=False, message="API密钥错误")

        body = str(text or "").strip()
        if not body:
            return Response(success=False, message="text 不能为空")

        msg_title = str(title or "").strip() or "Subtitle Agent 状态"
        self.post_message(
            mtype=MessageType.Plugin,
            title=msg_title,
            text=body,
        )
        return Response(success=True, message="通知已发送")

    # 将任务记录整理成聊天消息。
    def __render_manual_job_status(self, job_id: str = "") -> str:
        with self._manual_job_lock:
            self.__cleanup_manual_jobs()
            jobs = self.__load_manual_jobs()
        normalized = str(job_id or "").strip()
        if normalized:
            job = jobs.get(normalized)
            if not isinstance(job, dict):
                return (
                    f"插件版本: v{self.plugin_version}\n"
                    "任务不存在或已过期\n"
                    "提示: /sub status 查看最近任务，/sub scan 50 触发查漏"
                )
            lines = [
                f"插件版本: v{self.plugin_version}",
                f"任务ID: {normalized}",
                f"状态: {self.__human_job_status(job.get('status'))}",
                f"媒体: {job.get('media_name') or job.get('title') or '未知媒体'}",
                f"更新时间: {job.get('updated_at')}",
                f"结果: {job.get('message') or ''}",
            ]
            status = str(job.get("status") or "").strip().lower()
            if status == "manual_required":
                lines.append("操作: /sub import 任务ID（支持 zip/rar/7z 整季包）")
            return "\n".join(lines)

        if not jobs:
            return f"插件版本: v{self.plugin_version}\n当前没有可查询任务"

        items = list(jobs.values())
        items.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
        lines = [f"插件版本: v{self.plugin_version}", "最近任务："]
        for item in items[:5]:
            lines.append(
                f"{item.get('job_id')} | {self.__human_job_status(item.get('status'))} | "
                f"{item.get('media_name') or item.get('title') or '未知媒体'} | "
                f"{item.get('updated_at')}"
            )
        return "\n".join(lines)

    # 将内部任务状态转换为可读文本。
    @staticmethod
    def __human_job_status(status: Any) -> str:
        key = str(status or "").strip().lower()
        if key == "captcha_required":
            return "等待验证码"
        if key == "manual_required":
            return "待手动导入"
        if key == "skipped":
            return "已跳过"
        if key == "queued":
            return "排队中"
        if key == "running":
            return "执行中"
        if key == "import_partial":
            return "部分成功"
        if key == "import_failed":
            return "导入失败"
        if key == "success":
            return "成功"
        if key == "failed":
            return "失败"
        return key or "未知"

    # 在后台执行下载并更新任务结果。
    def __run_manual_download_job(
        self,
        *,
        job_id: str,
        title: str,
        media_type: str,
        year: int,
        season: int,
        episode: int,
        target_file: str,
        languages: str,
        media_name: str,
    ) -> None:
        self.__update_manual_job(
            job_id=job_id,
            status="running",
            message="任务执行中",
        )
        try:
            response = self.download_subtitle(
                title=title,
                apikey=settings.API_TOKEN,
                media_type=media_type,
                year=year,
                season=season,
                episode=episode,
                target_file=target_file,
                languages=languages,
            )
            captcha_required = bool(
                (not response.success)
                and isinstance(response.data, dict)
                and str(response.data.get("captcha_task_id") or "").strip()
            )
            skipped = bool(
                response.success
                and isinstance(response.data, dict)
                and self.__to_bool(response.data.get("skipped"), default=False)
            )
            if skipped:
                status = "skipped"
            elif response.success:
                status = "success"
            elif captcha_required:
                status = "captcha_required"
            else:
                status = "failed"
            self.__update_manual_job(
                job_id=job_id,
                status=status,
                message=response.message,
                result_data=response.data if isinstance(response.data, dict) else {},
            )

            if self._notify:
                if captcha_required:
                    logger.info(f"[SubtitleAgentBridge] 异步任务 {job_id} 已进入验证码流程，跳过重复失败通知")
                    return
                if skipped:
                    notice_title = "Subtitle Agent 异步任务已跳过"
                else:
                    notice_title = "Subtitle Agent 异步任务成功" if response.success else "Subtitle Agent 异步任务失败"
                lines = [f"任务ID: {job_id}", f"媒体: {media_name}"]
                if isinstance(response.data, dict):
                    output_path = str(response.data.get("path") or "").strip()
                    if output_path:
                        lines.append(f"字幕: {output_path}")
                    captcha_task_id = str(response.data.get("captcha_task_id") or "").strip()
                    web_url = str(response.data.get("web_url") or "").strip()
                    if captcha_task_id:
                        lines.append("结果: 需要验证码")
                        lines.append(f"验证码任务: {captcha_task_id}")
                        if web_url:
                            lines.append(f"网页回填: {web_url}")
                if len(lines) == 2:
                    lines.append(f"结果: {response.message}")
                self.post_message(
                    mtype=MessageType.Plugin,
                    notice_type="subtitle_downloaded",
                    title=notice_title,
                    text="\n".join(lines),
                )
        except Exception as err:
            message = f"异步任务异常: {str(err)}"
            self.__update_manual_job(job_id=job_id, status="failed", message=message)
            logger.error(f"[SubtitleAgentBridge] {message}")
            if self._notify:
                self.post_message(
                    mtype=MessageType.Plugin,
                    notice_type="subtitle_downloaded",
                    title="Subtitle Agent 异步任务异常",
                    text=f"任务ID: {job_id}\n媒体: {media_name}\n{message}",
                )

    # 接收经 API 鉴权的验证码提交请求。
    def submit_captcha(self, task_id: str, code: str, apikey: Optional[str] = None, request: FastAPIRequest = None) -> Response:
        if apikey and not self.__safe_eq(apikey, settings.API_TOKEN):
            return Response(success=False, message="API密钥错误")
        self.__remember_web_base_url(request)
        return self.__submit_captcha_task(task_id=task_id, code=code)

    # 校验短期令牌或 API Key 后展示并处理验证码表单。
    def captcha_web(
        self,
        token: str = "",
        task_id: str = "",
        code: str = "",
        action: str = "",
        apikey: Optional[str] = None,
        request: FastAPIRequest = None,
    ) -> HTMLResponse:
        sec_headers = {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        }
        normalized_token = str(token or "").strip().lower()
        header_key = ""
        if request is not None:
            try:
                header_key = str((request.headers or {}).get("x-api-key") or "").strip()
            except Exception:
                header_key = ""
        provided_key = header_key or str(apikey or "").strip()
        expected_key = str(getattr(settings, "API_TOKEN", "") or "")
        has_valid_apikey = self.__safe_eq(provided_key, expected_key)

        if normalized_token:
            normalized_task_id = self.__find_captcha_task_id_by_web_token(normalized_token)
        else:
            if not has_valid_apikey:
                html = self.__render_captcha_web_html(
                    task_data=None,
                    result_text="未授权访问，请通过通知中的验证码链接打开页面。",
                    result_ok=False,
                )
                return HTMLResponse(content=html, status_code=401, headers=sec_headers)
            normalized_task_id = str(task_id or "").strip().lower()

        tasks = self.__load_captcha_tasks()
        task = tasks.get(normalized_task_id) if normalized_task_id else None
        if not isinstance(task, dict):
            html = self.__render_captcha_web_html(
                task_data=None,
                result_text="验证码任务不存在或已过期，请回到 Telegram 获取最新通知。",
                result_ok=False,
            )
            return HTMLResponse(content=html, status_code=404, headers=sec_headers)

        self.__remember_web_base_url(request)
        result: Optional[Response] = None
        normalized_action = str(action or "").strip().lower()
        normalized_code = str(code or "").strip()
        if normalized_action in self._refresh_code_keywords or normalized_code.lower() in self._refresh_code_keywords:
            result = self.__refresh_captcha_task(task_id=normalized_task_id)
        elif normalized_code:
            result = self.__submit_captcha_task(task_id=normalized_task_id, code=normalized_code)

        latest_tasks = self.__load_captcha_tasks()
        latest_task = latest_tasks.get(normalized_task_id)
        view_data = (
            self.__captcha_task_view_data(
                task_id=normalized_task_id,
                task=latest_task,
            )
            if latest_task
            else None
        )

        result_text = ""
        result_ok = False
        if isinstance(result, Response):
            result_text = str(result.message or "").strip()
            result_ok = bool(result.success)

        html = self.__render_captcha_web_html(
            task_data=view_data,
            result_text=result_text,
            result_ok=result_ok,
        )
        return HTMLResponse(
            content=html,
            status_code=200 if view_data or result_ok else 404,
            headers=sec_headers,
        )

    def backfill_directory(
        self,
        directory: str,
        apikey: Optional[str] = None,
        recursive: bool = True,
        media_type: str = "",
        languages: str = "",
        name_contains: str = "",
        include_paths: str = "",
        exclude_paths: str = "",
        exclude_keywords: str = "",
        title_aliases: str = "",
        overwrite: bool = False,
        max_files: int = 200,
        limit: int = 0,
        detail_limit: int = 0,
        dry_run: bool = False,
        start_offset: int = 0,
    ) -> Response:
        """
        扫描目录里没有字幕的视频文件并批量下载字幕。
        API:
        /api/v1/plugin/SubtitleAgentBridge/backfill_directory
        """
        if apikey and not self.__safe_eq(apikey, settings.API_TOKEN):
            return Response(success=False, message="API密钥错误")
        if not self._host:
            return Response(success=False, message="未配置 Subtitle Agent 地址")
        if not directory:
            return Response(success=False, message="directory 参数不能为空")

        recursive_flag = self.__to_bool(recursive, default=True)
        overwrite_flag = self.__to_bool(overwrite, default=self._overwrite)
        desired_type = self.__normalize_media_type(media_type)
        preferred_languages = self.__split_languages(languages or self._languages)
        selected_languages = ",".join(preferred_languages) if preferred_languages else self._languages
        effective_limit = self.__to_int(limit) or self._limit
        if effective_limit <= 0:
            effective_limit = self._limit
        dry_run_flag = self.__to_bool(dry_run, default=False)

        max_file_count = self.__to_int(max_files) or 200
        if max_file_count <= 0:
            max_file_count = 200
        start_offset_value = max(0, self.__to_int(start_offset) or 0)
        detail_count = self.__to_int(detail_limit) or self._dry_run_detail_limit
        if detail_count <= 0:
            detail_count = self._dry_run_detail_limit
        detail_count = min(detail_count, 10000)
        name_keyword = str(name_contains or "").strip()
        name_filter = name_keyword.lower()
        included_paths = self.__merge_csv_values(self._include_paths, include_paths)
        excluded_paths = self.__merge_csv_values(self._exclude_paths, exclude_paths)
        excluded_keywords = self.__merge_csv_values(self._exclude_keywords, exclude_keywords)
        alias_map = self.__merge_title_aliases(self._title_aliases, title_aliases)
        scan_roots = self.__collect_scan_roots(directory=directory, include_paths=included_paths)
        if not scan_roots:
            return Response(success=False, message="没有可扫描目录，请检查 directory/include_paths 配置")

        processed = 0
        success = 0
        skipped = 0
        excluded = 0
        failed = 0
        errors: List[str] = []
        downloaded: List[Dict[str, Any]] = []
        missing_files: List[Dict[str, Any]] = []
        skipped_files: List[Dict[str, Any]] = []

        matched_total = 0
        window_limit_reached = False
        seen_identities = set()
        try:
            for scan_root in scan_roots:
                file_iter = self.__iter_video_files(scan_root, recursive=recursive_flag)
                for video_file in file_iter:
                    identity = self.__file_identity(video_file)
                    if identity and identity in seen_identities:
                        continue
                    if identity:
                        seen_identities.add(identity)

                    if self.__is_excluded_path(
                        media_file=video_file,
                        excluded_paths=excluded_paths,
                        excluded_keywords=excluded_keywords,
                    ):
                        excluded += 1
                        continue

                    matched_total += 1
                    if matched_total <= start_offset_value:
                        continue
                    if processed >= max_file_count:
                        window_limit_reached = True
                        break

                    processed += 1

                    if not overwrite_flag and self.__has_subtitle(video_file):
                        skipped += 1
                        if dry_run_flag and len(skipped_files) < detail_count:
                            skipped_files.append(
                                {
                                    "video": str(video_file),
                                    "reason": "已有外挂字幕",
                                }
                            )
                        continue

                    parsed = self.__parse_media_context_from_file(video_file, forced_media_type=desired_type)
                    if name_filter and not self.__match_name_filter(
                        media_file=video_file,
                        parsed=parsed,
                        keyword=name_filter,
                    ):
                        processed -= 1
                        continue
                    skip_reason = self.__skip_reason_for_media(video_file, parsed)
                    if skip_reason:
                        skipped += 1
                        if dry_run_flag and len(skipped_files) < detail_count:
                            skipped_files.append(
                                {
                                    "video": str(video_file),
                                    "reason": skip_reason,
                                }
                            )
                        continue
                    if dry_run_flag:
                        missing_files.append(
                            {
                                "video": str(video_file),
                                "title": parsed.get("title") or video_file.stem,
                                "type": parsed.get("type"),
                                "year": parsed.get("year"),
                                "season": parsed.get("season"),
                                "episode": parsed.get("episode"),
                            }
                        )
                        continue

                    if not parsed.get("title"):
                        failed += 1
                        errors.append(f"{video_file.name}: 无法从文件名解析标题")
                        continue

                    payload = {
                        "title": parsed.get("title"),
                        "type": parsed.get("type"),
                        "year": parsed.get("year"),
                        "season": parsed.get("season"),
                        "episode": parsed.get("episode"),
                        "language": selected_languages,
                        "limit": effective_limit,
                    }

                    selected_title = payload.get("title")
                    items = []
                    message = None
                    for title_candidate in self.__build_title_candidates(
                        parsed_title=parsed.get("title"),
                        media_file=video_file,
                        name_keyword=name_keyword,
                        alias_map=alias_map,
                    ):
                        payload["title"] = title_candidate
                        items, message = self.__search_items(payload)
                        if items:
                            selected_title = title_candidate
                            break

                    if not items:
                        failed += 1
                        errors.append(
                            f"{video_file.name}: {self.__normalize_failure_message(message, '未找到字幕')}"
                        )
                        continue

                    selected = self.__pick_item(items, preferred_languages=preferred_languages)
                    content, subtitle_format, message, error_data = self.__download_item(selected)
                    if not content:
                        failure_message = self.__normalize_failure_message(message, "下载字幕失败")
                        self.__maybe_notify_manual_download(
                            media_name=self.__format_media_name(
                                title=str(selected_title or parsed.get("title") or video_file.stem),
                                media_type=str(parsed.get("type") or ""),
                                year=self.__to_int(parsed.get("year")),
                                season=self.__to_int(parsed.get("season")),
                                episode=self.__to_int(parsed.get("episode")),
                            ),
                            failure_message=failure_message,
                            items=items,
                            target_file=str(video_file),
                            preferred_languages=preferred_languages,
                            error_data=error_data,
                            title=str(selected_title or parsed.get("title") or video_file.stem),
                            media_type=str(parsed.get("type") or ""),
                            year=self.__to_int(parsed.get("year")),
                            season=self.__to_int(parsed.get("season")),
                            episode=self.__to_int(parsed.get("episode")),
                        )
                        failed += 1
                        errors.append(
                            f"{video_file.name}: {failure_message}"
                        )
                        continue

                    subtitle_language = selected.get("language") or (preferred_languages[:1] or ["zh"])[0]
                    subtitle_path = Path(
                        self.__build_subtitle_path(
                            str(video_file),
                            subtitle_format,
                            language=subtitle_language,
                        )
                    )
                    if subtitle_path.exists() and not overwrite_flag:
                        skipped += 1
                        continue

                    try:
                        subtitle_path.parent.mkdir(parents=True, exist_ok=True)
                        content, sync_note = self.__maybe_auto_sync_timing(
                            content=content,
                            subtitle_format=subtitle_format,
                            media_file=video_file,
                            subtitle_file=subtitle_path,
                        )
                        subtitle_path.write_bytes(content)
                    except Exception as err:
                        failed += 1
                        errors.append(f"{video_file.name}: 写入字幕失败: {str(err)}")
                        continue

                    success += 1
                    downloaded.append(
                        {
                            "video": str(video_file),
                            "subtitle": str(subtitle_path),
                            "title": selected_title,
                            "provider": selected.get("provider"),
                            "language": selected.get("language"),
                            "sync": sync_note,
                        }
                    )
                    if sync_note:
                        logger.info(f"[SubtitleAgentBridge] 批量补字幕成功: {subtitle_path} ({sync_note})")
                    else:
                        logger.info(f"[SubtitleAgentBridge] 批量补字幕成功: {subtitle_path}")

                if window_limit_reached:
                    break
        except Exception as err:
            return Response(success=False, message=f"扫描目录失败: {str(err)}")

        next_offset = 0
        if window_limit_reached:
            next_offset = start_offset_value + processed

        if processed == 0:
            if start_offset_value > 0 and matched_total > 0:
                self.save_data("periodic_scan_offset", 0)
                return Response(
                    success=True,
                    message=f"扫描游标到达末尾（候选 {matched_total}），已自动重置为从头开始",
                    data={
                        "directory": directory,
                        "scan_roots": [str(path) for path in scan_roots],
                        "recursive": recursive_flag,
                        "overwrite": overwrite_flag,
                        "dry_run": dry_run_flag,
                        "start_offset": start_offset_value,
                        "next_offset": 0,
                        "matched_total": matched_total,
                        "scanned": 0,
                        "processed": 0,
                        "total": 0,
                        "success": 0,
                        "skipped": 0,
                        "excluded": excluded,
                        "failed": 0,
                        "missing": 0,
                        "missing_files": [],
                        "skipped_files": [],
                        "items": [],
                        "errors": [],
                    },
                )
            if name_filter:
                return Response(success=False, message=f"目录中未找到匹配关键词的视频文件: {name_filter}")
            return Response(success=False, message="目录中未找到视频文件")

        result = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "scanned": processed,
            "total": processed,
            "success": success,
            "skipped": skipped,
            "excluded": excluded,
            "failed": failed,
            "dry_run": dry_run_flag,
            "missing": len(missing_files),
            "start_offset": start_offset_value,
            "next_offset": next_offset,
            "matched_total": matched_total,
            "skipped_files": skipped_files[:200],
            "success_details": [
                self.__format_backfill_success_detail(item)
                for item in downloaded[:200]
            ],
            "errors": errors,
        }
        self.save_data("last_result", result)

        if self._notify:
            if dry_run_flag:
                text = (
                    f"缺字幕扫描完成，共扫描 {processed} 个视频，"
                    f"缺字幕 {len(missing_files)} 个，跳过 {skipped} 个，排除 {excluded} 个"
                )
            else:
                text = (
                    f"补字幕完成，共扫描 {processed} 个视频，成功 {success} 个，"
                    f"跳过 {skipped} 个，排除 {excluded} 个，失败 {failed} 个"
                )
                success_lines = self.__render_success_details(
                    [self.__format_backfill_success_detail(item) for item in downloaded]
                )
                if success_lines:
                    text = f"{text}\n成功详情:\n" + "\n".join(success_lines)
            if errors:
                text = f"{text}\n" + "\n".join(errors[:5])
            self.post_message(
                mtype=MessageType.Plugin,
                notice_type="subtitle_backfill_summary",
                title="Subtitle Agent 扫描结果" if dry_run_flag else "Subtitle Agent 补字幕结果",
                text=text,
            )

        if dry_run_flag:
            message = (
                f"扫描 {processed} 个视频，缺字幕 {len(missing_files)}，"
                f"跳过 {skipped}，排除 {excluded}"
            )
        else:
            message = f"扫描 {processed} 个视频，成功 {success}，跳过 {skipped}，排除 {excluded}，失败 {failed}"
        return Response(
            success=failed == 0,
            message=message,
            data={
                "directory": directory,
                "scan_roots": [str(path) for path in scan_roots],
                "recursive": recursive_flag,
                "overwrite": overwrite_flag,
                "dry_run": dry_run_flag,
                "start_offset": start_offset_value,
                "next_offset": next_offset,
                "matched_total": matched_total,
                "name_contains": name_filter,
                "include_paths": included_paths,
                "exclude_paths": excluded_paths,
                "exclude_keywords": excluded_keywords,
                "languages": selected_languages,
                "scanned": processed,
                "processed": processed,
                "total": processed,
                "success": success,
                "skipped": skipped,
                "excluded": excluded,
                "failed": failed,
                "missing": len(missing_files),
                "missing_files": missing_files[:detail_count] if dry_run_flag else missing_files[:200],
                "skipped_files": skipped_files[:detail_count] if dry_run_flag else [],
                "items": downloaded[:50],
                "errors": errors[:50],
            },
        )

    # 按名称关键词筛选扫描候选文件。
    def __match_name_filter(
        self,
        *,
        media_file: Path,
        parsed: Optional[Dict[str, Any]],
        keyword: str,
    ) -> bool:
        key = str(keyword or "").strip().lower()
        if not key:
            return True

        parsed_title = self.__clean_title_text((parsed or {}).get("title") or "").lower()
        media_name = self.__clean_title_text(media_file.name).lower()
        parent_name = self.__clean_title_text(media_file.parent.name).lower()
        full_path = self.__normalize_path(str(media_file))

        return bool(
            (parsed_title and key in parsed_title)
            or (media_name and key in media_name)
            or (parent_name and key in parent_name)
            or (full_path and key in full_path)
        )

    # 为成功记录生成目标媒体标识。
    def __format_success_target(self, raw: Any) -> str:
        text = str(raw or "").strip()
        if not text:
            return "-"
        main = text.split(" (", 1)[0].strip()
        if not main:
            return text
        return Path(main).name or main

    # 格式化单条回填成功记录。
    def __format_backfill_success_detail(self, item: Dict[str, Any]) -> str:
        video_name = Path(str(item.get("video") or "")).name
        subtitle_name = Path(str(item.get("subtitle") or "")).name
        provider = str(item.get("provider") or "-").strip() or "-"
        sync_note = str(item.get("sync") or "").strip()
        detail = f"{video_name} -> {subtitle_name} [{provider}]"
        if sync_note:
            detail = f"{detail} ({sync_note})"
        return detail

    # 汇总成功明细并控制展示数量。
    def __render_success_details(self, details: List[str]) -> List[str]:
        clean = [str(item).strip() for item in details if str(item).strip()]
        if not clean:
            return []
        limit = max(1, self._notify_success_detail_limit)
        lines = clean[:limit]
        remaining = len(clean) - len(lines)
        if remaining > 0:
            lines.append(f"... 其余 {remaining} 条请在插件“查看数据”中查看")
        return lines

    def debug_subtitle_presence(self, media_file: str, apikey: Optional[str] = None) -> Response:
        """
        调试某个媒体文件的字幕存在判定：
        /api/v1/plugin/SubtitleAgentBridge/debug_subtitle_presence
        """
        if apikey and not self.__safe_eq(apikey, settings.API_TOKEN):
            return Response(success=False, message="API密钥错误")
        if not media_file:
            return Response(success=False, message="media_file 参数不能为空")

        path = Path(str(media_file))
        if not path.exists():
            return Response(success=False, message=f"文件不存在: {media_file}")
        if not path.is_file():
            return Response(success=False, message=f"不是文件: {media_file}")
        if not self.__is_video_file(str(path)):
            return Response(success=False, message=f"不是视频文件: {media_file}")

        parsed = self.__parse_media_context_from_file(path)
        has_subtitle, detail = self.__has_subtitle_detail(path)
        skip_reason = self.__skip_reason_for_media(path, parsed)
        probe = self.__probe_media_streams(path)
        return Response(
            success=True,
            message="ok",
            data={
                "media_file": str(path),
                "parsed": parsed,
                "has_subtitle": has_subtitle,
                "skip_reason": skip_reason,
                "probe": probe,
                "embedded_subtitle_skip_mode": self._embedded_subtitle_skip_mode,
                "detail": detail,
            },
        )

    # 为扫描到的单个视频检索字幕并处理写入结果。
    def __download_for_media_file(self, media_file: str, mediainfo: Any, meta: Any) -> Tuple[bool, str]:
        payload = self.__build_search_payload(mediainfo=mediainfo, meta=meta)
        items, message = self.__search_items(payload)
        if not items:
            return False, self.__normalize_failure_message(message, "未找到字幕")

        selected = self.__pick_item(items)
        content, subtitle_format, message, error_data = self.__download_item(selected)
        if not content:
            failure_message = self.__normalize_failure_message(message, "下载失败")
            self.__maybe_notify_manual_download(
                media_name=self.__format_media_name(
                    title=str(payload.get("title") or Path(media_file).stem),
                    media_type=str(payload.get("type") or ""),
                    year=self.__to_int(payload.get("year")),
                    season=self.__to_int(payload.get("season")),
                    episode=self.__to_int(payload.get("episode")),
                ),
                failure_message=failure_message,
                items=items,
                target_file=media_file,
                preferred_languages=self.__split_languages(self._languages),
                error_data=error_data,
                title=str(payload.get("title") or ""),
                media_type=str(payload.get("type") or ""),
                year=self.__to_int(payload.get("year")),
                season=self.__to_int(payload.get("season")),
                episode=self.__to_int(payload.get("episode")),
            )
            return False, failure_message

        subtitle_language = selected.get("language") or (self.__split_languages(self._languages)[:1] or ["zh"])[0]
        subtitle_path = self.__build_subtitle_path(
            media_file,
            subtitle_format,
            language=subtitle_language,
        )
        subtitle_file = Path(subtitle_path)

        if subtitle_file.exists() and not self._overwrite:
            return False, "字幕已存在且未启用覆盖"

        try:
            content, sync_note = self.__maybe_auto_sync_timing(
                content=content,
                subtitle_format=subtitle_format,
                media_file=Path(media_file),
                subtitle_file=subtitle_file,
            )
            subtitle_file.write_bytes(content)
        except Exception as err:
            return False, f"写入字幕失败: {str(err)}"

        if sync_note:
            logger.info(f"[SubtitleAgentBridge] 字幕下载完成: {subtitle_file} ({sync_note})")
            return True, f"{subtitle_path} ({sync_note})"

        logger.info(f"[SubtitleAgentBridge] 字幕下载完成: {subtitle_file}")
        return True, subtitle_path

    # 将宿主媒体身份与季集信息转换为代理搜索参数。
    def __build_search_payload(self, mediainfo: Any, meta: Any) -> Dict[str, Any]:
        media_type = "movie"
        if getattr(mediainfo, "type", None) == MediaType.TV:
            media_type = "series"

        season = getattr(mediainfo, "season", None)
        episode = getattr(meta, "begin_episode", None) if meta else None
        if not season and meta:
            season = getattr(meta, "begin_season", None)

        media_source, media_id = self.__resolve_media_identity(mediainfo)
        tmdbid = self.__to_int(getattr(mediainfo, "tmdb_id", None))
        if tmdbid is None and media_source == MediaSource.TMDB and media_id:
            tmdbid = self.__to_int(media_id)
        imdbid = getattr(mediainfo, "imdb_id", None)
        if not imdbid and media_source == MediaSource.IMDb and media_id:
            imdbid = str(media_id).strip()

        payload = {
            "title": getattr(mediainfo, "title", None) or getattr(mediainfo, "en_title", None),
            "type": media_type,
            "year": self.__to_int(getattr(mediainfo, "year", None)),
            "season": self.__to_int(season),
            "episode": self.__to_int(episode),
            "imdbid": imdbid,
            "tmdbid": tmdbid,
            "language": self._languages,
            "limit": self._limit,
        }
        return payload

    # 请求字幕代理并区分候选结果与请求错误。
    def __search_items(self, payload: Dict[str, Any]) -> Tuple[List[dict], Optional[str]]:
        search_url = self.__compose_url(self._search_path)
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(
            url=search_url,
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )

        try:
            with urlopen(request, timeout=self._timeout) as res:
                status_code = int(getattr(res, "status", 200))
                content = res.read()
        except Exception as err:
            return [], f"请求搜索接口失败: {str(err)}"

        if status_code != 200:
            return [], f"搜索接口返回错误: {status_code}"

        try:
            body = json.loads(content.decode("utf-8", errors="ignore"))
        except Exception as err:
            return [], f"解析搜索结果失败: {str(err)}"

        # 兼容 MoviePilot 包装格式
        if isinstance(body, dict) and "success" in body:
            if body.get("success") is True and isinstance(body.get("data"), dict):
                items = body.get("data", {}).get("items") or []
                item_list = items if isinstance(items, list) else []
                if item_list:
                    return item_list, body.get("message")
                return [], str(body.get("message") or "未找到字幕")
            return [], str(body.get("message") or "字幕检索失败")

        # 兼容标准格式
        items = body.get("items") if isinstance(body, dict) else []
        return items if isinstance(items, list) else [], None

    # 按配置的语言顺序选择候选，未匹配时采用首项。
    def __pick_item(self, items: List[dict], preferred_languages: Optional[List[str]] = None) -> dict:
        preferred_langs = preferred_languages or self.__split_languages(self._languages)
        for lang in preferred_langs:
            for item in items:
                if str(item.get("language") or "").lower().startswith(lang.lower()):
                    return item
        return items[0]

    # 获取候选字幕内容并保留需要验证码的响应信息。
    def __download_item(self, item: dict) -> Tuple[Optional[bytes], str, Optional[str], Optional[dict]]:
        download_url = item.get("download_url")
        if not download_url:
            return None, "srt", "候选字幕缺少下载地址", None

        full_url = self.__compose_url(download_url)
        try:
            request = Request(
                url=full_url,
                headers={"Accept": "*/*"},
                method="GET",
            )
            with urlopen(request, timeout=self._timeout) as res:
                status_code = int(getattr(res, "status", 200))
                content_type = str(res.headers.get("Content-Type") or "").lower()
                content = res.read()
        except Exception as err:
            return None, "srt", f"请求下载接口失败: {str(err)}", None

        if status_code != 200:
            return None, "srt", f"下载接口返回错误: {status_code}", None

        if "application/json" in content_type:
            try:
                body = json.loads(content.decode("utf-8", errors="ignore"))
            except Exception:
                body = None
            if isinstance(body, dict) and "success" in body and body.get("success") is not True:
                error_data = body.get("data") if isinstance(body.get("data"), dict) else None
                return None, "srt", str(body.get("message") or "字幕下载失败"), error_data

        if not content:
            return None, "srt", "下载内容为空", None

        subtitle_format = str(item.get("format") or item.get("subtitle_format") or "srt").lower()
        return content, subtitle_format, None, None

    # 在有可用参考字幕时尝试校准时间轴。
    def __maybe_auto_sync_timing(
        self,
        *,
        content: bytes,
        subtitle_format: str,
        media_file: Path,
        subtitle_file: Path,
    ) -> Tuple[bytes, str]:
        if not self._auto_timing_sync:
            return content, ""

        fmt = str(subtitle_format or "").strip().lower()
        if fmt not in {"srt", "ass", "ssa", "vtt"}:
            return content, ""
        if not media_file.exists() or not media_file.is_file():
            return content, ""

        source_text = self.__decode_subtitle_text(content)
        if not source_text:
            return content, ""

        source_times = self.__extract_cue_times(source_text, fmt)
        if len(source_times) < 8:
            return content, ""

        refs = self.__collect_reference_subtitles(media_file, subtitle_file)
        if not refs:
            return content, ""

        max_offset_ms = max(10, self._auto_timing_max_offset_seconds) * 1000
        best_offset_ms: Optional[int] = None
        best_score = 0
        best_ref_name = ""

        for ref_path in refs:
            ref_fmt = ref_path.suffix.lower().lstrip(".")
            if ref_fmt not in {"srt", "ass", "ssa", "vtt"}:
                continue
            try:
                ref_content = ref_path.read_bytes()
            except Exception:
                continue
            ref_text = self.__decode_subtitle_text(ref_content)
            if not ref_text:
                continue
            ref_times = self.__extract_cue_times(ref_text, ref_fmt)
            if len(ref_times) < 8:
                continue

            estimated = self.__estimate_offset_ms(source_times, ref_times, max_offset_ms=max_offset_ms)
            if not estimated:
                continue

            offset_ms, score = estimated
            if score > best_score:
                best_score = score
                best_offset_ms = offset_ms
                best_ref_name = ref_path.name

        if best_offset_ms is None or abs(best_offset_ms) < 500:
            return content, ""

        shifted_text = self.__shift_subtitle_text(source_text, fmt, best_offset_ms)
        if not shifted_text or shifted_text == source_text:
            return content, ""

        note = f"自动校时 {best_offset_ms / 1000:+.1f}s, 参考 {best_ref_name}, 匹配 {best_score}"
        return shifted_text.encode("utf-8"), note

    # 选择同一视频的参考字幕，最多保留八份。
    def __collect_reference_subtitles(self, media_file: Path, subtitle_file: Path) -> List[Path]:
        refs: List[Path] = []
        prefix = media_file.stem
        for candidate in media_file.parent.iterdir():
            if not candidate.is_file():
                continue
            if candidate.suffix.lower() not in self._subtitle_suffixes:
                continue
            if candidate.stem != prefix and not candidate.stem.startswith(f"{prefix}."):
                continue
            if self.__normalize_path(str(candidate)) == self.__normalize_path(str(subtitle_file)):
                continue
            refs.append(candidate)

        # 优先选择英文参考字幕，同级按文件大小降序排列。
        def sort_key(path: Path) -> Tuple[int, int]:
            name = path.name.lower()
            prefer_en = 0 if any(tag in name for tag in [".en.", ".eng.", "english", "英文"]) else 1
            try:
                size = -int(path.stat().st_size)
            except Exception:
                size = 0
            return prefer_en, size

        refs.sort(key=sort_key)
        return refs[:8]

    # 尝试将字幕字节解码为可解析文本。
    @staticmethod
    def __decode_subtitle_text(content: bytes) -> str:
        encodings = ("utf-8-sig", "utf-16", "utf-16le", "utf-16be", "gb18030", "cp936", "big5", "cp950")
        for encoding in encodings:
            try:
                return content.decode(encoding)
            except Exception:
                continue
        return content.decode("utf-8", errors="ignore")

    # 从支持的字幕格式提取时间点供对齐使用。
    def __extract_cue_times(self, text: str, subtitle_format: str) -> List[int]:
        fmt = str(subtitle_format or "").strip().lower()
        if fmt == "srt":
            pattern = re.compile(
                r"(?m)(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})"
            )
            values = [self.__parse_srt_time(match.group(1)) for match in pattern.finditer(text)]
        elif fmt in {"ass", "ssa"}:
            pattern = re.compile(r"(?m)^(?:Dialogue|Comment):\s*\d+,(\d+:\d{2}:\d{2}\.\d{2}),")
            values = [self.__parse_ass_time_ms(match.group(1)) for match in pattern.finditer(text)]
        elif fmt == "vtt":
            pattern = re.compile(
                r"(?m)(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})\s*-->\s*"
                r"(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})"
            )
            values = [self.__parse_vtt_time(match.group(1)) for match in pattern.finditer(text)]
        else:
            values = []

        cleaned = sorted(value for value in values if value >= 0)
        return cleaned[:600]

    # 根据字幕时间分布估算整体偏移量。
    @staticmethod
    def __estimate_offset_ms(
        source_times: List[int],
        ref_times: List[int],
        *,
        max_offset_ms: int,
    ) -> Optional[Tuple[int, int]]:
        if not source_times or not ref_times:
            return None

        bin_ms = 500
        max_shift = int(max_offset_ms // bin_ms)
        src_bins: Dict[int, int] = {}
        ref_bins: Dict[int, int] = {}

        for value in source_times[:600]:
            key = int(round(value / bin_ms))
            src_bins[key] = src_bins.get(key, 0) + 1
        for value in ref_times[:600]:
            key = int(round(value / bin_ms))
            ref_bins[key] = ref_bins.get(key, 0) + 1

        if not src_bins or not ref_bins:
            return None

        # 以平移后各时间段重合的字幕条数计分。
        def score_for(shift: int) -> int:
            score = 0
            for key, count in src_bins.items():
                ref_count = ref_bins.get(key + shift, 0)
                if ref_count > 0:
                    score += min(count, ref_count)
            return score

        zero_score = score_for(0)
        best_shift = 0
        best_score = zero_score

        for shift in range(-max_shift, max_shift + 1):
            if shift == 0:
                continue
            current = score_for(shift)
            if current > best_score:
                best_score = current
                best_shift = shift

        min_required = max(6, min(sum(src_bins.values()), sum(ref_bins.values())) // 12)
        if best_shift == 0 or best_score < min_required:
            return None
        if best_score <= zero_score + 2:
            return None
        return best_shift * bin_ms, best_score

    # 按字幕格式选择时间轴调整方式。
    def __shift_subtitle_text(self, text: str, subtitle_format: str, offset_ms: int) -> str:
        fmt = str(subtitle_format or "").strip().lower()
        if fmt == "srt":
            return self.__shift_srt_text(text, offset_ms)
        if fmt in {"ass", "ssa"}:
            return self.__shift_ass_text(text, offset_ms)
        if fmt == "vtt":
            return self.__shift_vtt_text(text, offset_ms)
        return text

    # 平移 SRT 字幕的起止时间。
    def __shift_srt_text(self, text: str, offset_ms: int) -> str:
        pattern = re.compile(
            r"(?m)(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})"
        )

        # 替换匹配到的 SRT 时间段。
        def repl(match: re.Match) -> str:
            start_ms = self.__parse_srt_time(match.group(1))
            end_ms = self.__parse_srt_time(match.group(2))
            shifted_start = max(0, start_ms + offset_ms)
            shifted_end = max(shifted_start, end_ms + offset_ms)
            return f"{self.__format_srt_time(shifted_start)} --> {self.__format_srt_time(shifted_end)}"

        return pattern.sub(repl, text)

    # 平移 ASS 对白的时间轴。
    def __shift_ass_text(self, text: str, offset_ms: int) -> str:
        pattern = re.compile(
            r"(?m)^(?P<prefix>(?:Dialogue|Comment):\s*\d+,)"
            r"(?P<start>\d+:\d{2}:\d{2}\.\d{2}),"
            r"(?P<end>\d+:\d{2}:\d{2}\.\d{2})"
            r"(?P<suffix>,.*)$"
        )

        # 更新 ASS 对白行的时间字段。
        def repl(match: re.Match) -> str:
            start_ms = self.__parse_ass_time_ms(match.group("start"))
            end_ms = self.__parse_ass_time_ms(match.group("end"))
            shifted_start = max(0, start_ms + offset_ms)
            shifted_end = max(shifted_start, end_ms + offset_ms)
            return (
                f"{match.group('prefix')}"
                f"{self.__format_ass_time_ms(shifted_start)},"
                f"{self.__format_ass_time_ms(shifted_end)}"
                f"{match.group('suffix')}"
            )

        return pattern.sub(repl, text)

    # 平移 WebVTT 字幕的时间轴。
    def __shift_vtt_text(self, text: str, offset_ms: int) -> str:
        pattern = re.compile(
            r"(?m)(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})\s*-->\s*"
            r"(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})"
        )

        # 替换 WebVTT 时间段并保留文本内容。
        def repl(match: re.Match) -> str:
            start_ms = self.__parse_vtt_time(match.group(1))
            end_ms = self.__parse_vtt_time(match.group(2))
            shifted_start = max(0, start_ms + offset_ms)
            shifted_end = max(shifted_start, end_ms + offset_ms)
            return f"{self.__format_vtt_time(shifted_start)} --> {self.__format_vtt_time(shifted_end)}"

        return pattern.sub(repl, text)

    # 将 SRT 时间码转换为毫秒数。
    @staticmethod
    def __parse_srt_time(value: str) -> int:
        match = re.match(r"^(\d{2}):(\d{2}):(\d{2})[,.](\d{3})$", str(value).strip())
        if not match:
            return 0
        hour = int(match.group(1))
        minute = int(match.group(2))
        second = int(match.group(3))
        millisecond = int(match.group(4))
        return ((hour * 3600 + minute * 60 + second) * 1000) + millisecond

    # 按 SRT 的逗号分隔格式输出毫秒时间码。
    @staticmethod
    def __format_srt_time(value_ms: int) -> str:
        total = max(0, int(value_ms))
        hour, remain = divmod(total, 3_600_000)
        minute, remain = divmod(remain, 60_000)
        second, millisecond = divmod(remain, 1000)
        return f"{hour:02d}:{minute:02d}:{second:02d},{millisecond:03d}"

    # 将 ASS 时间码转换为毫秒数。
    @staticmethod
    def __parse_ass_time_ms(value: str) -> int:
        match = re.match(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$", str(value).strip())
        if not match:
            return 0
        hour = int(match.group(1))
        minute = int(match.group(2))
        second = int(match.group(3))
        centisecond = int(match.group(4))
        return ((hour * 3600 + minute * 60 + second) * 1000) + centisecond * 10

    # 按 ASS 的百分秒精度输出时间码。
    @staticmethod
    def __format_ass_time_ms(value_ms: int) -> str:
        total = max(0, int(value_ms))
        hour, remain = divmod(total, 3_600_000)
        minute, remain = divmod(remain, 60_000)
        second, millisecond = divmod(remain, 1000)
        centisecond = int(round(millisecond / 10.0))
        if centisecond >= 100:
            second += 1
            centisecond = 0
            if second >= 60:
                minute += 1
                second = 0
                if minute >= 60:
                    hour += 1
                    minute = 0
        return f"{hour}:{minute:02d}:{second:02d}.{centisecond:02d}"

    # 解析 WebVTT 时间码。
    @staticmethod
    def __parse_vtt_time(value: str) -> int:
        text = str(value).strip()
        parts = text.split(":")
        if len(parts) == 2:
            hour = 0
            minute = int(parts[0])
            second_part = parts[1]
        elif len(parts) == 3:
            hour = int(parts[0])
            minute = int(parts[1])
            second_part = parts[2]
        else:
            return 0
        sec_parts = second_part.split(".")
        if len(sec_parts) != 2:
            return 0
        second = int(sec_parts[0])
        millisecond = int(sec_parts[1].ljust(3, "0")[:3])
        return ((hour * 3600 + minute * 60 + second) * 1000) + millisecond

    # 生成 WebVTT 使用的时间码。
    @staticmethod
    def __format_vtt_time(value_ms: int) -> str:
        total = max(0, int(value_ms))
        hour, remain = divmod(total, 3_600_000)
        minute, remain = divmod(remain, 60_000)
        second, millisecond = divmod(remain, 1000)
        return f"{hour:02d}:{minute:02d}:{second:02d}.{millisecond:03d}"

    # 根据支持的视频扩展名筛选文件。
    @staticmethod
    def __is_video_file(path: str) -> bool:
        ext = Path(path).suffix.lower()
        return ext in {
            ".mp4",
            ".mkv",
            ".avi",
            ".wmv",
            ".flv",
            ".mov",
            ".m4v",
            ".ts",
            ".m2ts",
            ".webm",
        }

    # 按递归设置遍历目录内的视频。
    def __iter_video_files(self, root: Path, recursive: bool) -> Iterator[Path]:
        iterator = root.rglob("*") if recursive else root.iterdir()
        for path in iterator:
            if not path.is_file():
                continue
            if not self.__is_video_file(str(path)):
                continue
            yield path

    # 仅返回字幕检测结论，供快速判断是否需要回填。
    def __has_subtitle(self, media_file: Path) -> bool:
        present, _ = self.__has_subtitle_detail(media_file)
        return present

    # 返回字幕检测结论及对应匹配依据。
    def __has_subtitle_detail(self, media_file: Path) -> Tuple[bool, Dict[str, Any]]:
        prefix = media_file.stem
        subtitle_prefix = f"{prefix}."
        media_key_variants = self.__subtitle_match_keys(prefix)
        folder_key_variants = self.__subtitle_match_keys(media_file.parent.name)
        is_episode_media = bool(self._season_episode_pattern.search(prefix))
        media_episode_key = self.__season_episode_key(prefix)
        subtitle_candidates: List[Path] = []
        sibling_videos = 0
        debug: Dict[str, Any] = {
            "media_file": str(media_file),
            "media_prefix": prefix,
            "is_episode_media": is_episode_media,
            "media_episode_key": media_episode_key,
            "media_keys": sorted(media_key_variants),
            "folder_keys": sorted(folder_key_variants),
            "subtitle_candidates": [],
            "sibling_videos": 0,
            "matched_by": "",
        }

        for candidate in media_file.parent.iterdir():
            if not candidate.is_file():
                continue
            suffix = candidate.suffix.lower()
            if self.__is_video_file(str(candidate)):
                sibling_videos += 1
            if suffix not in self._subtitle_suffixes:
                continue
            subtitle_candidates.append(candidate)

            name = candidate.name
            candidate_key_variants = self.__subtitle_match_keys(candidate.stem)
            candidate_episode_key = self.__season_episode_key(candidate.stem)
            debug["subtitle_candidates"].append(
                {
                    "path": str(candidate),
                    "name": name,
                    "episode_key": candidate_episode_key,
                    "keys": sorted(candidate_key_variants),
                }
            )
            if name == f"{prefix}{suffix}" or name.startswith(subtitle_prefix):
                debug["matched_by"] = "exact_name_or_prefix"
                debug["sibling_videos"] = sibling_videos
                return True, debug
            if is_episode_media:
                if media_episode_key and candidate_episode_key and media_episode_key == candidate_episode_key:
                    debug["matched_by"] = "same_episode_key"
                    debug["sibling_videos"] = sibling_videos
                    return True, debug
                continue
            if not media_key_variants:
                continue
            if media_key_variants.intersection(candidate_key_variants) or folder_key_variants.intersection(
                candidate_key_variants
            ):
                debug["matched_by"] = "key_intersection"
                debug["sibling_videos"] = sibling_videos
                return True, debug

        debug["sibling_videos"] = sibling_videos
        if is_episode_media or not subtitle_candidates:
            return False, debug

        # Movie folders are often one title with multiple resolutions; allow shared sidecar subtitles.
        for candidate in subtitle_candidates:
            candidate_key_variants = self.__subtitle_match_keys(candidate.stem)
            if media_key_variants.intersection(candidate_key_variants) or folder_key_variants.intersection(
                candidate_key_variants
            ):
                debug["matched_by"] = "movie_shared_key_intersection"
                return True, debug

        if sibling_videos <= 3:
            debug["matched_by"] = "movie_folder_with_subtitles"
            return True, debug
        return False, debug

    # 从文件名提取用于比对的季集标识。
    def __season_episode_key(self, value: str) -> str:
        match = self._season_episode_pattern.search(str(value or ""))
        if not match:
            return ""
        season = int(match.group(1))
        episode = int(match.group(2))
        return f"s{season:02d}e{episode:02d}"

    # 构造视频与外挂字幕可共用的匹配键。
    def __subtitle_match_keys(self, raw_name: str) -> set:
        cleaned = self.__clean_title_text(raw_name)
        if not cleaned:
            return set()
        normalized = self.__normalize_subtitle_name_for_match(cleaned)
        if not normalized:
            return set()
        variants = {normalized}
        without_year = re.sub(r"\b(?:19|20)\d{2}\b", " ", normalized)
        without_year = re.sub(r"\s+", " ", without_year).strip()
        if without_year:
            variants.add(without_year)
        first_part = re.split(r"\s+-\s+", normalized, maxsplit=1)[0].strip()
        if first_part:
            variants.add(first_part)
        return variants

    # 规范化文件名以减少字幕标记对匹配的影响。
    def __normalize_subtitle_name_for_match(self, value: str) -> str:
        text = str(value or "").strip().lower()
        if not text:
            return ""
        text = re.sub(r"[_\.]+", " ", text)
        text = re.sub(r"[-\u2013\u2014]+", " - ", text)
        text = re.sub(r"\bzh[-_ ]?cn\b", " zhcn ", text)
        text = re.sub(r"\bzh[-_ ]?tw\b", " zhtw ", text)
        text = re.sub(r"\bzh[-_ ]?hans\b", " zhcn ", text)
        text = re.sub(r"\bzh[-_ ]?hant\b", " zhtw ", text)
        filtered_tokens: List[str] = []
        for token in re.split(r"\s+", text):
            item = token.strip()
            if not item:
                continue
            if item in self._subtitle_name_noise_tokens:
                continue
            filtered_tokens.append(item)
        normalized = " ".join(filtered_tokens)
        normalized = re.sub(r"\s*-\s*", " - ", normalized)
        normalized = re.sub(r"\s+", " ", normalized).strip(" -")
        return normalized

    # 根据媒体信息与跳过规则给出排除原因。
    def __skip_reason_for_media(self, media_file: Path, parsed: Optional[Dict[str, Any]] = None) -> str:
        manual_hit = self.__match_manual_skip_keyword(media_file=media_file, parsed=parsed)
        if manual_hit:
            return f"命中手动跳过关键词: {manual_hit}"

        parsed_ctx = parsed or self.__parse_media_context_from_file(media_file)
        normalized_path = self.__normalize_path(str(media_file))
        if self.__is_chinese_library_path(normalized_path):
            return "中文内容库（国产/华语目录）"
        if self.__is_chinese_by_nfo(media_file=media_file, parsed=parsed_ctx):
            return "媒体NFO标记为中文内容"
        if self.__is_likely_cjk_documentary(media_file=media_file, parsed=parsed_ctx):
            return "中文纪录片目录（规则推断）"
        if self.__is_likely_unclassified_cjk_series(media_file=media_file, parsed=parsed_ctx):
            return "未分类目录下中文剧集（规则推断）"

        probe = self.__probe_media_streams(media_file)
        skip_mode = self.__normalize_embedded_subtitle_skip_mode(self._embedded_subtitle_skip_mode)
        if skip_mode != "off":
            if probe.get("has_chinese_embedded_subtitle"):
                return "媒体已内封中文字幕"
            if skip_mode == "any":
                if probe.get("has_embedded_subtitle"):
                    return "媒体已内封字幕"
                if self.__is_anime_library_path(normalized_path) and self.__has_embedded_subtitle_sibling_hint(media_file):
                    return "同季样本已识别内封字幕（规则推断）"
        if probe.get("has_chinese_audio"):
            return "媒体含中文音轨"
        return ""

    # 查找用户配置中命中的跳过关键词。
    def __match_manual_skip_keyword(self, media_file: Path, parsed: Optional[Dict[str, Any]] = None) -> str:
        keywords = self.__split_csv(self._manual_skip_keywords)
        if not keywords:
            return ""

        parsed_title = ""
        if isinstance(parsed, dict):
            parsed_title = str(parsed.get("title") or "")

        candidates = [
            self.__normalize_path(str(media_file)),
            self.__normalize_path(str(media_file.parent)),
            self.__clean_title_text(media_file.stem).lower(),
            self.__clean_title_text(media_file.parent.name).lower(),
            self.__clean_title_text(parsed_title).lower(),
        ]

        for raw in keywords:
            raw_text = str(raw or "").strip()
            if not raw_text:
                continue
            normalized = self.__clean_title_text(raw_text).lower()
            if not normalized:
                normalized = raw_text.lower()
            for candidate in candidates:
                if candidate and normalized in candidate:
                    return raw_text
        return ""

    # 根据媒体库路径判断是否属于华语目录。
    def __is_chinese_library_path(self, normalized_path: str) -> bool:
        if any(marker in normalized_path for marker in self._chinese_library_markers):
            return True

        for segment in [item for item in normalized_path.split("/") if item]:
            if any(keyword in segment for keyword in self._chinese_library_keywords):
                return True
        return False

    # 结合关联的 NFO 文件判断华语媒体。
    def __is_chinese_by_nfo(self, media_file: Path, parsed: Optional[Dict[str, Any]] = None) -> bool:
        cache_key = self.__nfo_cache_key(media_file=media_file, parsed=parsed)
        if cache_key and cache_key in self._nfo_chinese_cache:
            return bool(self._nfo_chinese_cache.get(cache_key))

        result = False
        for nfo in self.__related_nfo_files(media_file=media_file, parsed=parsed):
            text = self.__read_text_file_safe(nfo, max_bytes=512 * 1024)
            if not text:
                continue
            if self.__nfo_indicates_chinese(text):
                result = True
                break

        if cache_key:
            self._nfo_chinese_cache[cache_key] = result
        return result

    # 为 NFO 识别结果生成缓存标识。
    def __nfo_cache_key(self, media_file: Path, parsed: Optional[Dict[str, Any]] = None) -> str:
        context = parsed or {}
        media_type = str(context.get("type") or "").lower()
        base_dir = media_file.parent
        if media_type == "series":
            for parent in media_file.parents[:3]:
                if re.match(r"(?i)^season\s*\d+", parent.name):
                    base_dir = parent.parent
                    break
        return self.__normalize_path(str(base_dir))

    # 收集当前视频及其所属剧集的元数据文件。
    def __related_nfo_files(self, media_file: Path, parsed: Optional[Dict[str, Any]] = None) -> List[Path]:
        context = parsed or {}
        media_type = str(context.get("type") or "").lower()
        candidates: List[Path] = []
        seen = set()

        # 去重并登记待检查的 NFO 路径。
        def add_candidate(path: Path) -> None:
            try:
                key = self.__normalize_path(str(path))
                if key in seen:
                    return
                seen.add(key)
                if path.exists() and path.is_file() and path.suffix.lower() == ".nfo":
                    candidates.append(path)
            except Exception:
                return

        add_candidate(media_file.with_suffix(".nfo"))
        add_candidate(media_file.parent / "movie.nfo")
        add_candidate(media_file.parent / "tvshow.nfo")

        if media_type == "series":
            show_root = media_file.parent
            for parent in media_file.parents[:3]:
                if re.match(r"(?i)^season\s*\d+", parent.name):
                    show_root = parent.parent
                    break
            add_candidate(show_root / "tvshow.nfo")
            add_candidate(show_root / f"{show_root.name}.nfo")
            try:
                for path in sorted(show_root.glob("*.nfo"))[:5]:
                    add_candidate(path)
            except Exception:
                pass
        else:
            movie_root = media_file.parent
            add_candidate(movie_root / f"{movie_root.name}.nfo")
            try:
                for path in sorted(movie_root.glob("*.nfo"))[:5]:
                    add_candidate(path)
            except Exception:
                pass

        return candidates

    # 限制元数据读取量并兼容文件不可读的情况。
    @staticmethod
    def __read_text_file_safe(path: Path, max_bytes: int = 262_144) -> str:
        try:
            raw = path.read_bytes()[:max_bytes]
        except Exception:
            return ""

        for encoding in ("utf-8", "utf-8-sig", "gb18030", "big5"):
            try:
                return raw.decode(encoding, errors="ignore").lower()
            except Exception:
                continue
        return raw.decode("latin-1", errors="ignore").lower()

    # 从 NFO 文本识别华语媒体线索。
    def __nfo_indicates_chinese(self, text: str) -> bool:
        lowered = str(text or "").lower()
        if not lowered:
            return False

        for marker in self._nfo_chinese_country_markers:
            if re.search(rf"<country>[^<]*{re.escape(marker)}[^<]*</country>", lowered):
                return True
            if re.search(rf"<countrycode>[^<]*{re.escape(marker)}[^<]*</countrycode>", lowered):
                return True

        for marker in self._nfo_chinese_language_markers:
            if re.search(rf"<(?:original)?language>[^<]*{re.escape(marker)}[^<]*</(?:original)?language>", lowered):
                return True
            if re.search(rf"<audio(?:language)?>[^<]*{re.escape(marker)}[^<]*</audio(?:language)?>", lowered):
                return True

        return False

    # 根据名称和路径推断未分类的中日韩剧集。
    def __is_likely_unclassified_cjk_series(self, media_file: Path, parsed: Optional[Dict[str, Any]] = None) -> bool:
        context = parsed or {}
        if str(context.get("type") or "").lower() != "series":
            return False

        normalized_path = self.__normalize_path(str(media_file))
        if any(marker in normalized_path for marker in self._foreign_library_markers):
            return False

        segments = [segment for segment in normalized_path.split("/") if segment]
        if "tv" not in segments:
            return False
        tv_index = segments.index("tv")
        if tv_index + 2 >= len(segments):
            return False

        show_segment = segments[tv_index + 1]
        season_segment = segments[tv_index + 2]
        if not re.match(r"(?i)^season\s*\d+", season_segment):
            return False
        if not self.__is_mostly_cjk_text(show_segment):
            return False
        return True

    # 结合目录与文件名判断中日韩纪录片。
    def __is_likely_cjk_documentary(self, media_file: Path, parsed: Optional[Dict[str, Any]] = None) -> bool:
        if not self._auto_skip_cjk_documentary:
            return False

        context = parsed or {}
        if str(context.get("type") or "").lower() != "series":
            return False

        normalized_path = self.__normalize_path(str(media_file))
        if "/tv/纪录片/" not in normalized_path:
            return False
        if any(marker in normalized_path for marker in self._foreign_library_markers):
            return False

        segments = [segment for segment in normalized_path.split("/") if segment]
        if "tv" not in segments:
            return False
        tv_index = segments.index("tv")
        if tv_index + 3 >= len(segments):
            return False

        category = segments[tv_index + 1]
        show_segment = segments[tv_index + 2]
        season_segment = segments[tv_index + 3]
        if category != "纪录片":
            return False
        if not re.match(r"(?i)^season\s*\d+", season_segment):
            return False

        show_name = re.sub(r"\(\d{4}\)", " ", show_segment)
        show_name = re.sub(r"\s+", " ", show_name).strip()
        return self.__is_mostly_cjk_text(show_name)

    # 从同目录文件寻找内嵌字幕线索。
    def __has_embedded_subtitle_sibling_hint(self, media_file: Path) -> bool:
        season_dir = media_file.parent
        season_key = self.__normalize_path(str(season_dir))
        if season_key in self._season_embedded_hint_cache:
            return bool(self._season_embedded_hint_cache.get(season_key))

        files: List[Path] = []
        try:
            for candidate in sorted(season_dir.iterdir()):
                if not candidate.is_file():
                    continue
                if not self.__is_video_file(str(candidate)):
                    continue
                files.append(candidate)
                if len(files) >= 30:
                    break
        except Exception:
            self._season_embedded_hint_cache[season_key] = False
            return False

        if len(files) < 4:
            self._season_embedded_hint_cache[season_key] = False
            return False

        checked = 0
        embedded_hits = 0
        for candidate in files:
            probe = self.__probe_media_streams(candidate)
            checked += 1
            if probe.get("has_embedded_subtitle"):
                embedded_hits += 1

        hint = checked >= 4 and embedded_hits >= 3 and (embedded_hits / max(checked, 1)) >= 0.35
        self._season_embedded_hint_cache[season_key] = hint
        return hint

    # 根据路径判断是否位于动漫媒体库。
    def __is_anime_library_path(self, normalized_path: str) -> bool:
        return any(marker in normalized_path for marker in self._anime_library_markers)

    # 估算标题是否以中日韩字符为主。
    @staticmethod
    def __is_mostly_cjk_text(text: str) -> bool:
        value = str(text or "").strip()
        if not value:
            return False
        cjk = re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", value)
        if not cjk:
            return False
        latin = re.findall(r"[a-zA-Z]", value)
        # Avoid skipping titles with obvious latin content.
        return len(latin) == 0

    # 结合缓存和可用的探测方式获取媒体流信息。
    def __probe_media_streams(self, media_file: Path) -> Dict[str, Any]:
        cache_key = self.__media_probe_cache_key(media_file)
        if cache_key and cache_key in self._media_probe_cache:
            return self._media_probe_cache[cache_key]

        result: Dict[str, Any] = {
            "has_embedded_subtitle": False,
            "has_chinese_embedded_subtitle": False,
            "has_chinese_audio": False,
            "probe_backend": "",
        }
        probe_errors: List[str] = []

        backends: List[Tuple[str, Any]] = [
            ("ffprobe", self.__probe_with_ffprobe),
            ("mediainfo", self.__probe_with_mediainfo),
            ("ffmpeg", self.__probe_with_ffmpeg),
            ("signature", self.__probe_with_signature),
        ]

        for backend_name, backend in backends:
            try:
                partial = backend(media_file)
            except FileNotFoundError:
                continue
            except Exception as error:
                probe_errors.append(f"{backend_name}:{error}")
                continue

            if not partial:
                continue

            result["has_embedded_subtitle"] = bool(
                result["has_embedded_subtitle"] or partial.get("has_embedded_subtitle")
            )
            result["has_chinese_embedded_subtitle"] = bool(
                result["has_chinese_embedded_subtitle"] or partial.get("has_chinese_embedded_subtitle")
            )
            result["has_chinese_audio"] = bool(result["has_chinese_audio"] or partial.get("has_chinese_audio"))
            if not result["probe_backend"] and (
                result["has_embedded_subtitle"]
                or result["has_chinese_embedded_subtitle"]
                or result["has_chinese_audio"]
            ):
                result["probe_backend"] = backend_name
            if result["has_chinese_embedded_subtitle"] or result["has_chinese_audio"]:
                break

        if not result["probe_backend"] and probe_errors:
            logger.debug(
                "[SubtitleAgentBridge] 媒体流探测失败，已使用默认判定: %s (%s)",
                media_file,
                "; ".join(probe_errors[:3]),
            )

        if cache_key:
            self._media_probe_cache[cache_key] = result
        return result

    # 解析 ffprobe 输出中的字幕流和音轨。
    def __probe_with_ffprobe(self, media_file: Path) -> Optional[Dict[str, bool]]:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_entries",
            "stream=codec_type:stream_tags=language,title",
            str(media_file),
        ]

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=self._probe_command_timeout_seconds,
        )
        if proc.returncode != 0:
            return None

        payload = json.loads(proc.stdout or "{}")
        streams = payload.get("streams") if isinstance(payload, dict) else []
        if not isinstance(streams, list):
            streams = []

        result = {"has_embedded_subtitle": False, "has_chinese_embedded_subtitle": False, "has_chinese_audio": False}
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            codec_type = str(stream.get("codec_type") or "").strip().lower()
            tags = stream.get("tags") if isinstance(stream.get("tags"), dict) else {}
            language = str(tags.get("language") or "")
            title = str(tags.get("title") or "")
            if codec_type == "subtitle":
                result["has_embedded_subtitle"] = True
                if self.__is_chinese_subtitle_stream(language=language, title=title):
                    result["has_chinese_embedded_subtitle"] = True
            elif codec_type == "audio" and self.__is_chinese_audio_stream(language=language, title=title):
                result["has_chinese_audio"] = True
            if result["has_chinese_embedded_subtitle"] and result["has_chinese_audio"]:
                break
        return result

    # 解析 MediaInfo 返回的媒体轨道信息。
    def __probe_with_mediainfo(self, media_file: Path) -> Optional[Dict[str, bool]]:
        cmd = ["mediainfo", "--Output=JSON", str(media_file)]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=self._probe_command_timeout_seconds,
        )
        if proc.returncode != 0:
            return None

        payload = json.loads(proc.stdout or "{}")
        media = payload.get("media") if isinstance(payload, dict) else {}
        tracks = media.get("track") if isinstance(media, dict) else []
        if not isinstance(tracks, list):
            tracks = []

        result = {"has_embedded_subtitle": False, "has_chinese_embedded_subtitle": False, "has_chinese_audio": False}
        for track in tracks:
            if not isinstance(track, dict):
                continue
            track_type = str(track.get("@type") or "").strip().lower()
            language = str(
                track.get("Language") or track.get("Language/String") or track.get("Language_String3") or ""
            )
            title = str(track.get("Title") or track.get("Title_More") or track.get("Title/String") or "")

            if track_type in {"text", "subtitle"}:
                result["has_embedded_subtitle"] = True
                if self.__is_chinese_subtitle_stream(language=language, title=title):
                    result["has_chinese_embedded_subtitle"] = True
            elif track_type == "audio" and self.__is_chinese_audio_stream(language=language, title=title):
                result["has_chinese_audio"] = True

            if result["has_chinese_embedded_subtitle"] and result["has_chinese_audio"]:
                break
        return result

    # 从 FFmpeg 的媒体描述中识别音轨与字幕。
    def __probe_with_ffmpeg(self, media_file: Path) -> Optional[Dict[str, bool]]:
        cmd = ["ffmpeg", "-hide_banner", "-i", str(media_file)]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=self._probe_command_timeout_seconds,
        )
        output = "\n".join([str(proc.stdout or ""), str(proc.stderr or "")]).strip()
        if not output:
            return None

        result = {"has_embedded_subtitle": False, "has_chinese_embedded_subtitle": False, "has_chinese_audio": False}
        for raw_line in output.splitlines():
            line = str(raw_line or "").strip().lower()
            if "stream #" not in line:
                continue
            if "subtitle:" in line:
                result["has_embedded_subtitle"] = True
                if self.__is_chinese_subtitle_stream(language="", title=line):
                    result["has_chinese_embedded_subtitle"] = True
            if "audio:" in line:
                if re.search(r"\((zh|zho|chi|chs|cht|cmn|yue)\)", line):
                    result["has_chinese_audio"] = True
                elif self.__is_chinese_audio_stream(language="", title=line):
                    result["has_chinese_audio"] = True
            if result["has_chinese_embedded_subtitle"] and result["has_chinese_audio"]:
                break
        return result

    # 采样文件首尾片段，通过容器标识推断媒体流。
    def __probe_with_signature(self, media_file: Path) -> Optional[Dict[str, bool]]:
        try:
            size = media_file.stat().st_size
            if size <= 0:
                return None
            chunk_size = min(4 * 1024 * 1024, size)
            with media_file.open("rb") as handle:
                head = handle.read(chunk_size)
                tail = b""
                if size > chunk_size * 2:
                    handle.seek(max(0, size - chunk_size))
                    tail = handle.read(chunk_size)
            payload = (head + tail).lower()
            if not payload:
                return None
        except Exception:
            return None

        subtitle_markers = (
            b"tx3g",  # MP4 mov_text
            b"wvtt",  # WebVTT in MP4
            b"stpp",  # TTML in MP4
            b"subrip",
            b"s_text/",
            b"s_ssa",
            b"s_ass",
            b"s_hdmv/pgs",
            b"dvb_subtitle",
            b"hdmv pgs",
            b"vobsub",
        )
        has_subtitle = any(marker in payload for marker in subtitle_markers)
        if not has_subtitle:
            return None

        return {"has_embedded_subtitle": True, "has_chinese_embedded_subtitle": False, "has_chinese_audio": False}

    # 根据字幕轨道信息识别中文。
    def __is_chinese_subtitle_stream(self, language: str, title: str) -> bool:
        lang = str(language or "").strip().lower().replace("_", "-")
        if lang in self._chinese_subtitle_lang_aliases or lang.startswith("zh"):
            return True
        title_text = str(title or "").strip().lower()
        if any(marker in title_text for marker in self._chinese_subtitle_title_markers):
            return True
        return False

    # 根据音轨信息识别中文。
    def __is_chinese_audio_stream(self, language: str, title: str) -> bool:
        lang = str(language or "").strip().lower().replace("_", "-")
        if lang in self._chinese_audio_lang_aliases or lang.startswith("zh"):
            return True
        title_text = str(title or "").strip().lower()
        if any(marker in title_text for marker in self._chinese_audio_title_markers):
            return True
        return False

    # 生成用于复用媒体探测结果的文件标识。
    @staticmethod
    def __media_probe_cache_key(media_file: Path) -> str:
        try:
            stat = media_file.stat()
            return f"{media_file}:{stat.st_size}:{stat.st_mtime_ns}"
        except Exception:
            return ""

    # 汇集可用于字幕检索的片名候选。
    def __build_title_candidates(
        self,
        parsed_title: Any,
        media_file: Path,
        name_keyword: str = "",
        alias_map: Optional[Dict[str, List[str]]] = None,
    ) -> List[str]:
        candidates: List[str] = []
        seen = set()

        keyword = name_keyword if self.__should_use_name_keyword(name_keyword) else ""
        alias_titles = self.__lookup_alias_titles(parsed_title=parsed_title, media_file=media_file, alias_map=alias_map or {})
        series_title = self.__extract_series_title(media_file)

        for raw_title in [parsed_title, *alias_titles, series_title, keyword, media_file.stem]:
            normalized = self.__clean_title_text(str(raw_title or ""))
            if not normalized:
                continue
            if self.__is_generic_title(normalized):
                continue
            key = normalized.lower()
            if key in seen:
                continue
            seen.add(key)
            candidates.append(normalized)

        return candidates

    # 判断文件名关键词是否适合参与检索。
    @staticmethod
    def __should_use_name_keyword(value: Any) -> bool:
        text = str(value or "").strip()
        if not text:
            return False
        compact = re.sub(r"\s+", "", text)
        return len(compact) >= 3

    # 清理标题中的发布和文件命名标记。
    def __clean_title_text(self, title: str) -> str:
        value = str(title or "")
        value = re.sub(r"[\[\(\{][^\]\)\}]*[\]\)\}]", " ", value)
        value = self._season_episode_pattern.sub(" ", value)
        value = re.sub(r"(?i)\bS\d{1,2}\b", " ", value)
        value = re.sub(r"(?i)\bseason\s*\d+\b", " ", value)
        value = re.sub(r"第\s*\d+\s*[季集话]", " ", value)
        value = self._year_pattern.sub(" ", value)
        value = re.sub(
            r"(?i)\b(2160p|1080p|720p|480p|x264|x265|h264|h265|hevc|hdr|dv|bluray|bdrip|web[-_. ]?dl|webrip|hdrip|dvdrip|aac|dts|atmos|remux|repack|proper|extended|paramount\+?|netflix|amzn|hmax|hbo|max|disney\+?|atvp)\b",
            " ",
            value,
        )
        value = re.sub(r"(?i)\b\d+audios?\b", " ", value)
        value = re.sub(r"-[A-Za-z0-9]{2,}$", " ", value)
        value = re.sub(r"[._]+", " ", value)
        value = re.sub(r"\s+", " ", value).strip(" -._")
        return value

    # 识别无法有效区分媒体的通用标题。
    @staticmethod
    def __is_generic_title(value: str) -> bool:
        text = str(value or "").strip().lower()
        if not text:
            return True
        if re.fullmatch(r"season\s*\d+", text):
            return True
        if re.fullmatch(r"s\d{1,2}", text):
            return True
        if re.fullmatch(r"第\s*\d+\s*[季集话]", text):
            return True
        if text in {"movie", "tv", "series"}:
            return True
        return False

    # 从剧集文件所在目录推断剧名。
    def __extract_series_title(self, media_file: Path) -> str:
        for parent in media_file.parents[:3]:
            title = self.__clean_title_text(parent.name)
            if not title:
                continue
            if self.__is_generic_title(title):
                continue
            return title
        return ""

    # 从本地视频路径提取搜索所需的媒体信息。
    def __parse_media_context_from_file(self, media_file: Path, forced_media_type: str = "") -> Dict[str, Any]:
        raw_name = media_file.stem
        cleaned = re.sub(r"[\[\(\{][^\]\)\}]*[\]\)\}]", " ", raw_name)

        season = None
        episode = None
        season_episode_match = self._season_episode_pattern.search(cleaned)
        if season_episode_match:
            season = self.__to_int(season_episode_match.group(1))
            episode = self.__to_int(season_episode_match.group(2))

        media_kind = self.__normalize_media_type(forced_media_type)
        if not media_kind:
            media_kind = "series" if season and episode else "movie"

        year = None
        year_match = self._year_pattern.search(raw_name) or self._year_pattern.search(cleaned)
        if year_match:
            year = self.__to_int(year_match.group(1))

        normalized_title = self.__clean_title_text(cleaned)

        if not normalized_title:
            normalized_title = self.__clean_title_text(media_file.parent.name)

        return {
            "title": normalized_title,
            "type": media_kind,
            "year": year,
            "season": season if media_kind == "series" else None,
            "episode": episode if media_kind == "series" else None,
        }

    # 将语言标识转换为字幕文件名使用的标签。
    @staticmethod
    def __normalize_subtitle_language_tag(language: Any, fallback: str = "zh") -> str:
        raw = str(language or "").strip().lower().replace("_", "-")
        if not raw:
            raw = str(fallback or "zh").strip().lower()

        # Plex external subtitle naming prefers ISO-like short language tags.
        if raw in {"zh", "chi", "zho", "chs", "cht", "zh-cn", "zh-sg", "zh-hans", "zh-tw", "zh-hk", "zh-mo", "zh-hant"}:
            return "zh"
        if raw in {"en", "eng", "en-us", "en-gb"}:
            return "en"
        if raw in {"ja", "jpn", "jp"}:
            return "ja"
        if raw in {"ko", "kor", "kr"}:
            return "ko"

        if raw.startswith("zh"):
            return "zh"

        token = re.split(r"[^a-z0-9]+", raw)[0]
        if re.fullmatch(r"[a-z]{2,3}", token or ""):
            return token
        return str(fallback or "zh").strip().lower() or "zh"

    # 在视频同目录按语言和格式构造字幕路径。
    @classmethod
    def __build_subtitle_path(cls, media_file: str, subtitle_format: str, language: Any = "zh") -> str:
        fmt = (subtitle_format or "srt").strip().lower()
        if not fmt:
            fmt = "srt"
        lang = cls.__normalize_subtitle_language_tag(language, fallback="zh")
        if not lang:
            return str(Path(media_file).with_suffix(f".{fmt}"))
        return str(Path(media_file).with_suffix(f".{lang}.{fmt}"))

    # 根据指定路径与媒体信息确定实际写入目标。
    def __resolve_target_file_for_write(
        self,
        *,
        target_file: str,
        title: str = "",
        media_type: str = "",
        year: Optional[int] = None,
        season: Optional[int] = None,
        episode: Optional[int] = None,
    ) -> str:
        raw_target = str(target_file or "").strip()
        if not raw_target:
            return ""

        target_path = Path(raw_target)
        if target_path.exists() and target_path.is_file() and self.__is_video_file(str(target_path)):
            return str(target_path)

        if not self.__should_resolve_target_file(raw_target):
            return raw_target

        include_paths = self.__merge_csv_values(self._include_paths)
        roots = self.__collect_scan_roots(directory="", include_paths=include_paths)
        if not roots:
            return raw_target

        expected_type = self.__normalize_media_type(media_type)
        expected_year = self.__to_int(year)
        expected_season = self.__to_int(season)
        expected_episode = self.__to_int(episode)
        expected_title = self.__clean_title_text(title).lower()
        if not expected_title:
            expected_title = self.__clean_title_text(Path(raw_target).stem).lower()

        best_path: Optional[Path] = None
        best_score = 0
        scanned = 0
        scan_limit = self._target_resolve_scan_limit
        normalized_target = self.__normalize_path(raw_target)
        if normalized_target.startswith("/tmp/") or normalized_target.startswith("/var/tmp/") or normalized_target.startswith("/dev/shm/"):
            # Manual/API test flows often pass temporary paths.
            # Raise scan budget to improve real library file resolution hit rate.
            scan_limit = max(scan_limit, 12000)
        if expected_title:
            scan_limit = max(scan_limit, 6000)

        for root in roots:
            for candidate in self.__iter_video_files(root, recursive=True):
                scanned += 1
                if scanned > scan_limit:
                    break
                parsed = self.__parse_media_context_from_file(candidate, forced_media_type=expected_type)
                score = self.__score_target_candidate(
                    parsed=parsed,
                    expected_title=expected_title,
                    expected_type=expected_type,
                    expected_year=expected_year,
                    expected_season=expected_season,
                    expected_episode=expected_episode,
                )
                if score > best_score:
                    best_score = score
                    best_path = candidate
            if scanned > scan_limit:
                break

        if best_path and best_score >= 55:
            logger.info(
                f"[SubtitleAgentBridge] 自动修正 target_file: {raw_target} -> {best_path} (score={best_score})"
            )
            return str(best_path)
        return raw_target

    # 按标题、年份和季集等信息评估目标文件匹配度。
    def __score_target_candidate(
        self,
        *,
        parsed: Dict[str, Any],
        expected_title: str,
        expected_type: str,
        expected_year: Optional[int],
        expected_season: Optional[int],
        expected_episode: Optional[int],
    ) -> int:
        score = 0
        parsed_title = self.__clean_title_text(parsed.get("title") or "").lower()
        parsed_type = self.__normalize_media_type(parsed.get("type"))
        parsed_year = self.__to_int(parsed.get("year"))
        parsed_season = self.__to_int(parsed.get("season"))
        parsed_episode = self.__to_int(parsed.get("episode"))

        if expected_title and parsed_title:
            if parsed_title == expected_title:
                score += 48
            elif expected_title in parsed_title or parsed_title in expected_title:
                score += 30
            else:
                ratio = SequenceMatcher(None, expected_title, parsed_title).ratio()
                score += int(ratio * 24)

        if expected_type:
            if parsed_type == expected_type:
                score += 14
            elif parsed_type:
                score -= 12

        if expected_year:
            if parsed_year == expected_year:
                score += 12
            elif parsed_year:
                score -= 8

        if expected_type == "series":
            if expected_season:
                if parsed_season == expected_season:
                    score += 14
                elif parsed_season:
                    score -= 10
            if expected_episode:
                if parsed_episode == expected_episode:
                    score += 28
                elif parsed_episode:
                    score -= 20

        return score

    # 判断指定路径是否还需要定位到具体视频。
    def __should_resolve_target_file(self, target_file: str) -> bool:
        normalized = self.__normalize_path(target_file)
        if not normalized:
            return False
        if normalized.startswith("/tmp/") or normalized.startswith("/var/tmp/") or normalized.startswith("/dev/shm/"):
            return True
        name = Path(target_file).name.lower()
        if any(flag in name for flag in ("verifynotif", "telegram", "post-update", "webfix", "user-trigger")):
            return True
        path = Path(target_file)
        return not path.exists()

    # 拆分逗号分隔的配置项。
    @staticmethod
    def __split_csv(value: Any) -> List[str]:
        return [item.strip() for item in str(value or "").split(",") if item and item.strip()]

    # 合并多组逗号分隔的配置值。
    @staticmethod
    def __merge_csv_values(*values: Any) -> List[str]:
        merged: List[str] = []
        seen = set()
        for value in values:
            for item in SubtitleAgentBridge.__split_csv(value):
                key = item.strip().lower()
                if not key or key in seen:
                    continue
                seen.add(key)
                merged.append(item.strip())
        return merged

    # 整理用户提供的标题别名映射。
    def __merge_title_aliases(self, *values: Any) -> Dict[str, List[str]]:
        alias_map: Dict[str, List[str]] = {}
        for value in values:
            if not value:
                continue
            chunks = re.split(r"[;\n]+", str(value))
            for chunk in chunks:
                pair = str(chunk or "").strip()
                if not pair:
                    continue
                key, sep, raw_values = pair.partition("=")
                if not sep:
                    key, sep, raw_values = pair.partition(":")
                if not sep:
                    continue
                source = self.__clean_title_text(key)
                if not source:
                    continue
                aliases = [
                    self.__clean_title_text(item)
                    for item in re.split(r"[|,]+", raw_values)
                    if self.__clean_title_text(item)
                ]
                if not aliases:
                    continue
                alias_map[source.lower()] = aliases
        return alias_map

    # 按当前片名查找可用于检索的别名。
    def __lookup_alias_titles(self, parsed_title: Any, media_file: Path, alias_map: Dict[str, List[str]]) -> List[str]:
        if not alias_map:
            return []

        keys = []
        parsed = self.__clean_title_text(parsed_title)
        series = self.__extract_series_title(media_file)
        if parsed:
            keys.append(parsed.lower())
        if series:
            keys.append(series.lower())

        aliases: List[str] = []
        seen = set()
        for key in keys:
            for item in alias_map.get(key, []):
                lowered = item.lower()
                if lowered in seen:
                    continue
                seen.add(lowered)
                aliases.append(item)
        return aliases

    # 优先使用包含目录，过滤无效和重复的扫描根目录。
    def __collect_scan_roots(self, directory: str, include_paths: List[str]) -> List[Path]:
        candidates = include_paths if include_paths else [directory]
        roots: List[Path] = []
        seen = set()
        for item in candidates:
            path = Path(str(item)).expanduser()
            if not path.exists() or not path.is_dir():
                continue
            key = self.__normalize_path(str(path))
            if key in seen:
                continue
            seen.add(key)
            roots.append(path)
        return roots

    # 将语言设置拆分为按优先级排列的标签。
    @staticmethod
    def __split_languages(languages: str) -> List[str]:
        return SubtitleAgentBridge.__split_csv(languages)

    # 使用设备号和 inode 识别指向同一文件的路径。
    @staticmethod
    def __file_identity(path: Path) -> str:
        try:
            stat = path.stat()
            return f"{stat.st_dev}:{stat.st_ino}"
        except Exception:
            return ""

    # 判断视频路径是否符合包含目录限制。
    def __is_included_path(self, media_file: Path, include_paths: List[str]) -> bool:
        if not include_paths:
            return True
        normalized_file = self.__normalize_path(str(media_file))
        for raw_path in include_paths:
            path_prefix = self.__normalize_path(raw_path)
            if not path_prefix:
                continue
            if normalized_file == path_prefix or normalized_file.startswith(f"{path_prefix}/"):
                return True
        return False

    # 根据排除目录与关键词过滤视频。
    def __is_excluded_path(self, media_file: Path, excluded_paths: List[str], excluded_keywords: List[str]) -> bool:
        normalized_file = self.__normalize_path(str(media_file))
        for raw_path in excluded_paths:
            path_prefix = self.__normalize_path(raw_path)
            if not path_prefix:
                continue
            if normalized_file == path_prefix or normalized_file.startswith(f"{path_prefix}/"):
                return True

        for keyword in excluded_keywords:
            key = str(keyword or "").strip().lower()
            if key and key in normalized_file:
                return True
        return False

    # 生成供通知展示的媒体名称。
    @staticmethod
    def __format_media_name(
        *,
        title: str,
        media_type: str = "",
        year: Optional[int] = None,
        season: Optional[int] = None,
        episode: Optional[int] = None,
    ) -> str:
        base = str(title or "").strip() or "未知媒体"
        media_key = str(media_type or "").strip().lower()
        if media_key in {"series", "tv", "show", "episode"} and season and episode:
            base = f"{base} S{int(season):02d}E{int(episode):02d}"
        if year:
            base = f"{base} ({int(year)})"
        return base

    # 判断候选字幕是否需要用户手动下载。
    @staticmethod
    def __requires_manual_download_notice(message: str) -> bool:
        lowered = str(message or "").strip().lower()
        return bool(lowered)

    # 在需要人工处理时发送候选链接和导入提示。
    def __maybe_notify_manual_download(
        self,
        *,
        media_name: str,
        failure_message: str,
        items: List[dict],
        target_file: str = "",
        preferred_languages: Optional[List[str]] = None,
        error_data: Optional[dict] = None,
        title: str = "",
        media_type: str = "",
        year: int = None,
        season: int = None,
        episode: int = None,
    ) -> None:
        if not self.__requires_manual_download_notice(failure_message):
            return

        preferred = preferred_languages or self.__split_languages(self._languages)
        subtitle_language = (preferred[:1] or ["zh"])[0]
        captcha_payload = self.__extract_captcha_payload(error_data)
        task_data = self.__create_captcha_task(
            captcha_payload=captcha_payload,
            media_name=media_name,
            target_file=target_file,
            title=title,
            media_type=media_type,
            year=year,
            season=season,
            episode=episode,
            subtitle_language=subtitle_language,
        )
        if not task_data and not items:
            return

        dedup_key = f"{media_name}|{target_file}|{failure_message}"
        if dedup_key in self._manual_notice_cache:
            return
        self._manual_notice_cache.add(dedup_key)

        manual_candidates = self.__pick_manual_notice_items(
            items,
            preferred_languages=preferred,
        )
        manual_job_id = self.__create_manual_import_job(
            media_name=media_name,
            title=title,
            media_type=media_type,
            year=year,
            season=season,
            episode=episode,
            target_file=target_file,
            subtitle_language=subtitle_language,
            failure_message=failure_message,
            candidates=manual_candidates,
        )
        text_lines = [f"媒体: {media_name}"]
        if target_file:
            text_lines.append(f"文件: {target_file}")
        if manual_job_id:
            text_lines.append(f"手动任务: {manual_job_id}")
        notice_title = "Subtitle Agent 需手动处理字幕"
        if task_data:
            notice_title = "Subtitle Agent 需要验证码"
            task_id = str(task_data.get("task_id") or "").strip()
            text_lines.append(f"任务ID: {task_id}")
            web_url = str(task_data.get("web_url") or "").strip()
            if web_url:
                text_lines.append(f"网页回填: {web_url}")
        else:
            text_lines.append(f"结果: {failure_message or '自动下载失败'}")
            if manual_candidates:
                text_lines.append("可手动处理链接：")
                for index, item in enumerate(manual_candidates, start=1):
                    provider = str(item.get("provider") or "-").strip() or "-"
                    sub_name = str(item.get("name") or item.get("title") or "").strip() or "未命名字幕"
                    link = self.__manual_item_link(item)
                    text_lines.append(f"{index}. {sub_name} [{provider}]")
                    if link:
                        text_lines.append(f"   {link}")
            else:
                text_lines.append("未获得可用候选链接，请在插件页面手动处理。")
        if manual_job_id:
            if self._manual_subtitle_inbox_dir:
                text_lines.append("下载字幕后发送: /sub import 任务ID（支持zip/rar/7z整季包）")
            else:
                text_lines.append("请先在插件配置“手动字幕收件箱目录”，再发送: /sub import 任务ID")

        if self._notify:
            self.post_message(
                mtype=MessageType.Plugin,
                notice_type="subtitle_captcha_required",
                title=notice_title,
                text="\n".join(text_lines),
            )

    # 记录手动导入所需的目标媒体与任务上下文。
    def __create_manual_import_job(
        self,
        *,
        media_name: str,
        title: str,
        media_type: str,
        year: Optional[int],
        season: Optional[int],
        episode: Optional[int],
        target_file: str,
        subtitle_language: str,
        failure_message: str,
        candidates: Optional[List[dict]] = None,
    ) -> str:
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        job_id = uuid4().hex[:8]
        normalized_candidates: List[Dict[str, Any]] = []
        for item in candidates or []:
            if not isinstance(item, dict):
                continue
            normalized_candidates.append(
                {
                    "provider": str(item.get("provider") or "").strip(),
                    "name": str(item.get("name") or item.get("title") or "").strip(),
                    "link": self.__manual_item_link(item),
                }
            )
        payload = {
            "job_id": job_id,
            "job_type": "manual_import",
            "status": "manual_required",
            "media_name": str(media_name or "").strip() or "未知媒体",
            "title": str(title or "").strip(),
            "media_type": str(media_type or "").strip(),
            "year": self.__to_int(year),
            "season": self.__to_int(season),
            "episode": self.__to_int(episode),
            "target_file": str(target_file or "").strip(),
            "subtitle_language": str(subtitle_language or "").strip() or "zh",
            "message": f"等待手动导入字幕: {str(failure_message or '自动下载失败').strip()}",
            "manual_candidates": normalized_candidates,
            "created_at": now_text,
            "updated_at": now_text,
        }
        self.__save_manual_job(job_id=job_id, payload=payload)
        return job_id

    # 筛选用于手动下载通知的字幕候选。
    def __pick_manual_notice_items(
        self,
        items: List[dict],
        *,
        preferred_languages: Optional[List[str]] = None,
    ) -> List[dict]:
        if not items:
            return []

        preferred = preferred_languages or self.__split_languages(self._languages)
        ordered: List[dict] = []
        try:
            ordered.append(self.__pick_item(items, preferred_languages=preferred))
        except Exception:
            pass
        ordered.extend(items)

        selected: List[dict] = []
        seen = set()
        for item in ordered:
            if not isinstance(item, dict):
                continue
            key = self.__manual_item_dedup_key(item)
            if key in seen:
                continue
            if not self.__manual_item_link(item):
                continue
            seen.add(key)
            selected.append(item)
            if len(selected) >= 2:
                break
        return selected

    # 归一化字幕提供方以便按来源分组。
    @staticmethod
    def __provider_family(provider: Any) -> str:
        text = str(provider or "").strip().lower()
        if text in {"subhd", "subhdtw"}:
            return "subhd-family"
        return text or "unknown"

    # 选取可供用户打开的下载链接。
    def __manual_item_link(self, item: dict) -> str:
        raw_link = str(item.get("page_link") or "").strip()
        if raw_link:
            return raw_link
        raw_download = str(item.get("download_url") or "").strip()
        if raw_download:
            return self.__compose_url(raw_download)
        return ""

    # 生成手动下载候选的去重标识。
    def __manual_item_dedup_key(self, item: dict) -> str:
        provider = self.__provider_family(item.get("provider"))
        subtitle_id = str(item.get("subtitle_id") or item.get("id") or "").strip()
        title = str(item.get("name") or item.get("title") or "").strip().lower()
        if subtitle_id:
            return f"{provider}|{subtitle_id}"
        return f"{provider}|{title}"

    # 整理代理错误信息供用户查看。
    @staticmethod
    def __normalize_failure_message(message: Any, default: str) -> str:
        text = str(message or "").strip()
        if not text or text.lower() in {"ok", "success", "none"}:
            return default
        lowered = text.lower()
        if "<svg" in lowered and "</svg>" in lowered:
            return default
        if "captcha challenge not found or expired" in lowered:
            return "验证码任务不存在或已过期，请重新触发下载任务"
        if (
            "subhd captcha validation failed" in lowered
            or "captcha validation failed" in lowered
            or "captcha code is required" in lowered
            or "验证码校验失败" in text
        ):
            return "验证码错误，请使用网页回填重试"
        if (
            "subhd captcha expired or invalid" in lowered
            or "temporary page expired" in lowered
            or "page expired" in lowered
            or "临时页面已经失效" in text
            or "页面已经失效" in text
            or "时间过长" in text
        ):
            return "验证码错误或已过期，请使用网页回填重试"
        return text

    # 识别同一上下文短时间内的重复验证码提交。
    def __is_duplicate_captcha_submit(
        self,
        *,
        task_id: str,
        code: str,
        message_context: Optional[Dict[str, Any]],
    ) -> bool:
        normalized_task_id = str(task_id or "").strip().lower()
        normalized_code = str(code or "").strip().lower()
        if not normalized_task_id or not normalized_code:
            return False

        channel = ""
        userid = ""
        if isinstance(message_context, dict):
            channel = str(message_context.get("channel") or "").strip().lower()
            userid = str(message_context.get("userid") or "").strip().lower()
        dedup_key = f"{channel}|{userid}|{normalized_task_id}|{normalized_code}"
        now = time.monotonic()

        with self._recent_captcha_submit_lock:
            stale = [key for key, ts in self._recent_captcha_submits.items() if (now - ts) > 30.0]
            for key in stale:
                self._recent_captcha_submits.pop(key, None)

            last = self._recent_captcha_submits.get(dedup_key)
            if last is not None and (now - last) <= self._captcha_submit_dedup_seconds:
                return True

            self._recent_captcha_submits[dedup_key] = now
        return False

    # 从代理错误响应中提取验证码信息。
    @staticmethod
    def __extract_captcha_payload(error_data: Any) -> Optional[dict]:
        if not isinstance(error_data, dict):
            return None
        captcha = error_data.get("captcha")
        return captcha if isinstance(captcha, dict) else None

    # 构造待验证任务的接口响应数据。
    def __captcha_task_response_data(
        self,
        *,
        error_data: Optional[dict],
        media_name: str,
        target_file: str,
        title: str = "",
        media_type: str = "",
        year: int = None,
        season: int = None,
        episode: int = None,
        subtitle_language: str = "zh",
    ) -> Optional[dict]:
        captcha_payload = self.__extract_captcha_payload(error_data)
        if not captcha_payload:
            return None
        task_data = self.__create_captcha_task(
            captcha_payload=captcha_payload,
            media_name=media_name,
            target_file=target_file,
            title=title,
            media_type=media_type,
            year=year,
            season=season,
            episode=episode,
            subtitle_language=subtitle_language,
        )
        if not task_data:
            return None
        return {
            "captcha_task_id": task_data.get("task_id"),
            "challenge_id": task_data.get("challenge_id"),
            "image_url": task_data.get("image_url"),
            "detail_url": task_data.get("detail_url"),
            "web_url": task_data.get("web_url"),
            "reply_format": f"/subcap {task_data.get('task_id')} 图中字母",
        }

    # 创建或复用验证任务并为网页访问分配随机令牌。
    def __create_captcha_task(
        self,
        *,
        captcha_payload: Optional[dict],
        media_name: str,
        target_file: str,
        title: str = "",
        media_type: str = "",
        year: int = None,
        season: int = None,
        episode: int = None,
        subtitle_language: str = "zh",
    ) -> Optional[dict]:
        if not isinstance(captcha_payload, dict):
            return None

        challenge_id = str(captcha_payload.get("challenge_id") or "").strip()
        if not challenge_id:
            return None

        with self._captcha_task_lock:
            tasks = self.__load_captcha_tasks()
            for task_id, task in tasks.items():
                if str(task.get("challenge_id") or "").strip() == challenge_id:
                    task["media_name"] = media_name
                    task["target_file"] = target_file
                    task["title"] = str(title or task.get("title") or "").strip()
                    task["media_type"] = self.__normalize_media_type(media_type) or str(task.get("media_type") or "").strip()
                    task["year"] = self.__to_int(year) or self.__to_int(task.get("year"))
                    task["season"] = self.__to_int(season) or self.__to_int(task.get("season"))
                    task["episode"] = self.__to_int(episode) or self.__to_int(task.get("episode"))
                    task["language"] = self.__normalize_subtitle_language_tag(
                        subtitle_language or task.get("language") or "zh",
                        fallback="zh",
                    )
                    detail_url = str(captcha_payload.get("detail_url") or "").strip()
                    if detail_url:
                        task["detail_url"] = detail_url
                    image_path = str(captcha_payload.get("image_path") or "").strip()
                    if image_path:
                        task["image_path"] = image_path
                    task["image_available"] = bool(captcha_payload.get("image_available"))
                    task["web_token"] = str(task.get("web_token") or "").strip() or secrets.token_hex(16)
                    task["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    self.__upsert_captcha_task(task_id=task_id, payload=task)
                    task["task_id"] = task_id
                    task["image_url"] = (
                        self.__compose_url(str(task.get("image_path") or ""))
                        if bool(task.get("image_available")) and str(task.get("image_path") or "").strip()
                        else ""
                    )
                    task["web_url"] = self.__compose_web_url(
                        self.__build_captcha_web_path(task["web_token"])
                    )
                    return task

            task_id = uuid4().hex[:8]
            image_path = str(captcha_payload.get("image_path") or "").strip()
            image_available = bool(captcha_payload.get("image_available"))
            web_token = secrets.token_hex(16)
            task = {
                "challenge_id": challenge_id,
                "media_name": media_name,
                "target_file": target_file,
                "title": str(title or "").strip(),
                "media_type": self.__normalize_media_type(media_type),
                "year": self.__to_int(year),
                "season": self.__to_int(season),
                "episode": self.__to_int(episode),
                "language": self.__normalize_subtitle_language_tag(subtitle_language, fallback="zh"),
                "provider": str(captcha_payload.get("provider") or "").strip(),
                "subtitle_id": str(captcha_payload.get("subtitle_id") or "").strip(),
                "image_path": image_path,
                "image_available": image_available,
                "web_token": web_token,
                "detail_url": str(captcha_payload.get("detail_url") or "").strip(),
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self.__upsert_captcha_task(task_id=task_id, payload=task)
        task["task_id"] = task_id
        task["image_url"] = self.__compose_url(image_path) if (image_path and image_available) else ""
        task["web_url"] = self.__compose_web_url(self.__build_captcha_web_path(web_token))
        return task

    # 在有效任务中查找网页令牌对应的编号。
    def __find_captcha_task_id_by_web_token(self, token: str) -> str:
        normalized = str(token or "").strip().lower()
        if not normalized:
            return ""
        tasks = self.__load_captcha_tasks()
        for task_id, payload in tasks.items():
            if not isinstance(payload, dict):
                continue
            candidate = str(payload.get("web_token") or "").strip().lower()
            if self.__safe_eq(candidate, normalized):
                return str(task_id or "").strip().lower()
        return ""

    # 准备网页显示数据并兼容未分配令牌的旧任务。
    def __captcha_task_view_data(self, *, task_id: str, task: Optional[dict]) -> Optional[dict]:
        if not isinstance(task, dict):
            return None
        normalized_task_id = str(task_id or "").strip().lower()
        web_token = str(task.get("web_token") or "").strip()
        if not web_token and normalized_task_id:
            with self._captcha_task_lock:
                web_token = secrets.token_hex(16)
                tasks = self.__load_captcha_tasks()
                existing = tasks.get(normalized_task_id)
                if isinstance(existing, dict):
                    existing["web_token"] = web_token
                    self.__upsert_captcha_task(task_id=normalized_task_id, payload=existing)
                    task = existing
        image_path = str(task.get("image_path") or "").strip()
        image_available = bool(task.get("image_available"))
        image_url = self.__compose_url(image_path) if (image_available and image_path) else ""
        web_url = self.__compose_web_url(self.__build_captcha_web_path(web_token)) if web_token else ""
        return {
            "captcha_task_id": normalized_task_id,
            "challenge_id": str(task.get("challenge_id") or "").strip(),
            "image_url": image_url,
            "detail_url": str(task.get("detail_url") or "").strip(),
            "web_url": web_url,
            "reply_format": f"/subcap {normalized_task_id} 图中字母",
            "token": web_token,
            "media_name": str(task.get("media_name") or "").strip(),
            "target_file": str(task.get("target_file") or "").strip(),
        }

    @staticmethod
    def __safe_eq(left: Any, right: Any) -> bool:
        """常量时间比较 UTF-8 字符串，避免非 ASCII 输入触发 TypeError。"""
        a = str(left or "")
        b = str(right or "")
        if not a or not b:
            return False
        return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))

    @staticmethod
    def __sanitize_http_url(url: Any) -> str:
        """仅允许不含控制字符或空白的 http/https 绝对 URL，防范 javascript:/data: XSS。"""
        text = str(url or "").strip()
        if not text:
            return ""
        if any(ch.isspace() or ord(ch) < 32 for ch in text):
            return ""
        try:
            parsed = urlsplit(text)
        except ValueError:
            return ""
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return ""
        return text

    # 生成验证码表单或任务状态提示页。
    def __render_captcha_web_html(
        self,
        *,
        task_data: Optional[dict],
        result_text: str = "",
        result_ok: bool = False,
    ) -> str:
        safe_result = escape(str(result_text or "").strip())
        result_block = ""
        if safe_result:
            color = "#16a34a" if result_ok else "#b91c1c"
            result_block = (
                f'<div style="margin:12px 0;padding:10px 12px;border-radius:8px;'
                f'background:#f8fafc;border:1px solid #e2e8f0;color:{color};font-size:14px;">{safe_result}</div>'
            )

        if not isinstance(task_data, dict):
            return (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width, initial-scale=1'>"
                "<meta name='referrer' content='no-referrer'><title>Subtitle Agent 验证码</title></head>"
                "<body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;padding:20px;max-width:720px;margin:0 auto;'>"
                "<h2 style='margin:0 0 12px;'>Subtitle Agent 验证码</h2>"
                f"{result_block or '<p>验证码任务不存在或已过期。</p>'}"
                "</body></html>"
            )

        token = escape(str(task_data.get("token") or ""))
        media_name = escape(str(task_data.get("media_name") or "未知媒体"))
        task_id = escape(str(task_data.get("captcha_task_id") or ""))
        image_url = self.__sanitize_http_url(task_data.get("image_url"))
        detail_url = self.__sanitize_http_url(task_data.get("detail_url"))
        target_file = escape(str(task_data.get("target_file") or ""))

        image_block = ""
        if image_url:
            parsed_img = urlsplit(image_url)
            query_items = [(k, v) for k, v in parse_qsl(parsed_img.query, keep_blank_values=True) if k != "_ts"]
            query_items.append(("_ts", str(int(time.time()))))
            busted_img = urlunsplit((
                parsed_img.scheme,
                parsed_img.netloc,
                parsed_img.path,
                urlencode(query_items),
                parsed_img.fragment,
            ))
            image_src = escape(busted_img)
            image_block = (
                f"<img src='{image_src}' alt='captcha' referrerpolicy='no-referrer' "
                "style='max-width:420px;width:100%;border:1px solid #e2e8f0;border-radius:8px;background:#fff;'/>"
            )
        else:
            image_block = "<div style='color:#475569;'>当前验证码图直链不可用，请打开详情页查看验证码。</div>"

        detail_block = ""
        if detail_url:
            detail_block = (
                f"<div style='margin-top:8px;'><a href='{escape(detail_url)}' target='_blank' "
                "rel='noopener noreferrer' referrerpolicy='no-referrer'>打开 SubHD 详情页查看验证码</a></div>"
            )

        return f"""<!doctype html>
<html>
<head>
  <meta charset='utf-8'>
  <meta name='viewport' content='width=device-width, initial-scale=1'>
  <meta name='referrer' content='no-referrer'>
  <title>Subtitle Agent 验证码回填</title>
</head>
<body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;padding:18px;max-width:720px;margin:0 auto;'>
  <h2 style='margin:0 0 10px;'>Subtitle Agent 验证码回填</h2>
  <div style='color:#334155;font-size:14px;line-height:1.6;'>
    <div>媒体: {media_name}</div>
    <div>任务ID: {task_id}</div>
    <div>目标文件: {target_file or '-'}</div>
  </div>
  {result_block}
  <div style='margin:14px 0;'>{image_block}{detail_block}</div>
  <form method='get' action='' style='display:flex;gap:8px;align-items:center;flex-wrap:wrap;'>
    <input type='hidden' name='token' value='{token}' />
    <input type='text' name='code' placeholder='输入验证码字母' autocomplete='off'
      style='flex:1;min-width:180px;padding:10px;border:1px solid #cbd5e1;border-radius:8px;' />
    <button type='submit' style='padding:10px 14px;border:0;border-radius:8px;background:#2563eb;color:#fff;'>提交验证码</button>
  </form>
  <form method='get' action='' style='margin-top:10px;'>
    <input type='hidden' name='token' value='{token}' />
    <input type='hidden' name='action' value='refresh' />
    <button type='submit' style='padding:9px 13px;border:1px solid #cbd5e1;border-radius:8px;background:#fff;'>刷新验证码</button>
  </form>
  <div style='margin-top:12px;color:#475569;font-size:13px;'>也可在 Telegram 回复: /subcap {task_id} 图中字母</div>
</body>
</html>"""

    def __get_db_handle(self) -> Optional[Any]:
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

    # 清理已完成迁移的旧版存储项。
    def __clear_legacy_data_key(self, key: str) -> None:
        deleter = getattr(self, "del_data", None)
        if callable(deleter):
            deleter(key)
        else:
            self.save_data(key, {})

    # 根据记录时间与保留期限判断是否过期。
    @staticmethod
    def __is_timestamp_expired(created_text: Any, *, ttl_hours: int, now: datetime) -> bool:
        text = str(created_text or "").strip()
        try:
            created_at = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except Exception:
            return True
        return (now - created_at) > timedelta(hours=ttl_hours)

    # 解析数据库中保存的任务详情。
    @staticmethod
    def __decode_payload_json(raw_json: Any, fallback: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if isinstance(raw_json, str) and raw_json:
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return dict(fallback or {})

    # 将手动任务转换为插件表记录。
    @classmethod
    def __manual_job_row(cls, job_id: str, payload: Dict[str, Any]) -> SubtitleManualJob:
        item = dict(payload or {})
        item["job_id"] = job_id
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return SubtitleManualJob(
            job_id=job_id,
            status=str(item.get("status") or "queued").strip()[:32] or "queued",
            media_name=str(item.get("media_name") or "").strip()[:512],
            title=str(item.get("title") or "").strip()[:512],
            job_type=str(item.get("job_type") or "").strip()[:64],
            message=str(item.get("message") or ""),
            payload_json=json.dumps(item, ensure_ascii=False, default=str),
            created_at=str(item.get("created_at") or now_text).strip()[:32],
            updated_at=str(item.get("updated_at") or item.get("created_at") or now_text).strip()[:32],
        )

    # 将验证码任务转换为带令牌索引的表记录。
    @classmethod
    def __captcha_task_row(cls, task_id: str, payload: Dict[str, Any]) -> SubtitleCaptchaTask:
        item = dict(payload or {})
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return SubtitleCaptchaTask(
            task_id=task_id,
            challenge_id=str(item.get("challenge_id") or "").strip()[:128],
            web_token=str(item.get("web_token") or "").strip()[:128],
            media_name=str(item.get("media_name") or "").strip()[:512],
            payload_json=json.dumps(item, ensure_ascii=False, default=str),
            created_at=str(item.get("created_at") or now_text).strip()[:32],
            updated_at=str(item.get("updated_at") or item.get("created_at") or now_text).strip()[:32],
        )

    def __migrate_legacy_plugin_data(self) -> None:
        """将旧版 save_data() 中的验证码与手动任务一次性迁移至插件自有数据库。"""
        if self._legacy_db_migrated:
            return
        handle = self.__get_db_handle()
        if handle is None:
            return
        now = datetime.now()
        with self._captcha_task_lock:
            raw_captchas = self.get_data("captcha_tasks")
            if isinstance(raw_captchas, dict) and raw_captchas:
                with handle.session() as session:
                    try:
                        existing_ids = set(session.execute(select(SubtitleCaptchaTask.task_id)).scalars().all())
                        for task_id, payload in raw_captchas.items():
                            if not isinstance(payload, dict):
                                continue
                            key = str(task_id or "").strip()
                            if not key or key in existing_ids:
                                continue
                            if len(key) > self._MAX_DB_PK_LEN:
                                logger.warning(
                                    f"[SubtitleAgentBridge] 跳过超长验证码任务 ID（长度 {len(key)} > {self._MAX_DB_PK_LEN}）"
                                )
                                continue
                            if self.__is_timestamp_expired(
                                payload.get("created_at"),
                                ttl_hours=self._captcha_task_ttl_hours,
                                now=now,
                            ):
                                continue
                            session.add(self.__captcha_task_row(key, payload))
                            existing_ids.add(key)
                        session.commit()
                    except Exception:
                        session.rollback()
                        raise
                self.__clear_legacy_data_key("captcha_tasks")

        with self._manual_job_lock:
            raw_jobs = self.get_data("manual_jobs")
            if isinstance(raw_jobs, dict) and raw_jobs:
                with handle.session() as session:
                    try:
                        existing_ids = set(session.execute(select(SubtitleManualJob.job_id)).scalars().all())
                        for job_id, payload in raw_jobs.items():
                            if not isinstance(payload, dict):
                                continue
                            key = str(job_id or "").strip()
                            if not key or key in existing_ids:
                                continue
                            if len(key) > self._MAX_DB_PK_LEN:
                                logger.warning(
                                    f"[SubtitleAgentBridge] 跳过超长手动任务 ID（长度 {len(key)} > {self._MAX_DB_PK_LEN}）"
                                )
                                continue
                            if self.__is_timestamp_expired(
                                payload.get("created_at"),
                                ttl_hours=self._manual_job_ttl_hours,
                                now=now,
                            ):
                                continue
                            session.add(self.__manual_job_row(key, payload))
                            existing_ids.add(key)
                        session.commit()
                    except Exception:
                        session.rollback()
                        raise
                self.__clear_legacy_data_key("manual_jobs")

        self._legacy_db_migrated = True

    # 从插件存储读取验证码任务集合。
    def __load_captcha_tasks(self) -> Dict[str, Dict[str, Any]]:
        with self._captcha_task_lock:
            self.__cleanup_captcha_tasks()
            handle = self.__get_db_handle()
            if handle is not None:
                with handle.session() as session:
                    rows = session.execute(select(SubtitleCaptchaTask)).scalars().all()
                    clean: Dict[str, Dict[str, Any]] = {}
                    for row in rows:
                        key = str(row.task_id or "").strip()
                        if not key:
                            continue
                        clean[key] = self.__decode_payload_json(row.payload_json)
                    return clean
            raw = self.get_data("captcha_tasks") or {}
            if not isinstance(raw, dict):
                return {}
            clean_legacy: Dict[str, Dict[str, Any]] = {}
            for task_id, payload in raw.items():
                if not isinstance(payload, dict):
                    continue
                key = str(task_id or "").strip()
                if key:
                    clean_legacy[key] = dict(payload)
            return clean_legacy

    # 将验证码任务集合的变更同步到存储。
    def __save_captcha_tasks(self, tasks: Dict[str, Dict[str, Any]]) -> None:
        with self._captcha_task_lock:
            handle = self.__get_db_handle()
            if handle is None:
                self.save_data("captcha_tasks", tasks)
                return
            normalized: Dict[str, Dict[str, Any]] = {}
            for task_id, payload in (tasks or {}).items():
                if not isinstance(payload, dict):
                    continue
                key = str(task_id or "").strip()
                if key and len(key) <= self._MAX_DB_PK_LEN:
                    normalized[key] = dict(payload)
            with handle.session() as session:
                try:
                    existing_rows = {
                        row.task_id: row
                        for row in session.execute(select(SubtitleCaptchaTask)).scalars().all()
                    }
                    for old_id in list(existing_rows.keys()):
                        if old_id not in normalized:
                            session.delete(existing_rows[old_id])
                    for key, payload in normalized.items():
                        new_row = self.__captcha_task_row(key, payload)
                        if key in existing_rows:
                            cur = existing_rows[key]
                            cur.challenge_id = new_row.challenge_id
                            cur.web_token = new_row.web_token
                            cur.media_name = new_row.media_name
                            cur.payload_json = new_row.payload_json
                            cur.created_at = new_row.created_at
                            cur.updated_at = new_row.updated_at
                        else:
                            session.add(new_row)
                    session.commit()
                except Exception:
                    session.rollback()
                    raise

    # 按任务编号插入或更新验证码记录。
    def __upsert_captcha_task(self, *, task_id: str, payload: Dict[str, Any]) -> None:
        key = str(task_id or "").strip()
        if not key or len(key) > self._MAX_DB_PK_LEN or not isinstance(payload, dict):
            return
        with self._captcha_task_lock:
            handle = self.__get_db_handle()
            if handle is None:
                tasks = self.__load_captcha_tasks()
                tasks[key] = dict(payload)
                self.save_data("captcha_tasks", tasks)
                return
            with handle.session() as session:
                try:
                    new_row = self.__captcha_task_row(key, payload)
                    existing = session.get(SubtitleCaptchaTask, key)
                    if existing is not None:
                        existing.challenge_id = new_row.challenge_id
                        existing.web_token = new_row.web_token
                        existing.media_name = new_row.media_name
                        existing.payload_json = new_row.payload_json
                        existing.created_at = new_row.created_at
                        existing.updated_at = new_row.updated_at
                    else:
                        session.add(new_row)
                    session.commit()
                except Exception:
                    session.rollback()
                    raise

    # 移除指定编号的验证码任务。
    def __delete_captcha_task(self, *, task_id: str) -> None:
        key = str(task_id or "").strip()
        if not key or len(key) > self._MAX_DB_PK_LEN:
            return
        with self._captcha_task_lock:
            handle = self.__get_db_handle()
            if handle is None:
                tasks = self.__load_captcha_tasks()
                if key in tasks:
                    tasks.pop(key, None)
                    self.save_data("captcha_tasks", tasks)
                return
            with handle.session() as session:
                try:
                    session.execute(delete(SubtitleCaptchaTask).where(SubtitleCaptchaTask.task_id == key))
                    session.commit()
                except Exception:
                    session.rollback()
                    raise

    # 清理过期的验证码记录。
    def __cleanup_captcha_tasks(self) -> None:
        with self._captcha_task_lock:
            handle = self.__get_db_handle()
            now = datetime.now()
            if handle is not None:
                with handle.session() as session:
                    try:
                        rows = session.execute(select(SubtitleCaptchaTask)).scalars().all()
                        expired_ids = [
                            row.task_id
                            for row in rows
                            if self.__is_timestamp_expired(
                                row.created_at,
                                ttl_hours=self._captcha_task_ttl_hours,
                                now=now,
                            )
                        ]
                        if expired_ids:
                            session.execute(
                                delete(SubtitleCaptchaTask).where(
                                    SubtitleCaptchaTask.task_id.in_(expired_ids)
                                )
                            )
                            session.commit()
                    except Exception:
                        session.rollback()
                        raise
                return

            raw = self.get_data("captcha_tasks") or {}
            if not isinstance(raw, dict):
                return
            valid: Dict[str, Dict[str, Any]] = {}
            changed = False
            for task_id, payload in raw.items():
                if not isinstance(payload, dict):
                    changed = True
                    continue
                if self.__is_timestamp_expired(
                    payload.get("created_at"),
                    ttl_hours=self._captcha_task_ttl_hours,
                    now=now,
                ):
                    changed = True
                    continue
                valid[str(task_id)] = dict(payload)
            if changed:
                self.save_data("captcha_tasks", valid)

    # 从插件存储读取手动任务集合。
    def __load_manual_jobs(self) -> Dict[str, Dict[str, Any]]:
        with self._manual_job_lock:
            handle = self.__get_db_handle()
            if handle is not None:
                with handle.session() as session:
                    rows = session.execute(select(SubtitleManualJob)).scalars().all()
                    clean: Dict[str, Dict[str, Any]] = {}
                    for row in rows:
                        key = str(row.job_id or "").strip()
                        if not key:
                            continue
                        item = self.__decode_payload_json(row.payload_json)
                        item["job_id"] = key
                        clean[key] = item
                    return clean
            raw = self.get_data("manual_jobs") or {}
            if not isinstance(raw, dict):
                return {}
            clean_legacy: Dict[str, Dict[str, Any]] = {}
            for job_id, payload in raw.items():
                if not isinstance(payload, dict):
                    continue
                key = str(job_id or "").strip()
                if not key:
                    continue
                item = dict(payload)
                item["job_id"] = key
                clean_legacy[key] = item
            return clean_legacy

    # 持久化手动任务集合的变更。
    def __save_manual_jobs(self, jobs: Dict[str, Dict[str, Any]]) -> None:
        with self._manual_job_lock:
            handle = self.__get_db_handle()
            if handle is None:
                self.save_data("manual_jobs", jobs)
                return
            normalized: Dict[str, Dict[str, Any]] = {}
            for job_id, payload in (jobs or {}).items():
                if not isinstance(payload, dict):
                    continue
                key = str(job_id or "").strip()
                if key and len(key) <= self._MAX_DB_PK_LEN:
                    item = dict(payload)
                    item["job_id"] = key
                    normalized[key] = item
            with handle.session() as session:
                try:
                    existing_rows = {
                        row.job_id: row
                        for row in session.execute(select(SubtitleManualJob)).scalars().all()
                    }
                    for old_id in list(existing_rows.keys()):
                        if old_id not in normalized:
                            session.delete(existing_rows[old_id])
                    for key, payload in normalized.items():
                        new_row = self.__manual_job_row(key, payload)
                        if key in existing_rows:
                            cur = existing_rows[key]
                            cur.status = new_row.status
                            cur.media_name = new_row.media_name
                            cur.title = new_row.title
                            cur.job_type = new_row.job_type
                            cur.message = new_row.message
                            cur.payload_json = new_row.payload_json
                            cur.created_at = new_row.created_at
                            cur.updated_at = new_row.updated_at
                        else:
                            session.add(new_row)
                    session.commit()
                except Exception:
                    session.rollback()
                    raise

    # 按保留规则清理手动任务。
    def __cleanup_manual_jobs(self) -> None:
        with self._manual_job_lock:
            handle = self.__get_db_handle()
            now = datetime.now()
            if handle is not None:
                with handle.session() as session:
                    try:
                        rows = session.execute(select(SubtitleManualJob)).scalars().all()
                        expired_ids = [
                            row.job_id
                            for row in rows
                            if self.__is_timestamp_expired(
                                row.created_at,
                                ttl_hours=self._manual_job_ttl_hours,
                                now=now,
                            )
                        ]
                        if expired_ids:
                            session.execute(
                                delete(SubtitleManualJob).where(
                                    SubtitleManualJob.job_id.in_(expired_ids)
                                )
                            )
                            session.commit()
                    except Exception:
                        session.rollback()
                        raise
                return

            raw = self.get_data("manual_jobs") or {}
            if not isinstance(raw, dict):
                return
            valid: Dict[str, Dict[str, Any]] = {}
            changed = False
            for job_id, payload in raw.items():
                if not isinstance(payload, dict):
                    changed = True
                    continue
                if self.__is_timestamp_expired(
                    payload.get("created_at"),
                    ttl_hours=self._manual_job_ttl_hours,
                    now=now,
                ):
                    changed = True
                    continue
                valid[str(job_id)] = dict(payload)
            if changed:
                self.save_data("manual_jobs", valid)

    # 保存单条手动任务记录。
    def __save_manual_job(self, *, job_id: str, payload: Dict[str, Any]) -> None:
        normalized = str(job_id or "").strip()
        if not normalized or len(normalized) > self._MAX_DB_PK_LEN:
            return
        with self._manual_job_lock:
            self.__cleanup_manual_jobs()
            handle = self.__get_db_handle()
            if handle is None:
                jobs = self.__load_manual_jobs()
                item = dict(payload or {})
                item["job_id"] = normalized
                jobs[normalized] = item
                self.save_data("manual_jobs", jobs)
                return
            with handle.session() as session:
                try:
                    new_row = self.__manual_job_row(normalized, payload)
                    existing = session.get(SubtitleManualJob, normalized)
                    if existing is not None:
                        existing.status = new_row.status
                        existing.media_name = new_row.media_name
                        existing.title = new_row.title
                        existing.job_type = new_row.job_type
                        existing.message = new_row.message
                        existing.payload_json = new_row.payload_json
                        existing.created_at = new_row.created_at
                        existing.updated_at = new_row.updated_at
                    else:
                        session.add(new_row)
                    session.commit()
                except Exception:
                    session.rollback()
                    raise

    # 在现有手动任务上更新进度或结果。
    def __update_manual_job(self, *, job_id: str, status: str, message: str, result_data: Optional[dict] = None) -> None:
        normalized = str(job_id or "").strip()
        if not normalized or len(normalized) > self._MAX_DB_PK_LEN:
            return
        with self._manual_job_lock:
            self.__cleanup_manual_jobs()
            handle = self.__get_db_handle()
            if handle is None:
                jobs = self.__load_manual_jobs()
                payload = jobs.get(normalized)
                if not isinstance(payload, dict):
                    return
                payload["status"] = str(status or "").strip() or "running"
                payload["message"] = str(message or "").strip()
                payload["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if isinstance(result_data, dict):
                    payload["result_data"] = dict(result_data)
                jobs[normalized] = payload
                self.save_data("manual_jobs", jobs)
                return
            with handle.session() as session:
                try:
                    existing = session.get(SubtitleManualJob, normalized)
                    if existing is None:
                        return
                    payload = self.__decode_payload_json(existing.payload_json)
                    payload["job_id"] = normalized
                    payload["status"] = str(status or "").strip() or "running"
                    payload["message"] = str(message or "").strip()
                    payload["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    if isinstance(result_data, dict):
                        payload["result_data"] = dict(result_data)
                    updated_row = self.__manual_job_row(normalized, payload)
                    existing.status = updated_row.status
                    existing.media_name = updated_row.media_name
                    existing.title = updated_row.title
                    existing.job_type = updated_row.job_type
                    existing.message = updated_row.message
                    existing.payload_json = updated_row.payload_json
                    existing.created_at = updated_row.created_at
                    existing.updated_at = updated_row.updated_at
                    session.commit()
                except Exception:
                    session.rollback()
                    raise

    # 向代理提交验证码并根据最新任务状态处理下载结果。
    def __submit_captcha_task(
        self,
        *,
        task_id: str,
        code: str,
        message_context: Optional[Dict[str, Any]] = None,
    ) -> Response:
        normalized_task_id = str(task_id or "").strip().lower()
        normalized_code = str(code or "").strip()
        if not normalized_task_id or not normalized_code:
            response = Response(success=False, message="缺少 task_id 或 code")
            if message_context:
                self.__post_message_to_context(
                    title="Subtitle Agent 验证码失败",
                    text=response.message,
                    message_context=message_context,
                )
            return response

        with self._captcha_task_lock:
            tasks = self.__load_captcha_tasks()
            task = tasks.get(normalized_task_id)
        if not isinstance(task, dict):
            response = Response(success=False, message="验证码任务不存在或已过期")
            if message_context:
                self.__post_message_to_context(
                    title="Subtitle Agent 验证码失败",
                    text=response.message,
                    message_context=message_context,
                )
            return response

        if normalized_code.lower() in self._refresh_code_keywords:
            response = self.__refresh_captcha_task(task_id=normalized_task_id)
            if message_context:
                lines = [str(response.message or "验证码已刷新，请填写新验证码")]
                if isinstance(response.data, dict):
                    web_url = str(response.data.get("web_url") or "").strip()
                    if web_url:
                        lines.append(f"网页回填：{web_url}")
                self.__post_message_to_context(
                    title="Subtitle Agent 验证码已更新",
                    text="\n".join(lines),
                    message_context=message_context,
                )
            return response

        content, subtitle_format, message, error_data = self.__solve_captcha_download(
            challenge_id=str(task.get("challenge_id") or ""),
            code=normalized_code,
        )
        if not content:
            refreshed = self.__extract_captcha_payload(error_data)
            if refreshed:
                with self._captcha_task_lock:
                    latest = self.__load_captcha_tasks().get(normalized_task_id)
                    if isinstance(latest, dict):
                        latest["challenge_id"] = str(refreshed.get("challenge_id") or latest.get("challenge_id") or "").strip()
                        latest["image_path"] = str(refreshed.get("image_path") or latest.get("image_path") or "").strip()
                        latest["image_available"] = bool(refreshed.get("image_available"))
                        latest["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        self.__upsert_captcha_task(task_id=normalized_task_id, payload=latest)
                        task = latest

            failure_message = self.__normalize_failure_message(message, "验证码提交失败")
            response = Response(
                success=False,
                message=failure_message,
                data=self.__captcha_task_response_data(
                    error_data=error_data,
                    media_name=str(task.get("media_name") or "未知媒体"),
                    target_file=str(task.get("target_file") or ""),
                    title=str(task.get("title") or ""),
                    media_type=str(task.get("media_type") or ""),
                    year=self.__to_int(task.get("year")),
                    season=self.__to_int(task.get("season")),
                    episode=self.__to_int(task.get("episode")),
                    subtitle_language=str(task.get("language") or "zh"),
                ),
            )
            if message_context:
                web_url = ""
                if isinstance(response.data, dict):
                    web_url = str(response.data.get("web_url") or "").strip()
                retry_lines = [
                    failure_message,
                ]
                if web_url:
                    retry_lines.append(f"网页回填：{web_url}")
                else:
                    retry_lines.append("请在插件内重新触发验证码任务。")
                self.__post_message_to_context(
                    title="Subtitle Agent 验证码失败",
                    text="\n".join(retry_lines),
                    message_context=message_context,
                )
            return response

        target_file = self.__resolve_target_file_for_write(
            target_file=str(task.get("target_file") or "").strip(),
            title=str(task.get("title") or ""),
            media_type=str(task.get("media_type") or ""),
            year=self.__to_int(task.get("year")),
            season=self.__to_int(task.get("season")),
            episode=self.__to_int(task.get("episode")),
        )
        if target_file:
            with self._captcha_task_lock:
                latest = self.__load_captcha_tasks().get(normalized_task_id)
                if isinstance(latest, dict):
                    latest["target_file"] = target_file
                    latest["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    self.__upsert_captcha_task(task_id=normalized_task_id, payload=latest)
                    task = latest
        if not target_file:
            self.__delete_captcha_task(task_id=normalized_task_id)
            response = Response(
                success=True,
                message="验证码通过，字幕已下载（未写入文件，因 target_file 为空）",
                data={"size": len(content)},
            )
            if message_context:
                self.__post_message_to_context(
                    title="Subtitle Agent 验证码通过",
                    text=response.message,
                    message_context=message_context,
                )
            return response

        subtitle_path = self.__build_subtitle_path(
            target_file,
            subtitle_format,
            language=str(task.get("language") or "zh"),
        )
        subtitle_file = Path(subtitle_path)
        sync_note = ""
        try:
            subtitle_file.parent.mkdir(parents=True, exist_ok=True)
            content, sync_note = self.__maybe_auto_sync_timing(
                content=content,
                subtitle_format=subtitle_format,
                media_file=Path(target_file),
                subtitle_file=subtitle_file,
            )
            subtitle_file.write_bytes(content)
        except Exception as err:
            response = Response(success=False, message=f"写入字幕失败: {str(err)}")
            if message_context:
                self.__post_message_to_context(
                    title="Subtitle Agent 验证码失败",
                    text=response.message,
                    message_context=message_context,
                )
            return response

        self.__delete_captcha_task(task_id=normalized_task_id)
        response_message = f"字幕下载完成: {subtitle_path}"
        if sync_note:
            response_message = f"{response_message}（{sync_note}）"
        response = Response(
            success=True,
            message=response_message,
            data={"path": subtitle_path, "size": len(content), "sync": sync_note},
        )
        if message_context:
            self.__post_message_to_context(
                title="Subtitle Agent 验证码通过",
                text=f"媒体: {task.get('media_name')}\n{response_message}",
                message_context=message_context,
            )
        return response

    # 请求更新指定任务的验证码。
    def __refresh_captcha_task(self, *, task_id: str) -> Response:
        normalized_task_id = str(task_id or "").strip().lower()
        with self._captcha_task_lock:
            tasks = self.__load_captcha_tasks()
            task = tasks.get(normalized_task_id)
        if not isinstance(task, dict):
            return Response(success=False, message="验证码任务不存在或已过期")

        _, _, message, error_data = self.__solve_captcha_download(
            challenge_id=str(task.get("challenge_id") or ""),
            code="zzzz",
        )
        refreshed = self.__extract_captcha_payload(error_data)
        if refreshed:
            with self._captcha_task_lock:
                latest = self.__load_captcha_tasks().get(normalized_task_id)
                if isinstance(latest, dict):
                    latest["challenge_id"] = str(refreshed.get("challenge_id") or latest.get("challenge_id") or "").strip()
                    latest["image_path"] = str(refreshed.get("image_path") or latest.get("image_path") or "").strip()
                    latest["image_available"] = bool(refreshed.get("image_available"))
                    latest["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    self.__upsert_captcha_task(task_id=normalized_task_id, payload=latest)
                    task = latest

            data = self.__captcha_task_response_data(
                error_data=error_data,
                media_name=str(task.get("media_name") or "未知媒体"),
                target_file=str(task.get("target_file") or ""),
                title=str(task.get("title") or ""),
                media_type=str(task.get("media_type") or ""),
                year=self.__to_int(task.get("year")),
                season=self.__to_int(task.get("season")),
                episode=self.__to_int(task.get("episode")),
                subtitle_language=str(task.get("language") or "zh"),
            )
            if not isinstance(data, dict):
                data = self.__captcha_task_view_data(
                    task_id=normalized_task_id,
                    task=task,
                )
            return Response(success=False, message="验证码已刷新，请填写最新验证码", data=data)

        fallback_data = self.__captcha_task_view_data(task_id=normalized_task_id, task=task)
        fallback_message = self.__normalize_failure_message(message, "验证码刷新失败，请稍后重试")
        return Response(success=False, message=fallback_message, data=fallback_data)

    # 获取验证码验证后的下载响应。
    def __solve_captcha_download(
        self,
        *,
        challenge_id: str,
        code: str,
    ) -> Tuple[Optional[bytes], str, Optional[str], Optional[dict]]:
        solve_url = self.__compose_url("/api/v1/subtitles/captcha/solve")
        body_bytes = json.dumps(
            {
                "challenge_id": challenge_id,
                "code": code,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            request = Request(
                url=solve_url,
                data=body_bytes,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "*/*",
                },
                method="POST",
            )
            with urlopen(request, timeout=self._timeout) as res:
                status_code = int(getattr(res, "status", 200))
                content_type = str(res.headers.get("Content-Type") or "").lower()
                content_disposition = str(res.headers.get("Content-Disposition") or "")
                content = res.read()
        except Exception as err:
            return None, "srt", f"请求验证码接口失败: {str(err)}", None

        if status_code != 200:
            return None, "srt", f"验证码接口返回错误: {status_code}", None

        if "application/json" in content_type:
            try:
                body = json.loads(content.decode("utf-8", errors="ignore"))
            except Exception:
                body = None
            if isinstance(body, dict) and body.get("success") is not True:
                error_data = body.get("data") if isinstance(body.get("data"), dict) else None
                return None, "srt", str(body.get("message") or "验证码处理失败"), error_data

        if not content:
            return None, "srt", "验证码接口返回空内容", None

        subtitle_format = self.__subtitle_format_from_response(
            content_disposition=content_disposition,
            content_type=content_type,
            fallback="srt",
        )
        return content, subtitle_format, None, None

    # 优先从响应文件名推断格式，缺失时再检查内容类型。
    @staticmethod
    def __subtitle_format_from_response(
        *,
        content_disposition: str,
        content_type: str,
        fallback: str = "srt",
    ) -> str:
        filename_match = re.search(r"filename\\*?=(?:UTF-8''|\"?)([^\";]+)", content_disposition, re.IGNORECASE)
        if filename_match:
            suffix = Path(filename_match.group(1)).suffix.lower().lstrip(".")
            if suffix:
                return suffix
        if "subrip" in content_type:
            return "srt"
        if "ass" in content_type:
            return "ass"
        return fallback

    # 保留回复消息需要的渠道与用户信息。
    @staticmethod
    def __extract_message_context(event_data: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "channel": event_data.get("channel"),
            "source": event_data.get("source"),
            "userid": event_data.get("userid") or event_data.get("user") or event_data.get("user_id"),
        }

    # 从不同消息载荷中取得用户输入。
    @staticmethod
    def __extract_user_message_text(event_data: Dict[str, Any]) -> str:
        for key in ("text", "content", "message"):
            value = event_data.get(key)
            if value:
                return str(value).strip()
        return ""

    # 识别中文字幕指令。
    @staticmethod
    def __is_subtitle_zh_command(text: str) -> bool:
        return bool(re.match(r"^\s*/?字幕(?:\s+.*)?$", str(text or "").strip()))

    # 识别英文字幕指令。
    @staticmethod
    def __is_sub_ascii_command(text: str) -> bool:
        return bool(re.match(r"^\s*/?sub(?:\s+.*)?$", str(text or "").strip(), re.IGNORECASE))

    # 生成聊天端可用的字幕指令说明。
    @staticmethod
    def __subtitle_command_help_text(error_only: bool = False) -> str:
        if error_only:
            return "请发送: /sub cap 任务ID 图中字母\n示例: /sub cap 91e65710 AbCd"
        return (
            "可用命令：\n"
            "1) /sub help\n"
            "2) /sub status [任务ID]\n"
            "3) /sub cap 任务ID 图中字母\n"
            "4) /sub scan [最大扫描数] [关键词]\n"
            "5) /sub import [任务ID] [文件关键词]\n"
            "兼容旧命令：/subcap /substatus /subscan /字幕"
        )

    # 分发英文字幕指令的各个子命令。
    def __handle_sub_ascii_command(
        self,
        *,
        text: str,
        message_context: Optional[Dict[str, Any]],
    ) -> None:
        matched = re.match(r"^\s*/?sub(?:\s+(.*))?\s*$", str(text or "").strip(), re.IGNORECASE)
        if not matched:
            return

        args = str(matched.group(1) or "").strip()
        if not args or re.match(r"^(?:help|h|帮助)$", args, re.IGNORECASE):
            self.__post_message_to_context(
                title="Subtitle Agent 字幕命令帮助",
                text=self.__subtitle_command_help_text(),
                message_context=message_context,
            )
            return

        if re.match(r"^(?:status|状态)(?:\s+.*)?$", args, re.IGNORECASE):
            payload = re.sub(r"^(?:status|状态)\b", "", args, flags=re.IGNORECASE).strip()
            if re.match(r"^(?:scan|subscan|查漏|补字幕|补全)(?:\s+.*)?$", payload, re.IGNORECASE):
                scan_payload = re.sub(
                    r"^(?:scan|subscan|查漏|补字幕|补全)\b",
                    "",
                    payload,
                    flags=re.IGNORECASE,
                ).strip()
                self.__handle_subtitle_zh_command(
                    text=f"/字幕 查漏 {scan_payload}".strip(),
                    message_context=message_context,
                )
                return
            if payload:
                self.__post_message_to_context(
                    title="Subtitle Agent 任务状态",
                    text=self.__render_manual_job_status(job_id=payload.split()[0]),
                    message_context=message_context,
                )
                return
            self.__post_message_to_context(
                title="Subtitle Agent 任务状态",
                text=self.__render_manual_job_status(job_id=""),
                message_context=message_context,
            )
            return

        if re.match(r"^(?:scan|subscan|查漏|补字幕|补全)(?:\s+.*)?$", args, re.IGNORECASE):
            payload = re.sub(r"^(?:scan|subscan|查漏|补字幕|补全)\b", "", args, flags=re.IGNORECASE).strip()
            self.__handle_subtitle_zh_command(
                text=f"/字幕 查漏 {payload}".strip(),
                message_context=message_context,
            )
            return

        import_match = re.match(r"^(?:import|导入|mp)(?:\s+(.*))?$", args, re.IGNORECASE)
        if import_match:
            extra = str(import_match.group(1) or "").strip()
            import_job_id = ""
            file_hint = ""
            if extra:
                parts = extra.split(maxsplit=1)
                first = str(parts[0] or "").strip()
                if re.fullmatch(r"[A-Za-z0-9]{4,32}", first):
                    import_job_id = first.lower()
                    file_hint = str(parts[1] if len(parts) > 1 else "").strip()
                else:
                    file_hint = extra
            self.__handle_manual_subtitle_import_command(
                job_id=import_job_id,
                file_hint=file_hint,
                message_context=message_context,
            )
            return

        cap_match = re.match(r"^(?:cap|captcha|验证码|subcap)\s+([A-Za-z0-9]{4,32})\s+([A-Za-z0-9]{3,16})\s*$", args, re.IGNORECASE)
        if cap_match:
            task_id = cap_match.group(1).lower()
            code = cap_match.group(2)
            if self.__is_duplicate_captcha_submit(
                task_id=task_id,
                code=code,
                message_context=message_context,
            ):
                return
            self.__submit_captcha_task(
                task_id=task_id,
                code=code,
                message_context=message_context,
            )
            return

        self.__post_message_to_context(
            title="Subtitle Agent 字幕命令帮助",
            text=self.__subtitle_command_help_text(),
            message_context=message_context,
        )

    # 解析中文指令并调用对应的字幕操作。
    def __handle_subtitle_zh_command(
        self,
        *,
        text: str,
        message_context: Optional[Dict[str, Any]],
    ) -> None:
        matched = re.match(r"^\s*/?字幕(?:\s+(.*))?\s*$", str(text or "").strip(), re.IGNORECASE)
        if not matched:
            return

        args = str(matched.group(1) or "").strip()
        if not args or re.match(r"^(?:帮助|help|h)$", args, re.IGNORECASE):
            self.__post_message_to_context(
                title="Subtitle Agent 字幕命令帮助",
                text=self.__subtitle_command_help_text(),
                message_context=message_context,
            )
            return

        status_match = re.match(r"^(?:状态|status)(?:\s+([A-Za-z0-9]{4,32}))?\s*$", args, re.IGNORECASE)
        if status_match:
            job_id = status_match.group(1) or ""
            self.__post_message_to_context(
                title="Subtitle Agent 任务状态",
                text=self.__render_manual_job_status(job_id=job_id),
                message_context=message_context,
            )
            return

        cap_match = re.match(
            r"^(?:验证码|captcha|cap|subcap)\s+([A-Za-z0-9]{4,32})\s+([A-Za-z0-9]{3,16})\s*$",
            args,
            re.IGNORECASE,
        )
        if cap_match:
            task_id = cap_match.group(1).lower()
            code = cap_match.group(2)
            if self.__is_duplicate_captcha_submit(
                task_id=task_id,
                code=code,
                message_context=message_context,
            ):
                return
            self.__submit_captcha_task(
                task_id=task_id,
                code=code,
                message_context=message_context,
            )
            return

        backfill_match = re.match(r"^(?:查漏|补字幕|补全|backfill)(?:\s+(.*))?\s*$", args, re.IGNORECASE)
        if backfill_match:
            extra = str(backfill_match.group(1) or "").strip()
            max_files = self._periodic_max_files
            name_contains = ""
            if extra:
                max_match = re.match(r"^([0-9]{1,4})(?:\s+(.+))?$", extra)
                if max_match:
                    max_files = max(1, min(int(max_match.group(1)), 2000))
                    name_contains = str(max_match.group(2) or "").strip()
                else:
                    name_contains = extra
            self.__start_chat_backfill_job(
                message_context=message_context,
                max_files=max_files,
                name_contains=name_contains,
            )
            return

        import_match = re.match(r"^(?:导入|import|mp)(?:\s+(.*))?\s*$", args, re.IGNORECASE)
        if import_match:
            extra = str(import_match.group(1) or "").strip()
            import_job_id = ""
            file_hint = ""
            if extra:
                parts = extra.split(maxsplit=1)
                first = str(parts[0] or "").strip()
                if re.fullmatch(r"[A-Za-z0-9]{4,32}", first):
                    import_job_id = first.lower()
                    file_hint = str(parts[1] if len(parts) > 1 else "").strip()
                else:
                    file_hint = extra
            self.__handle_manual_subtitle_import_command(
                job_id=import_job_id,
                file_hint=file_hint,
                message_context=message_context,
            )
            return

        self.__post_message_to_context(
            title="Subtitle Agent 字幕命令帮助",
            text=self.__subtitle_command_help_text(),
            message_context=message_context,
        )

    # 处理手动导入请求并汇报匹配结果。
    def __handle_manual_subtitle_import_command(
        self,
        *,
        job_id: str,
        file_hint: str,
        message_context: Optional[Dict[str, Any]],
    ) -> None:
        response = self.__import_manual_subtitle_from_inbox(job_id=job_id, file_hint=file_hint)
        title = "Subtitle Agent 手动导入完成" if response.success else "Subtitle Agent 手动导入失败"
        body_lines = [str(response.message or "").strip()]
        if isinstance(response.data, dict):
            source_file = str(response.data.get("source_file") or "").strip()
            if source_file:
                body_lines.append(f"来源: {source_file}")
            imported = response.data.get("imported") if isinstance(response.data.get("imported"), list) else []
            if imported:
                body_lines.append("写入字幕:")
                for item in imported[:8]:
                    if not isinstance(item, dict):
                        continue
                    media_file = Path(str(item.get("video") or "")).name or "-"
                    subtitle_file = Path(str(item.get("subtitle") or "")).name or "-"
                    body_lines.append(f"- {media_file} -> {subtitle_file}")
            unmatched = response.data.get("unmatched") if isinstance(response.data.get("unmatched"), list) else []
            if unmatched:
                body_lines.append(f"未匹配条目: {len(unmatched)}")
            skipped = response.data.get("skipped") if isinstance(response.data.get("skipped"), list) else []
            if skipped:
                body_lines.append(f"跳过写入: {len(skipped)}")
        self.__post_message_to_context(
            title=title,
            text="\n".join([line for line in body_lines if line]),
            message_context=message_context,
        )

    # 从收件目录选择字幕源并关联导入任务。
    def __import_manual_subtitle_from_inbox(self, *, job_id: str = "", file_hint: str = "") -> Response:
        inbox_dir_text = str(self._manual_subtitle_inbox_dir or "").strip()
        if not inbox_dir_text:
            return Response(success=False, message="未配置手动字幕收件箱目录")

        inbox_dir = Path(inbox_dir_text).expanduser()
        if not inbox_dir.exists() or not inbox_dir.is_dir():
            return Response(success=False, message=f"手动字幕收件箱目录不存在: {inbox_dir}")

        job = self.__pick_manual_import_job(job_id=job_id)
        if not isinstance(job, dict):
            if job_id:
                return Response(success=False, message=f"任务不存在或不支持导入: {job_id}")
            return Response(success=False, message="没有可导入的手动任务，请先触发一次手动处理通知")

        target_file = self.__resolve_target_file_for_write(
            target_file=str(job.get("target_file") or ""),
            title=str(job.get("title") or ""),
            media_type=str(job.get("media_type") or ""),
            year=self.__to_int(job.get("year")),
            season=self.__to_int(job.get("season")),
            episode=self.__to_int(job.get("episode")),
        )
        if not target_file:
            return Response(success=False, message="任务缺少 target_file，无法导入")

        target_path = Path(target_file)
        if not target_path.exists() or not target_path.is_file() or not self.__is_video_file(str(target_path)):
            return Response(success=False, message=f"目标视频文件不存在: {target_file}")

        source_file, stale = self.__pick_inbox_subtitle_source(inbox_dir=inbox_dir, file_hint=file_hint)
        if source_file is None:
            return Response(success=False, message="收件箱未找到可导入的字幕文件（支持 srt/ass/ssa/sub/vtt/zip/rar/7z）")

        subtitle_language = str(job.get("subtitle_language") or "").strip()
        if not subtitle_language:
            subtitle_language = (self.__split_languages(self._languages)[:1] or ["zh"])[0]
        season_hint = self.__to_int(job.get("season"))
        target_videos = self.__collect_manual_target_videos(target_path=target_path, season_hint=season_hint)
        imported, skipped, unmatched, error_message = self.__import_subtitles_for_job(
            source_file=source_file,
            target_videos=target_videos,
            target_fallback=target_path,
            season_hint=season_hint,
            subtitle_language=subtitle_language,
        )
        if error_message:
            self.__update_manual_job(job_id=str(job.get("job_id") or ""), status="import_failed", message=error_message)
            return Response(
                success=False,
                message=error_message,
                data={
                    "job_id": str(job.get("job_id") or ""),
                    "source_file": str(source_file),
                    "imported": imported,
                    "skipped": skipped,
                    "unmatched": unmatched,
                },
            )

        success_count = len(imported)
        skipped_count = len(skipped)
        unmatched_count = len(unmatched)
        summary = f"导入完成: 成功 {success_count}，跳过 {skipped_count}，未匹配 {unmatched_count}"
        if stale:
            summary = f"{summary}（提示: 使用了较早文件，建议检查收件箱时间窗口配置）"
        if success_count <= 0:
            self.__update_manual_job(
                job_id=str(job.get("job_id") or ""),
                status="import_failed",
                message=summary,
                result_data={
                    "source_file": str(source_file),
                    "imported": imported,
                    "skipped": skipped,
                    "unmatched": unmatched,
                },
            )
            return Response(
                success=False,
                message=summary,
                data={
                    "job_id": str(job.get("job_id") or ""),
                    "source_file": str(source_file),
                    "imported": imported,
                    "skipped": skipped,
                    "unmatched": unmatched,
                },
            )

        final_status = "success" if (unmatched_count == 0 and skipped_count == 0) else "import_partial"
        self.__update_manual_job(
            job_id=str(job.get("job_id") or ""),
            status=final_status,
            message=summary,
            result_data={
                "source_file": str(source_file),
                "imported": imported,
                "skipped": skipped,
                "unmatched": unmatched,
            },
        )
        return Response(
            success=True,
            message=summary,
            data={
                "job_id": str(job.get("job_id") or ""),
                "source_file": str(source_file),
                "imported": imported,
                "skipped": skipped,
                "unmatched": unmatched,
            },
        )

    # 按用户指定条件选择待导入的任务。
    def __pick_manual_import_job(self, *, job_id: str = "") -> Optional[Dict[str, Any]]:
        with self._manual_job_lock:
            self.__cleanup_manual_jobs()
            jobs = self.__load_manual_jobs()
        normalized = str(job_id or "").strip().lower()
        if normalized:
            payload = jobs.get(normalized)
            if not isinstance(payload, dict):
                return None
            target_file = str(payload.get("target_file") or "").strip()
            if not target_file:
                return None
            return payload

        entries = list(jobs.values())
        entries.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
        for payload in entries:
            if not isinstance(payload, dict):
                continue
            if str(payload.get("job_type") or "").strip().lower() == "chat_backfill":
                continue
            status = str(payload.get("status") or "").strip().lower()
            if status not in {"manual_required", "failed", "captcha_required", "import_failed", "import_partial"}:
                continue
            target_file = str(payload.get("target_file") or "").strip()
            if not target_file:
                continue
            return payload
        return None

    # 在收件目录中定位要导入的字幕或压缩包。
    def __pick_inbox_subtitle_source(self, *, inbox_dir: Path, file_hint: str = "") -> Tuple[Optional[Path], bool]:
        candidates = self.__iter_manual_inbox_candidates(inbox_dir=inbox_dir, file_hint=file_hint)
        if not candidates:
            return None, False
        cutoff_seconds = max(5, int(self._manual_subtitle_recent_minutes)) * 60
        now_ts = time.time()
        recent = []
        for path in candidates:
            try:
                age = now_ts - float(path.stat().st_mtime)
            except Exception:
                age = float("inf")
            if age <= cutoff_seconds:
                recent.append(path)
        if recent:
            return recent[0], False
        return candidates[0], True

    # 枚举收件目录中的可用字幕源。
    def __iter_manual_inbox_candidates(self, *, inbox_dir: Path, file_hint: str = "") -> List[Path]:
        hint = str(file_hint or "").strip().lower()
        files: List[Path] = []
        for candidate in inbox_dir.rglob("*"):
            if not candidate.is_file():
                continue
            if not self.__is_manual_subtitle_source(candidate):
                continue
            if hint and hint not in candidate.name.lower():
                continue
            files.append(candidate)

        # 获取候选文件修改时间供排序使用。
        def _mtime(path: Path) -> float:
            try:
                return float(path.stat().st_mtime)
            except Exception:
                return 0.0

        files.sort(
            key=_mtime,
            reverse=True,
        )
        if len(files) > 2000:
            files = files[:2000]
        return files

    # 按扩展名判断能否作为手动导入来源。
    def __is_manual_subtitle_source(self, path: Path) -> bool:
        suffix = path.suffix.lower()
        return suffix in self._subtitle_suffixes or suffix in self._subtitle_archive_suffixes

    # 收集符合目标路径和季号条件的视频。
    def __collect_manual_target_videos(self, *, target_path: Path, season_hint: Optional[int]) -> List[Path]:
        videos = [target_path]
        if season_hint is None:
            return videos
        for sibling in target_path.parent.iterdir():
            if not sibling.is_file() or not self.__is_video_file(str(sibling)):
                continue
            parsed = self.__parse_media_context_from_file(sibling, forced_media_type="series")
            if self.__to_int(parsed.get("season")) != season_hint:
                continue
            if self.__to_int(parsed.get("episode")) is None:
                continue
            videos.append(sibling)
        deduped: List[Path] = []
        seen = set()
        for path in videos:
            key = self.__normalize_path(str(path))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(path)
        return sorted(deduped, key=lambda item: item.name.lower())

    # 为指定任务准备字幕源与目标视频。
    def __import_subtitles_for_job(
        self,
        *,
        source_file: Path,
        target_videos: List[Path],
        target_fallback: Path,
        season_hint: Optional[int],
        subtitle_language: str,
    ) -> Tuple[List[dict], List[dict], List[str], str]:
        subtitle_files: List[Path] = []
        if source_file.suffix.lower() in self._subtitle_suffixes:
            subtitle_files = [source_file]
        else:
            with tempfile.TemporaryDirectory(prefix="sab-inbox-") as tmp_dir:
                extracted, error_message = self.__extract_archive_subtitles(
                    archive_file=source_file,
                    output_dir=Path(tmp_dir),
                )
                if error_message:
                    return [], [], [], error_message
                subtitle_files = extracted

        if not subtitle_files:
            return [], [], [], f"未在文件中找到可用字幕: {source_file.name}"
        return self.__apply_subtitle_sources_to_targets(
            subtitle_sources=subtitle_files,
            target_videos=target_videos,
            target_fallback=target_fallback,
            season_hint=season_hint,
            subtitle_language=subtitle_language,
        )

    # 将字幕源匹配到目标视频并记录各文件写入结果。
    def __apply_subtitle_sources_to_targets(
        self,
        *,
        subtitle_sources: List[Path],
        target_videos: List[Path],
        target_fallback: Path,
        season_hint: Optional[int],
        subtitle_language: str,
    ) -> Tuple[List[dict], List[dict], List[str], str]:
        imported: List[dict] = []
        skipped: List[dict] = []
        unmatched: List[str] = []

        episode_targets: Dict[int, Path] = {}
        for video in target_videos:
            parsed = self.__parse_media_context_from_file(video, forced_media_type="series")
            episode = self.__to_int(parsed.get("episode"))
            if episode is None:
                continue
            episode_targets[episode] = video

        chosen: Dict[str, Dict[str, Any]] = {}
        if episode_targets:
            for subtitle in subtitle_sources:
                matched = self.__match_subtitle_to_episode_target(
                    subtitle_file=subtitle,
                    episode_targets=episode_targets,
                    season_hint=season_hint,
                )
                if matched is None:
                    unmatched.append(subtitle.name)
                    continue
                episode_no, target_video, score = matched
                key = self.__normalize_path(str(target_video))
                current = chosen.get(key)
                if current is None or score > int(current.get("score") or 0):
                    chosen[key] = {
                        "episode": episode_no,
                        "video": target_video,
                        "source": subtitle,
                        "score": score,
                    }
                elif score == int(current.get("score") or 0):
                    old_name = str(current.get("source").name if isinstance(current.get("source"), Path) else "")
                    if len(subtitle.name) < len(old_name):
                        chosen[key] = {
                            "episode": episode_no,
                            "video": target_video,
                            "source": subtitle,
                            "score": score,
                        }
            for subtitle in subtitle_sources:
                if not any(self.__normalize_path(str(subtitle)) == self.__normalize_path(str(item.get("source"))) for item in chosen.values()):
                    if subtitle.name not in unmatched:
                        unmatched.append(subtitle.name)
        else:
            best_source = self.__pick_best_subtitle_source(
                subtitle_sources=subtitle_sources,
                target_video=target_fallback,
            )
            if best_source is None:
                return [], [], [path.name for path in subtitle_sources], "未找到可匹配的字幕文件"
            key = self.__normalize_path(str(target_fallback))
            chosen[key] = {
                "episode": None,
                "video": target_fallback,
                "source": best_source,
                "score": 100,
            }
            for subtitle in subtitle_sources:
                if self.__normalize_path(str(subtitle)) != self.__normalize_path(str(best_source)):
                    unmatched.append(subtitle.name)

        for item in chosen.values():
            video = item.get("video")
            source = item.get("source")
            if not isinstance(video, Path) or not isinstance(source, Path):
                continue
            subtitle_format = source.suffix.lower().lstrip(".")
            if not subtitle_format:
                subtitle_format = "srt"
            subtitle_path = Path(
                self.__build_subtitle_path(
                    str(video),
                    subtitle_format,
                    language=subtitle_language,
                )
            )
            if subtitle_path.exists() and not self._overwrite:
                skipped.append(
                    {
                        "video": str(video),
                        "subtitle": str(subtitle_path),
                        "reason": "已存在同名字幕且未开启覆盖",
                    }
                )
                continue

            try:
                content = source.read_bytes()
                subtitle_path.parent.mkdir(parents=True, exist_ok=True)
                content, _ = self.__maybe_auto_sync_timing(
                    content=content,
                    subtitle_format=subtitle_format,
                    media_file=video,
                    subtitle_file=subtitle_path,
                )
                subtitle_path.write_bytes(content)
            except Exception as err:
                return imported, skipped, unmatched, f"写入字幕失败: {str(err)}"
            imported.append(
                {
                    "video": str(video),
                    "subtitle": str(subtitle_path),
                    "source": source.name,
                    "episode": item.get("episode"),
                }
            )
        return imported, skipped, unmatched, ""

    # 将单份字幕匹配到对应剧集文件。
    def __match_subtitle_to_episode_target(
        self,
        *,
        subtitle_file: Path,
        episode_targets: Dict[int, Path],
        season_hint: Optional[int],
    ) -> Optional[Tuple[int, Path, int]]:
        file_name = subtitle_file.stem
        season_episode_match = self._season_episode_pattern.search(file_name)
        if season_episode_match:
            season_no = int(season_episode_match.group(1))
            episode_no = int(season_episode_match.group(2))
            target = episode_targets.get(episode_no)
            if target is not None:
                if season_hint is None or season_hint == season_no:
                    return episode_no, target, 120
                return episode_no, target, 100

        episode_no = self.__extract_episode_hint_from_name(file_name)
        if episode_no is not None:
            target = episode_targets.get(episode_no)
            if target is not None:
                return episode_no, target, 80

        if len(episode_targets) == 1:
            only_episode, target = list(episode_targets.items())[0]
            return only_episode, target, 20
        return None

    # 从文件名提取用于手动匹配的集号。
    @staticmethod
    def __extract_episode_hint_from_name(value: str) -> Optional[int]:
        text = str(value or "")
        patterns = [
            r"(?<!\d)e[p]?\s*0*([1-9]\d{0,2})(?!\d)",
            r"第\s*0*([1-9]\d{0,2})\s*[集话]",
        ]
        for pattern in patterns:
            matched = re.search(pattern, text, re.IGNORECASE)
            if not matched:
                continue
            try:
                return int(matched.group(1))
            except Exception:
                continue
        return None

    # 在多个可用字幕源中选择优先项。
    def __pick_best_subtitle_source(self, *, subtitle_sources: List[Path], target_video: Path) -> Optional[Path]:
        if not subtitle_sources:
            return None
        if len(subtitle_sources) == 1:
            return subtitle_sources[0]
        target_key = self.__normalize_subtitle_name_for_match(target_video.stem)
        target_episode_key = self.__season_episode_key(target_video.stem)
        best_item: Optional[Path] = None
        best_score = -1
        for candidate in subtitle_sources:
            score = 0
            candidate_key = self.__normalize_subtitle_name_for_match(candidate.stem)
            if target_key and candidate_key:
                score += int(SequenceMatcher(None, target_key, candidate_key).ratio() * 70)
            if target_episode_key and target_episode_key == self.__season_episode_key(candidate.stem):
                score += 40
            if self.__is_chinese_subtitle_name(candidate.stem):
                score += 6
            suffix = candidate.suffix.lower()
            if suffix == ".ass":
                score += 3
            elif suffix in {".ssa", ".srt"}:
                score += 2
            if score > best_score:
                best_item = candidate
                best_score = score
        return best_item

    # 从文件名标记判断字幕是否为中文。
    def __is_chinese_subtitle_name(self, value: str) -> bool:
        text = str(value or "").strip().lower()
        if not text:
            return False
        return any(marker in text for marker in self._chinese_subtitle_title_markers)

    # 解包并收集扩展名受支持的字幕文件。
    def __extract_archive_subtitles(self, *, archive_file: Path, output_dir: Path) -> Tuple[List[Path], str]:
        suffix = archive_file.suffix.lower()
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(archive_file, "r") as zf:
                    zf.extractall(path=output_dir)
            except Exception as err:
                return [], f"解压 zip 失败: {str(err)}"
        elif suffix in {".rar", ".7z"}:
            ok, message = self.__extract_archive_with_commands(archive_file=archive_file, output_dir=output_dir)
            if not ok:
                return [], message
        else:
            return [], f"不支持的压缩格式: {archive_file.suffix}"

        subtitles: List[Path] = []
        for candidate in output_dir.rglob("*"):
            if not candidate.is_file():
                continue
            if candidate.suffix.lower() not in self._subtitle_suffixes:
                continue
            subtitles.append(candidate)
        subtitles.sort(key=lambda item: item.name.lower())
        return subtitles, ""

    # 调用本地可用的解压工具并返回失败原因。
    def __extract_archive_with_commands(self, *, archive_file: Path, output_dir: Path) -> Tuple[bool, str]:
        seven_zip = (
            shutil.which("7z")
            or shutil.which("7zz")
            or shutil.which("7za")
            or shutil.which("7zr")
        )
        if seven_zip:
            cmd = [seven_zip, "x", "-y", str(archive_file), f"-o{output_dir}"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=max(120, self._timeout))
            if proc.returncode == 0:
                return True, ""
            stderr = (proc.stderr or proc.stdout or "").strip()
            return False, f"解压失败(7z): {stderr[:240]}"

        if archive_file.suffix.lower() == ".rar":
            unrar = shutil.which("unrar")
            if unrar:
                cmd = [unrar, "x", "-o+", str(archive_file), str(output_dir)]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=max(120, self._timeout))
                if proc.returncode == 0:
                    return True, ""
                stderr = (proc.stderr or proc.stdout or "").strip()
                return False, f"解压失败(unrar): {stderr[:240]}"
        return False, "当前环境缺少压缩包解压工具，请安装 7z（或 rar 场景安装 unrar）"

    # 启动聊天触发的后台扫描并保留回复上下文。
    def __start_chat_backfill_job(
        self,
        *,
        message_context: Optional[Dict[str, Any]],
        max_files: int,
        name_contains: str,
    ) -> None:
        if not self._host:
            self.__post_message_to_context(
                title="Subtitle Agent 查漏失败",
                text="未配置 Subtitle Agent 地址",
                message_context=message_context,
            )
            return

        include_paths = self.__merge_csv_values(self._include_paths)
        if not include_paths:
            self.__post_message_to_context(
                title="Subtitle Agent 查漏失败",
                text="未配置“仅扫描目录(刮削后)”路径",
                message_context=message_context,
            )
            return

        job_id = uuid4().hex[:8]
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        job_payload = {
            "job_id": job_id,
            "status": "queued",
            "job_type": "chat_backfill",
            "media_name": f"查漏任务({name_contains or '全量'})",
            "title": name_contains or "查漏任务",
            "message": "任务排队中",
            "max_files": max_files,
            "name_contains": name_contains,
            "include_paths": ",".join(include_paths),
            "created_at": now_text,
            "updated_at": now_text,
        }
        self.__save_manual_job(job_id=job_id, payload=job_payload)

        root_hint = ",".join(include_paths[:3])
        if len(include_paths) > 3:
            root_hint = f"{root_hint} 等{len(include_paths)}个目录"
        lines = [
            f"任务ID: {job_id}",
            f"扫描目录: {root_hint}",
            f"最大扫描: {max_files}",
        ]
        if name_contains:
            lines.append(f"关键词: {name_contains}")
        self.__post_message_to_context(
            title="Subtitle Agent 查漏任务已提交",
            text="\n".join(lines),
            message_context=message_context,
        )

        worker = threading.Thread(
            target=self.__run_chat_backfill_job,
            kwargs={
                "job_id": job_id,
                "message_context": dict(message_context or {}),
                "include_paths": include_paths,
                "max_files": max_files,
                "name_contains": name_contains,
            },
            daemon=True,
            name=f"subtitleagentbridge-chat-backfill-{job_id}",
        )
        worker.start()

    # 执行聊天回填任务并向原渠道反馈结果。
    def __run_chat_backfill_job(
        self,
        *,
        job_id: str,
        message_context: Optional[Dict[str, Any]],
        include_paths: List[str],
        max_files: int,
        name_contains: str,
    ) -> None:
        self.__update_manual_job(
            job_id=job_id,
            status="queued",
            message="等待补字幕锁释放中",
        )

        if not self._periodic_run_lock.acquire(timeout=max(1, int(self._chat_backfill_lock_wait_seconds))):
            self.__update_manual_job(
                job_id=job_id,
                status="failed",
                message="已有补字幕任务在执行，等待超时，请稍后重试。",
            )
            self.__post_message_to_context(
                title="Subtitle Agent 查漏任务冲突",
                text=f"任务ID: {job_id}\n已有补字幕任务在执行，等待超时，请稍后重试。",
                message_context=message_context,
            )
            return

        try:
            self.__update_manual_job(
                job_id=job_id,
                status="running",
                message="查漏任务执行中",
            )
            response = self.backfill_directory(
                apikey=settings.API_TOKEN,
                directory=include_paths[0],
                recursive=self._periodic_recursive,
                media_type="",
                languages=self._languages,
                name_contains=name_contains,
                include_paths=",".join(include_paths),
                exclude_paths="",
                exclude_keywords="",
                title_aliases="",
                overwrite=self._overwrite,
                max_files=max_files,
                limit=self._limit,
            )
            ok = bool(getattr(response, "success", False))
            message = str(getattr(response, "message", "") or "")
            self.__update_manual_job(
                job_id=job_id,
                status="success" if ok else "failed",
                message=message or ("查漏完成" if ok else "查漏失败"),
                result_data=response.data if isinstance(getattr(response, "data", None), dict) else {},
            )
            self.__post_message_to_context(
                title="Subtitle Agent 查漏完成" if ok else "Subtitle Agent 查漏失败",
                text=f"任务ID: {job_id}\n{message}",
                message_context=message_context,
            )
        except Exception as err:
            self.__update_manual_job(
                job_id=job_id,
                status="failed",
                message=f"查漏任务异常: {str(err)}",
            )
            self.__post_message_to_context(
                title="Subtitle Agent 查漏异常",
                text=f"任务ID: {job_id}\n{str(err)}",
                message_context=message_context,
            )
            logger.error(f"[SubtitleAgentBridge] 查漏任务异常 {job_id}: {str(err)}")
        finally:
            self._periodic_run_lock.release()

    # 从指令参数或原始消息中提取操作内容。
    @staticmethod
    def __extract_command_args(command: str, arg_str: str, fallback_text: str) -> str:
        text = str(arg_str or "").strip()
        if text:
            return text
        fallback = str(fallback_text or "").strip()
        if not fallback:
            return ""
        return re.sub(rf"^\s*/?{re.escape(command)}\b", "", fallback, flags=re.IGNORECASE).strip()

    # 从聊天回复中识别验证码与关联任务。
    @staticmethod
    def __parse_captcha_reply(text: str) -> Optional[Tuple[str, str]]:
        matched = re.match(
            r"^\s*(?:/?subcap(?:tcha)?|/?字幕\s*验证码)\s+([A-Za-z0-9]{4,32})\s+([A-Za-z0-9]{3,16})\s*$",
            text,
            re.I,
        )
        if not matched:
            return None
        return matched.group(1).lower(), matched.group(2)

    @staticmethod
    def __is_local_storage(storage: Any) -> bool:
        """判断目标存储引用是否指向本机文件系统（兼容 V3 多存储实例 ID）。"""
        if storage is None:
            return True
        raw_storage = getattr(storage, "value", storage)
        storage_ref = str(raw_storage).strip()
        if not storage_ref or storage_ref.lower() == "local":
            return True
        try:
            conf = StorageHelper().get_storage(storage_ref)
        except Exception:
            return False
        if conf is None:
            return False
        return str(getattr(conf, "type", "") or "").strip().lower() == "local"

    @staticmethod
    def __resolve_media_identity(mediainfo: Any) -> Tuple[Optional[MediaSource], Optional[str]]:
        """从 V3 统一媒体对象中提取规范化的 (media_source, media_id)。"""
        try:
            media_source, media_id = resolve_media_identity(media=mediainfo)
            if media_source and media_id:
                return media_source, str(media_id)
        except Exception:
            pass
        raw_source = getattr(mediainfo, "media_source", None)
        raw_id = getattr(mediainfo, "media_id", None)
        if not raw_source or raw_id in (None, "", 0, "0"):
            return None, None
        try:
            source = raw_source if isinstance(raw_source, MediaSource) else MediaSource(str(raw_source).strip())
        except Exception:
            return None, None
        return source, str(raw_id).strip()

    @staticmethod
    def __normalize_notification_channel(value: Any) -> Optional[NotificationChannel]:
        """将事件中的渠道字段规范化为 V3 NotificationChannel 枚举。"""
        if isinstance(value, NotificationChannel):
            return value
        if not value:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            return NotificationChannel(text)
        except ValueError:
            lowered = text.casefold()
            for member in NotificationChannel:
                if member.name.casefold() == lowered or str(member.value).casefold() == lowered:
                    return member
            return None

    # 按原消息渠道和用户上下文发送回复。
    def __post_message_to_context(
        self,
        *,
        title: str,
        text: str,
        message_context: Optional[Dict[str, Any]],
        image: Optional[str] = None,
        notice_type: Optional[str] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "mtype": MessageType.Plugin,
            "title": title,
            "text": text,
        }
        if notice_type:
            payload["notice_type"] = notice_type
        if image:
            payload["image"] = image
        if isinstance(message_context, dict):
            channel = self.__normalize_notification_channel(message_context.get("channel"))
            source = message_context.get("source")
            userid = message_context.get("userid")
            if channel is not None:
                payload["channel"] = channel
            if source:
                payload["source"] = str(source).strip()
            if userid:
                payload["userid"] = userid
        self.post_message(**payload)

    # 兼容配置和事件载荷中的整数文本。
    @staticmethod
    def __to_int(value: Any) -> Optional[int]:
        if value in [None, "", 0, "0"]:
            return None
        try:
            return int(value)
        except Exception:
            return None

    # 将配置中的不同开关表示转换为布尔值。
    @staticmethod
    def __to_bool(value: Any, default: bool = False) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on", "y"}:
            return True
        if text in {"0", "false", "no", "off", "n"}:
            return False
        return default

    # 约束定时扫描的调度模式。
    @staticmethod
    def __normalize_periodic_mode(value: Any) -> str:
        mode = str(value or "").strip().lower()
        if mode in {"daily", "day", "cron"}:
            return "daily"
        return "interval"

    # 规范化内嵌字幕的跳过策略。
    @staticmethod
    def __normalize_embedded_subtitle_skip_mode(value: Any) -> str:
        mode = str(value or "").strip().lower()
        if mode in {"", "auto", "smart", "chinese", "zh", "zh-only", "zh_only"}:
            return "chinese"
        if mode in {"any", "all", "true", "1", "yes", "on"}:
            return "any"
        if mode in {"off", "false", "0", "no", "none"}:
            return "off"
        return "chinese"

    # 校验每日执行时间并处理无效配置。
    @staticmethod
    def __normalize_daily_time(value: Any) -> str:
        text = str(value or "").strip()
        match = re.match(r"^(\d{1,2}):(\d{1,2})$", text)
        if not match:
            return "03:30"
        hour = max(0, min(int(match.group(1)), 23))
        minute = max(0, min(int(match.group(2)), 59))
        return f"{hour:02d}:{minute:02d}"

    # 计算距离下一次每日扫描的等待秒数。
    def __seconds_until_daily_run(self, daily_time: str) -> int:
        normalized = self.__normalize_daily_time(daily_time)
        hour, minute = (int(part) for part in normalized.split(":"))
        now = datetime.now()
        next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if next_run <= now:
            next_run = next_run + timedelta(days=1)
        return max(1, int((next_run - now).total_seconds()))

    # 将媒体类型转换为代理使用的标识。
    @staticmethod
    def __normalize_media_type(value: Any) -> str:
        text = str(value or "").strip().lower()
        if text in {"series", "tv", "show", "episode"}:
            return "series"
        if text in {"movie", "film"}:
            return "movie"
        return ""

    # 统一路径表示以便匹配目录规则。
    @staticmethod
    def __normalize_path(value: Any) -> str:
        return str(value or "").replace("\\", "/").strip().rstrip("/").lower()

    # 补齐服务地址协议并清理末尾斜杠。
    @staticmethod
    def __normalize_host(host: Any) -> str:
        if not host:
            return ""
        value = str(host).strip()
        if not value:
            return ""
        if not value.startswith("http"):
            value = f"http://{value}"
        if value.endswith("/"):
            value = value[:-1]
        return value

    # 保留完整链接，将相对接口路径拼接到代理地址。
    def __compose_url(self, path: str) -> str:
        if str(path).startswith("http://") or str(path).startswith("https://"):
            return str(path)
        if not self._host:
            return str(path)
        return urljoin(f"{self._host}/", str(path).lstrip("/"))

    # 优先使用配置的网页地址生成通知链接。
    def __compose_web_url(self, path: str) -> str:
        value = str(path or "").strip()
        if value.startswith("http://") or value.startswith("https://"):
            return value
        base = str(self._web_base_url or self._runtime_web_base_url or "").strip()
        if not base:
            return value
        return urljoin(f"{base}/", value.lstrip("/"))

    # 仅使用任务令牌生成验证码网页路径。
    def __build_captcha_web_path(self, web_token: str) -> str:
        token = str(web_token or "").strip()
        if not token:
            return "/api/v1/plugin/SubtitleAgentBridge/captcha_web"
        return f"/api/v1/plugin/SubtitleAgentBridge/captcha_web?token={token}"

    # 未显式配置网页地址时记录当前请求的访问入口。
    def __remember_web_base_url(self, request: Optional[FastAPIRequest]) -> None:
        if self._web_base_url:
            return
        if request is None:
            return
        try:
            host = str((request.headers or {}).get("host") or "").strip()
            if not host:
                return
            scheme = str(getattr(request.url, "scheme", "") or "").strip() or "http"
            runtime = self.__normalize_host(f"{scheme}://{host}")
            if runtime:
                self._runtime_web_base_url = runtime
        except Exception:
            return
