"""缺集自动订阅：扫描 Emby 媒体库剧集缺集，自动在 MoviePilot 创建订阅补齐。

插件不直接下载、不修改媒体文件，只调用 MoviePilot 原生订阅接口为「有缺集且未订阅」的季创建订阅。
页面展示缺集明细、订阅状态与运行日志。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import quote, urlencode

from app.schemas import Response
from app.sdk import scheduler as scheduler_sdk
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from .page import build_form, build_page

PLUGIN_VERSION = "1.0.0"
RESULT_FILE = "result.json"
LOG_FILE = "history.log"
TMDB_CACHE_FILE = "tmdb_cache.json"
SCAN_JOB_ID = "scan"
MAX_LOG_LINES = 300
PAGE_LOG_LINES = 120
SUBSCRIPTION_PAGE_SIZE = 200
MAX_SUBSCRIPTION_PAGES = 50

# 已完结剧集季集结构基本不变，缓存更久；连载中每天刷新
ENDED_TTL_SECONDS = 30 * 86400
ONGOING_TTL_SECONDS = 86400
# 超过该时长未被访问的缓存条目在保存时清理
PRUNE_SECONDS = 60 * 86400

ENDED_STATUSES = {"ended", "canceled", "cancelled"}
# 不含影视剧集的媒体库类型
SKIPPED_COLLECTIONS = {
    "music", "books", "boxsets", "playlists", "musicvideos", "photos", "livetv", "audiobooks",
}
# MoviePilot 订阅状态
SUBSCRIPTION_STATES = {"R": "订阅中", "P": "待定", "S": "已暂停", "N": "未开始"}

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "notify": True,
    "onlyonce": False,
    "include_specials": False,
    "cron": "0 4 * * *",
    "servers": [],
    "libraries": [],
    "auto_subscribe": True,
    "min_missing": 1,
    "max_new_per_run": 20,
}


def _plain(value: Any) -> str:
    """取枚举值或对象的字符串形式。"""
    return str(getattr(value, "value", value) or "").strip()


def _parse_int(value: Any) -> Optional[int]:
    """尽量把任意输入转为整数，失败返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        try:
            return int(float(str(value).strip()))
        except (TypeError, ValueError):
            return None


def _as_dict(value: Any) -> dict:
    """把对象统一转成字典。"""
    if isinstance(value, dict):
        return value
    try:
        return dict(value) if value else {}
    except (TypeError, ValueError):
        return {}


def _to_str_list(value: Any) -> List[str]:
    """把配置项规范为字符串列表。"""
    if not value:
        return []
    if isinstance(value, str):
        value = [part.strip() for part in value.replace("，", ",").split(",")]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _normalize_config(config: Optional[dict]) -> Dict[str, Any]:
    """合并默认配置并做类型归一。"""
    cfg = dict(DEFAULT_CONFIG)
    if isinstance(config, dict):
        for key in cfg:
            if key in config:
                cfg[key] = config[key]
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["notify"] = bool(cfg.get("notify"))
    cfg["onlyonce"] = bool(cfg.get("onlyonce"))
    cfg["include_specials"] = bool(cfg.get("include_specials"))
    cfg["auto_subscribe"] = bool(cfg.get("auto_subscribe"))
    cfg["cron"] = str(cfg.get("cron") or "").strip()
    cfg["servers"] = _to_str_list(cfg.get("servers"))
    cfg["libraries"] = _to_str_list(cfg.get("libraries"))
    min_missing = _parse_int(cfg.get("min_missing"))
    cfg["min_missing"] = max(1, min(999, min_missing if min_missing is not None else 1))
    max_new = _parse_int(cfg.get("max_new_per_run"))
    cfg["max_new_per_run"] = max(1, min(200, max_new if max_new is not None else 20))
    return cfg


def _format_episodes(numbers: List[int]) -> str:
    """把集号列表压缩为 E1-E3, E5 的可读文本。"""
    if not numbers:
        return ""
    ordered = sorted(set(numbers))
    ranges: List[str] = []
    start = prev = ordered[0]
    for number in ordered[1:]:
        if number == prev + 1:
            prev = number
            continue
        ranges.append(f"E{start}" if start == prev else f"E{start}-E{prev}")
        start = prev = number
    ranges.append(f"E{start}" if start == prev else f"E{start}-E{prev}")
    return ", ".join(ranges)


def _provider_tmdb_id(item: dict) -> Optional[int]:
    """从 Emby 条目的 ProviderIds 读取 TMDB ID（键名大小写不固定）。"""
    providers = item.get("ProviderIds") or {}
    if not isinstance(providers, dict):
        return None
    for key, value in providers.items():
        if str(key).lower() == "tmdb":
            parsed = _parse_int(value)
            return parsed if parsed and parsed > 0 else None
    return None


def _is_virtual(item: dict) -> bool:
    """判断是否为 Emby「显示缺失集」生成的占位条目。"""
    return str(item.get("LocationType") or "").lower() == "virtual" or bool(item.get("IsMissing"))


class _EmbyError(RuntimeError):
    """Emby 请求失败。"""


class _EmbyReader:
    """只读 Emby 客户端；地址与密钥由宿主 Emby 服务实例按占位符注入。"""

    def __init__(self, name: str, instance: Any, page_size: int = 200) -> None:
        self.name = name
        self._instance = instance
        self._page_size = page_size

    def _request(self, path: str, params: Optional[dict] = None) -> Any:
        query = urlencode({key: value for key, value in (params or {}).items() if value is not None})
        url = f"[HOST]emby/{path}?{query + '&' if query else ''}api_key=[APIKEY]"
        response = self._instance.get_data(url)
        if response is None:
            raise _EmbyError(f"{self.name} 请求 {path} 无响应")
        try:
            status = getattr(response, "status_code", 200)
            if status >= 300:
                raise _EmbyError(f"{self.name} 请求 {path} 返回 HTTP {status}")
            try:
                return response.json()
            except ValueError as err:
                raise _EmbyError(f"{self.name} 请求 {path} 返回内容无法解析") from err
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()

    def libraries(self) -> List[dict]:
        """读取全部媒体库。"""
        data = self._request("Library/VirtualFolders")
        return [library for library in data or [] if isinstance(library, dict)]

    def iter_items(self, parent_id: str, item_types: str, fields: str) -> Iterator[dict]:
        """分页遍历媒体库内指定类型的条目；某页没有新条目时停止，防止死循环。"""
        start = 0
        seen: set = set()
        while True:
            data = self._request(
                "Items",
                {
                    "ParentId": parent_id,
                    "Recursive": "true",
                    "IncludeItemTypes": item_types,
                    "Fields": fields,
                    "StartIndex": start,
                    "Limit": self._page_size,
                    "SortBy": "SortName",
                    "EnableImages": "false",
                    "EnableTotalRecordCount": "false",
                },
            )
            items = [item for item in (data or {}).get("Items") or [] if isinstance(item, dict)]
            fresh = [item for item in items if str(item.get("Id") or "") not in seen]
            seen.update(str(item.get("Id") or "") for item in fresh)
            yield from fresh
            if len(items) < self._page_size or not fresh:
                return
            start += self._page_size

    def series_episodes(self, series_id: str) -> List[dict]:
        """读取一部剧的全部单集（不含缺失占位条目）。"""
        data = self._request(
            f"Shows/{quote(str(series_id), safe='')}/Episodes",
            {
                "Fields": "ParentIndexNumber,IndexNumber,IndexNumberEnd,LocationType",
                "IsMissing": "false",
                "EnableImages": "false",
            },
        )
        return [
            item for item in (data or {}).get("Items") or []
            if isinstance(item, dict) and not _is_virtual(item)
        ]


def _select_libraries(libraries: List[dict], names: List[str]) -> List[Tuple[str, str, str]]:
    """筛选需要扫描的媒体库，返回 (名称, ID, 类型)。"""
    wanted = {name.strip() for name in names if name and name.strip()}
    selected: List[Tuple[str, str, str]] = []
    for library in libraries:
        if not isinstance(library, dict):
            continue
        name = str(library.get("Name") or "")
        collection = str(library.get("CollectionType") or "").lower()
        if collection in SKIPPED_COLLECTIONS:
            continue
        if wanted and name not in wanted:
            continue
        if collection == "homevideos" and not wanted:
            continue
        library_id = str(library.get("ItemId") or library.get("Id") or "")
        if library_id:
            selected.append((name, library_id, collection))
    return selected


def _episode_index(episodes: List[dict]) -> Dict[int, set]:
    """把 Emby 单集列表转为 季号 -> 已有集号集合（支持多集文件 IndexNumberEnd）。"""
    index: Dict[int, set] = {}
    for item in episodes:
        season = _parse_int(item.get("ParentIndexNumber"))
        episode = _parse_int(item.get("IndexNumber"))
        if season is None or episode is None:
            continue
        end = _parse_int(item.get("IndexNumberEnd"))
        if end is None or end < episode or end - episode > 50:
            end = episode
        bucket = index.setdefault(season, set())
        for number in range(episode, end + 1):
            bucket.add(number)
    return index


class _TmdbError(RuntimeError):
    """TMDB 查询失败。"""


class _TmdbClient:
    """按剧集 TMDB ID 读取季集结构（含播出日期），带持久缓存。"""

    def __init__(self, cache_file: Path, language: str = "zh-CN") -> None:
        self._cache_file = cache_file
        self._language = language
        self._api: Any = None
        self._dirty = False
        self._cache: Dict[str, dict] = self._load()

    def _load(self) -> Dict[str, dict]:
        try:
            data = json.loads(self._cache_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as err:
            logger.warning(f"缺集自动订阅：TMDB 缓存无法读取，已重建：{err}")
            return {}

    def _client(self) -> Any:
        if self._api is None:
            from app.modules.themoviedb.tmdbapi import TmdbApi

            self._api = TmdbApi(language=self._language)
        return self._api

    def _fresh(self, entry: dict) -> bool:
        fetched = float(entry.get("fetched_at") or 0)
        ttl = ENDED_TTL_SECONDS if str(entry.get("status") or "").lower() in ENDED_STATUSES else ONGOING_TTL_SECONDS
        return time.time() - fetched < ttl

    def _fetch(self, tmdb_id: int) -> dict:
        client = self._client()
        try:
            details = _as_dict(client.tv.details(tmdb_id, append_to_response=""))
        except Exception as err:  # noqa: BLE001
            raise _TmdbError(str(err) or err.__class__.__name__) from err
        if not details.get("id"):
            raise _TmdbError("TMDB 未返回剧集信息")
        seasons: Dict[str, List[dict]] = {}
        for season_info in details.get("seasons") or []:
            season = _parse_int(_as_dict(season_info).get("season_number"))
            if season is None:
                continue
            try:
                season_detail = _as_dict(client.season_obj.details(tmdb_id, season, append_to_response=""))
            except Exception as err:  # noqa: BLE001
                raise _TmdbError(f"第 {season} 季读取失败：{err}") from err
            if not season_detail:
                raise _TmdbError(f"第 {season} 季读取失败")
            episodes: List[dict] = []
            for raw in season_detail.get("episodes") or []:
                episode = _as_dict(raw)
                number = _parse_int(episode.get("episode_number"))
                if number is None:
                    continue
                episodes.append({
                    "episode": number,
                    "air_date": str(episode.get("air_date") or "")[:10],
                    "name": str(episode.get("name") or ""),
                })
            seasons[str(season)] = episodes
        return {
            "fetched_at": time.time(),
            "status": str(details.get("status") or ""),
            "name": str(details.get("name") or ""),
            "seasons": seasons,
        }

    def seasons(self, tmdb_id: int) -> Dict[int, List[dict]]:
        """返回 季号 -> 该季集列表（含播出日期），优先使用有效缓存。"""
        key = str(tmdb_id)
        entry = self._cache.get(key)
        if not entry or not self._fresh(entry):
            entry = self._fetch(tmdb_id)
            self._cache[key] = entry
        entry["used_at"] = time.time()
        self._dirty = True
        result: Dict[int, List[dict]] = {}
        for season_text, episodes in (entry.get("seasons") or {}).items():
            season = _parse_int(season_text)
            if season is None or not isinstance(episodes, list):
                continue
            result[season] = [episode for episode in episodes if isinstance(episode, dict)]
        return result

    def save(self) -> None:
        """清理长期未使用的缓存条目并写回缓存文件。"""
        if not self._dirty:
            return
        now = time.time()
        self._cache = {
            key: entry for key, entry in self._cache.items()
            if now - float(entry.get("used_at") or entry.get("fetched_at") or 0) < PRUNE_SECONDS
        }
        try:
            self._cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._cache, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._cache_file)
            self._dirty = False
        except OSError as err:
            logger.warning(f"缺集自动订阅：TMDB 缓存保存失败：{err}")

    def close(self) -> None:
        """释放 TMDB 客户端。"""
        if self._api is not None and hasattr(self._api, "close"):
            try:
                self._api.close()
            except Exception as err:  # noqa: BLE001
                logger.debug(f"缺集自动订阅：TMDB 客户端关闭失败：{err}")
        self._api = None


def _build_subscription_index(subscriptions: List[Any]) -> Dict[Tuple[str, str, Optional[int]], Any]:
    """按 (媒体来源, 媒体 ID, 季号) 建立订阅索引。"""
    index: Dict[Tuple[str, str, Optional[int]], Any] = {}
    for subscription in subscriptions:
        source = _plain(getattr(subscription, "media_source", None)).lower()
        media_id = _plain(getattr(subscription, "media_id", None))
        if not source or not media_id:
            continue
        season = _parse_int(getattr(subscription, "season", None))
        index.setdefault((source, media_id, season), subscription)
    return index


def _subscription_state_text(subscription: Any) -> str:
    """生成订阅状态文字，如「订阅中，缺 3 集」。"""
    state = SUBSCRIPTION_STATES.get(_plain(getattr(subscription, "state", None)), "已订阅")
    lack = _parse_int(getattr(subscription, "lack_episode", None))
    return f"{state}，缺 {lack} 集" if lack else state


def _is_aired(air_date: str, today: str) -> bool:
    """判断单集是否已播出（未知播出日期的不计入）。"""
    return bool(air_date) and air_date <= today


_WEEKDAY_NAMES = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


def _standard_weekdays(field: str) -> str:
    """把标准 crontab 的星期字段（0 和 7 为周日）改写为英文缩写，避免 APScheduler 把 0 当作周一。"""
    if field in ("*", "?"):
        return field
    names: List[str] = []
    for item in field.split(","):
        body, _, step_text = item.partition("/")
        if "/" in item and not step_text:
            raise ValueError(f"星期字段缺少步长：{field}")
        if body == "*":
            low, high = 0, 6
        elif "-" in body:
            low, high = body.split("-", 1)
        else:
            low = high = body
        if not (str(low).isdigit() and str(high).isdigit()):
            # 英文缩写（含 mon-fri 这类范围）原样交给 APScheduler 解析
            if item not in names:
                names.append(item)
            continue
        start, end = int(low), int(high)
        if step_text and body != "*" and "-" not in body:
            end = 6
        step = int(step_text) if step_text.isdigit() else (1 if not step_text else 0)
        if step < 1 or not 0 <= start <= end <= 7:
            raise ValueError(f"星期字段无效：{field}")
        for day in range(start, end + 1, step):
            name = _WEEKDAY_NAMES[day % 7]
            if name not in names:
                names.append(name)
    return ",".join(names)


def _build_cron_trigger(expression: str) -> Any:
    """按标准 crontab 含义（星期 0 和 7 为周日）创建 APScheduler 触发器。"""
    from apscheduler.triggers.cron import CronTrigger

    fields = expression.split()
    if len(fields) != 5:
        raise ValueError(f"需要 5 个字段，实际为 {len(fields)} 个：{expression}")
    fields[4] = _standard_weekdays(fields[4])
    return CronTrigger.from_crontab(" ".join(fields))


class AutoMissSubscribe(_PluginBase):
    """缺集自动订阅插件主类：管理配置、定时与手动扫描、订阅创建、详情页和接口。"""

    plugin_name = "缺集自动订阅"
    plugin_desc = "扫描 Emby 媒体库剧集缺集（对照 TMDB 已播集数），自动为缺集且未订阅的季创建 MoviePilot 订阅，页面展示缺集明细、订阅状态与运行日志。"
    plugin_icon = "Emby_A.png"
    plugin_version = PLUGIN_VERSION
    plugin_label = "媒体库,Emby,缺集,订阅"
    plugin_author = "uaena112"
    author_url = "https://github.com/uaena112"
    plugin_config_prefix = "automisssubscribe_"
    plugin_order = 61
    auth_level = 1

    _enabled = False
    _config: Dict[str, Any]
    _stop_event: Optional[threading.Event] = None
    _scan_lock: Optional[threading.Lock] = None
    _log_lock: Optional[threading.Lock] = None
    _progress = ""

    def __init__(self) -> None:
        super().__init__()
        self._config = dict(DEFAULT_CONFIG)
        self._log_lock = threading.Lock()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """读取配置并重建运行状态；保存时勾选立即扫描则加入一次性任务。"""
        self.stop_service()
        self._config = _normalize_config(config)
        self._enabled = self._config["enabled"]
        self._stop_event = threading.Event()
        self._scan_lock = threading.Lock()
        self._progress = ""
        if self._config["onlyonce"]:
            self._config["onlyonce"] = False
            self.update_config(self._config)
            if self._enabled:
                self._queue_scan()
            else:
                logger.warning("缺集自动订阅：插件未启用，已忽略立即扫描")

    def get_state(self) -> bool:
        """返回插件是否启用。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """不注册远程命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """注册页面按钮与外部查询使用的接口。"""
        return [
            {
                "path": "/scan",
                "endpoint": self.api_scan,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即扫描缺集并自动订阅",
                "response_model": Response,
            },
            {
                "path": "/refresh",
                "endpoint": self.api_refresh,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "刷新页面状态",
                "response_model": Response,
            },
            {
                "path": "/clear_log",
                "endpoint": self.api_clear_log,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "清空运行日志",
                "response_model": Response,
            },
            {
                "path": "/report",
                "endpoint": self.api_report,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询最近一次扫描结果",
                "response_model": Response,
            },
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """插件启用且配置了 cron 时注册定时扫描。"""
        if not self._enabled or not self._config.get("cron"):
            return []
        try:
            trigger = _build_cron_trigger(self._config["cron"])
        except Exception as err:  # noqa: BLE001
            logger.error(f"缺集自动订阅：cron 表达式无效：{err}")
            return []
        return [{
            "id": f"{self.__class__.__name__}.Scan",
            "name": "缺集自动订阅扫描",
            "trigger": trigger,
            "func": self.run_scan,
            "kwargs": {},
        }]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回配置页面与默认配置。"""
        return build_form(self._emby_server_names()), dict(DEFAULT_CONFIG)

    def get_page(self) -> List[dict]:
        """返回缺集明细 / 订阅状态 / 运行日志详情页。"""
        return build_page(
            self.__class__.__name__,
            self._load_result(),
            self._progress,
            self._read_logs(PAGE_LOG_LINES),
        )

    def stop_service(self) -> None:
        """通知正在执行的扫描尽快结束，并取消尚未执行的一次性扫描。"""
        if self._stop_event is not None:
            self._stop_event.set()
        try:
            scheduler_sdk.remove_plugin_once_job(self.__class__.__name__, SCAN_JOB_ID)
        except Exception as err:  # noqa: BLE001 - 调度器未运行时不影响停止
            logger.debug(f"缺集自动订阅：取消一次性扫描失败：{err}")

    # ------------------------------------------------------------------
    # 接口
    # ------------------------------------------------------------------

    def api_scan(self) -> Response:
        """加入一次性扫描任务。"""
        if not self._enabled:
            return Response(success=False, message="请先启用插件", data={"queued": False})
        if self._is_running():
            return Response(success=False, message="已有扫描正在进行", data={"queued": False})
        queued = self._queue_scan()
        return Response(
            success=queued,
            message="已开始扫描，完成后点击「刷新状态」查看结果" if queued else "调度器未运行，无法开始扫描",
            data={"queued": queued},
        )

    def api_refresh(self) -> Response:
        """刷新页面状态。"""
        return Response(success=True, message="已刷新", data={"running": self._is_running()})

    def api_clear_log(self) -> Response:
        """清空运行日志文件。"""
        try:
            path = self.get_data_path() / LOG_FILE
            path.write_text("", encoding="utf-8")
            return Response(success=True, message="已清空运行日志", data={})
        except OSError as err:
            return Response(success=False, message=f"清空日志失败：{err}", data={})

    def api_report(self) -> Response:
        """返回最近一次扫描结果（缺集明细、订阅状态与统计）。"""
        return Response(success=True, message="", data=self._load_result() or {})

    # ------------------------------------------------------------------
    # 扫描与订阅
    # ------------------------------------------------------------------

    def run_scan(self) -> None:
        """执行一次扫描：读取 Emby 缺集 -> 对照订阅 -> 为未订阅的缺集季创建订阅。"""
        lock = self._scan_lock
        stop_event = self._stop_event
        if lock is None or stop_event is None:
            return
        if not lock.acquire(blocking=False):
            self._log("INFO", "已有扫描正在进行，跳过本次触发")
            return
        started = time.time()
        tmdb: Optional[_TmdbClient] = None
        try:
            self._log("INFO", "开始扫描媒体库缺集")
            config = self._config
            errors: List[str] = []
            readers = self._build_readers(errors)
            subscriptions = self._load_subscriptions()
            sub_index = _build_subscription_index(subscriptions)
            tmdb = _TmdbClient(self.get_data_path() / TMDB_CACHE_FILE)
            today = date.today().isoformat()
            stats: Dict[str, Any] = {
                "series": 0,
                "unmatched": 0,
                "tmdb_failed": 0,
                "missing_seasons": 0,
                "missing_episodes": 0,
                "existing_subscriptions": 0,
                "new_subscriptions": 0,
                "subscribe_failures": 0,
            }
            rows: List[dict] = []
            new_counter: List[int] = [0]

            for reader in readers:
                if stop_event.is_set():
                    break
                try:
                    libraries = reader.libraries()
                except Exception as err:  # noqa: BLE001
                    errors.append(f"读取 Emby 服务器「{reader.name}」媒体库失败：{err}")
                    self._log("ERROR", f"读取 Emby 服务器「{reader.name}」媒体库失败：{err}")
                    continue
                for lib_name, lib_id, collection in _select_libraries(libraries, config["libraries"]):
                    if stop_event.is_set():
                        break
                    if collection == "movies":
                        continue
                    try:
                        series_iter = reader.iter_items(lib_id, "Series", "Path,ProviderIds,ProductionYear")
                        for raw in series_iter:
                            if stop_event.is_set():
                                break
                            self._process_series(
                                reader=reader, raw=raw, lib_name=lib_name,
                                config=config, sub_index=sub_index, tmdb=tmdb, today=today,
                                stats=stats, rows=rows, errors=errors,
                                new_counter=new_counter,
                            )
                    except Exception as err:  # noqa: BLE001
                        errors.append(f"扫描媒体库「{lib_name}」失败：{err}")
                        self._log("ERROR", f"扫描媒体库「{lib_name}」失败：{err}")

            aborted = stop_event.is_set()
            duration = round(time.time() - started, 1)
            result = {
                "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "duration_seconds": duration,
                "aborted": aborted,
                "stats": stats,
                "rows": rows,
                "errors": errors[:200],
            }
            self._save_result(result)
            self._progress = ""
            summary = (
                f"扫描完成：检查 {stats['series']} 部剧，缺集 {stats['missing_seasons']} 季共 {stats['missing_episodes']} 集，"
                f"已有订阅 {stats['existing_subscriptions']} 个，本轮新建订阅 {stats['new_subscriptions']} 个，"
                f"订阅失败 {stats['subscribe_failures']} 个"
                + (f"，错误 {len(errors)} 条" if errors else "")
                + ("（扫描被中止）" if aborted else "")
            )
            self._log("INFO", summary)
            if config.get("notify"):
                try:
                    self.post_message(title="缺集自动订阅", text=summary)
                except Exception as err:  # noqa: BLE001 - 通知失败不影响扫描结果
                    logger.warning(f"缺集自动订阅：发送通知失败：{err}")
        except Exception as err:  # noqa: BLE001 - 隔离宿主任务，避免线程崩溃
            self._progress = ""
            self._log("ERROR", f"扫描异常终止：{err}")
            logger.exception(f"缺集自动订阅：扫描异常终止：{err}")
        finally:
            if tmdb is not None:
                tmdb.save()
                tmdb.close()
            lock.release()

    def _process_series(
        self,
        *,
        reader: _EmbyReader,
        raw: dict,
        lib_name: str,
        config: Dict[str, Any],
        sub_index: Dict[Tuple[str, str, Optional[int]], Any],
        tmdb: _TmdbClient,
        today: str,
        stats: Dict[str, Any],
        rows: List[dict],
        errors: List[str],
        new_counter: List[int],
    ) -> None:
        """检查一部剧的缺集并按配置创建订阅。"""
        title = str(raw.get("Name") or "").strip()
        year = str(raw.get("ProductionYear") or "").strip()
        tmdb_id = _provider_tmdb_id(raw)
        stats["series"] += 1
        self._progress = f"正在检查《{title or '未知剧名'}》"
        if not tmdb_id:
            stats["unmatched"] += 1
            return
        try:
            seasons = tmdb.seasons(tmdb_id)
        except Exception as err:  # noqa: BLE001
            stats["tmdb_failed"] += 1
            errors.append(f"TMDB 读取《{title}》失败：{err}")
            self._log("WARN", f"TMDB 读取《{title}》（ID {tmdb_id}）失败：{err}")
            return
        try:
            episodes = reader.series_episodes(str(raw.get("Id") or ""))
        except Exception as err:  # noqa: BLE001
            errors.append(f"读取《{title}》单集失败：{err}")
            self._log("WARN", f"读取《{title}》单集失败：{err}")
            return
        have = _episode_index(episodes)

        for season in sorted(seasons):
            if season == 0 and not config["include_specials"]:
                continue
            season_eps = seasons[season]
            aired = [ep for ep in season_eps if _is_aired(str(ep.get("air_date") or ""), today)]
            if not aired:
                continue
            have_set = have.get(season, set())
            missing = sorted({ep["episode"] for ep in aired if ep["episode"] not in have_set})
            if len(missing) < int(config["min_missing"]):
                continue

            stats["missing_seasons"] += 1
            stats["missing_episodes"] += len(missing)
            row: Dict[str, Any] = {
                "title": title,
                "year": year,
                "tmdb_id": tmdb_id,
                "server": reader.name,
                "library": lib_name,
                "season": season,
                "missing": missing,
                "missing_text": _format_episodes(missing),
                "aired": len(aired),
                "have": len(aired) - len(missing),
                "state": "未订阅",
                "action": "未订阅",
                "message": "",
            }
            existing = None
            # MediaSource.TMDB 的稳定值为 "themoviedb"，同时兼容旧快照里的 "tmdb"
            for source_key in ("themoviedb", "tmdb"):
                existing = (
                    sub_index.get((source_key, str(tmdb_id), season))
                    or sub_index.get((source_key, str(tmdb_id), None))
                )
                if existing is not None:
                    break
            if existing is not None:
                stats["existing_subscriptions"] += 1
                row["state"] = _subscription_state_text(existing)
                row["action"] = "已存在订阅"
                rows.append(row)
                continue
            if not config["auto_subscribe"]:
                row["action"] = "未订阅（自动订阅未开启）"
                rows.append(row)
                continue
            if new_counter[0] >= int(config["max_new_per_run"]):
                row["action"] = f"已达本轮新订阅上限 {config['max_new_per_run']}，未订阅"
                rows.append(row)
                continue
            sid, msg = self._add_subscription(title, year, tmdb_id, season)
            if sid:
                new_counter[0] += 1
                stats["new_subscriptions"] += 1
                row["state"] = f"已创建订阅（ID {sid}）"
                row["action"] = "已自动订阅"
                self._log("INFO", f"已自动订阅：《{title}》第 {season} 季缺 {len(missing)} 集（订阅 ID {sid}）")
            else:
                stats["subscribe_failures"] += 1
                row["action"] = "订阅失败"
                row["message"] = msg or "未知原因"
                self._log("WARN", f"订阅失败：《{title}》第 {season} 季：{msg or '未知原因'}")
            rows.append(row)

    def _add_subscription(self, title: str, year: str, tmdb_id: int, season: int) -> Tuple[Optional[int], str]:
        """调用 MoviePilot 原生订阅接口为指定剧集季创建订阅。"""
        try:
            from app.chain.subscribe.facade import SubscribeChain
            from app.schemas.types import MediaSource, MediaType

            sid, msg = SubscribeChain().add(
                title=title,
                year=year or "",
                mtype=MediaType.TV,
                season=int(season),
                media_source=MediaSource.TMDB,
                media_id=str(tmdb_id),
                exist_ok=True,
                message=False,
            )
            return (_parse_int(sid), str(msg) if msg else "")
        except Exception as err:  # noqa: BLE001
            return None, str(err)

    # ------------------------------------------------------------------
    # 数据与宿主能力
    # ------------------------------------------------------------------

    def _build_readers(self, errors: List[str]) -> List[_EmbyReader]:
        """按配置获取已启用且已连接的 Emby 服务实例。"""
        try:
            from app.sdk.services import MediaServerHelper

            names = self._config.get("servers") or None
            services = MediaServerHelper().get_services(type_filter="emby", name_filters=names)
        except Exception as err:  # noqa: BLE001
            errors.append(f"读取 Emby 服务配置失败：{err}")
            self._log("ERROR", f"读取 Emby 服务配置失败：{err}")
            return []
        readers: List[_EmbyReader] = []
        for name, service in (services or {}).items():
            instance = getattr(service, "instance", None)
            if instance is None or (hasattr(instance, "is_inactive") and instance.is_inactive()):
                errors.append(f"Emby 服务器 {name} 未连接")
                continue
            readers.append(_EmbyReader(str(name), instance))
        if not readers and not errors:
            errors.append("未找到已启用的 Emby 媒体服务器，请先在 MoviePilot 中配置并连接 Emby")
        return readers

    def _emby_server_names(self) -> List[str]:
        """返回已配置的 Emby 服务器名称，供配置页选择。"""
        try:
            from app.sdk.services import MediaServerHelper

            configs = MediaServerHelper().get_configs()
        except Exception as err:  # noqa: BLE001
            logger.debug(f"缺集自动订阅：读取媒体服务器配置失败：{err}")
            return []
        return [name for name, conf in (configs or {}).items() if str(getattr(conf, "type", "")).lower() == "emby"]

    @staticmethod
    def _load_subscriptions() -> List[Any]:
        """读取 MoviePilot 的全部订阅快照（只读）。"""
        try:
            from app.sdk import queries

            items: List[Any] = []
            for page in range(1, MAX_SUBSCRIPTION_PAGES + 1):
                result = queries.list_subscriptions(page={"page": page, "count": SUBSCRIPTION_PAGE_SIZE})
                items.extend(result.items)
                if not result.has_next:
                    break
            return items
        except Exception as err:  # noqa: BLE001
            logger.warning(f"缺集自动订阅：读取订阅失败：{err}")
            return []

    def _queue_scan(self) -> bool:
        """把扫描交给宿主调度器执行一次。"""
        queued = scheduler_sdk.add_plugin_once_job(
            self.__class__.__name__, SCAN_JOB_ID, self.run_scan, "缺集自动订阅扫描", delay_seconds=3
        )
        if not queued:
            logger.warning("缺集自动订阅：调度器未运行，无法加入扫描任务")
        return bool(queued)

    def _is_running(self) -> bool:
        """判断是否有扫描正在执行。"""
        return self._scan_lock is not None and self._scan_lock.locked()

    def _result_path(self) -> Path:
        return self.get_data_path() / RESULT_FILE

    def _save_result(self, result: dict) -> None:
        """先写临时文件再替换，避免读取到写了一半的结果。"""
        try:
            path = self._result_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError as err:
            logger.warning(f"缺集自动订阅：保存结果失败：{err}")

    def _load_result(self) -> Optional[dict]:
        """读取最近一次扫描结果，文件不存在或损坏时返回 None。"""
        try:
            data = json.loads(self._result_path().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as err:
            logger.warning(f"缺集自动订阅：结果文件无法解析：{err}")
            return None

    def _log(self, level: str, message: str) -> None:
        """写入宿主人日志与插件运行日志文件（页面展示后者）。"""
        line = f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] {level} {message}"
        try:
            if level == "ERROR":
                logger.error(f"缺集自动订阅：{message}")
            elif level == "WARN":
                logger.warning(f"缺集自动订阅：{message}")
            else:
                logger.info(f"缺集自动订阅：{message}")
        except Exception:  # noqa: BLE001
            pass
        try:
            with self._log_lock:
                path = self.get_data_path() / LOG_FILE
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                if len(lines) > MAX_LOG_LINES:
                    path.write_text("\n".join(lines[-MAX_LOG_LINES:]) + "\n", encoding="utf-8")
        except OSError:
            pass

    def _read_logs(self, limit: int) -> List[str]:
        """读取最近若干条运行日志（按时间正序返回）。"""
        try:
            path = self.get_data_path() / LOG_FILE
            if not path.exists():
                return []
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            return [line for line in lines if line.strip()][-limit:]
        except OSError:
            return []
