"""MAL 列表同步订阅与新番订阅页。

结构参考官方仓库的 BangumiColl（Bangumi收藏订阅，作者 Attente），季数匹配为重新实现。
"""
from __future__ import annotations

import copy
import json
import threading
import time
from datetime import date, datetime
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from apscheduler.triggers.cron import CronTrigger
from fastapi import Body, Depends

from app.api.deps import get_current_active_superuser
from app.chain.download import DownloadChain
from app.chain.subscribe import SubscribeChain
from app.chain.tmdb import TmdbChain
from app.schemas.types import ChainEventType, MediaSource, MediaType
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.media import MetaInfo
from app.sdk.network import RequestUtils
from app.sdk.plugin import _PluginBase

from . import core, season as season_lib
from .board import SeasonBoard
from .models import AccountData, ActionResult, ItemState, SeasonData, SeasonItem, SyncResult, SyncRow

DEFAULTS = {
    "enabled": False, "onlyonce": False, "dry_run": True, "notify": True, "username": "", "statuses": [6, 1],
    "cron": "*/30 * * * *", "max_new": 20, "overrides": "", "preview_ids": "",
}
MAPPING_URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-mini.json"
LINKS_URL = "https://raw.githubusercontent.com/bangumi-data/bangumi-data/master/data/items"
MAPPING_TTL = 24 * 3600
RETRY_AFTER = 6 * 3600
MISSING_LIMIT = 3
FINAL = ("subscribed", "exists")
WAITING = ("wait", "unsure", "error")
IN_LIBRARY = "媒体库里已经有了"
LABELS = {
    "subscribed": "已订阅", "exists": "已有，跳过", "preview": "预览：会订阅", "wait": "等 TMDB 更新",
    "unsure": "需要你确认", "skip": "不处理", "error": "出错，会重试",
}


class MalSync(_PluginBase):
    """定时读取 MAL 列表并添加订阅，另提供按 MAL 人气排序的新番订阅页。"""

    plugin_name = "MAL列表同步订阅"
    plugin_desc = "把 MyAnimeList 里想看、在看的动漫自动加到订阅，并提供按 MAL 关注人数排序的中文新番订阅页。"
    plugin_icon = "malsync.png"
    plugin_version = "1.0.0"
    plugin_author = "st666xiao"
    author_url = "https://github.com/st666xiao"
    plugin_config_prefix = "malsync_"
    plugin_order = 31
    auth_level = 1

    def __init__(self) -> None:
        """初始化锁和停止标志。"""
        super().__init__()
        self.config = copy.deepcopy(DEFAULTS)
        self._lock = threading.Lock()  # 同一时间只跑一次同步
        self._items_lock = threading.RLock()  # 保护条目记录的读改写
        self._action_lock = threading.Lock()  # 页面点订阅与自动同步不同时写订阅
        self._stop = threading.Event()
        self._expect: dict[tuple, tuple] = {}
        self._routes: dict[str, bool] = {}
        self._board: Optional[SeasonBoard] = None

    # ---- 插件框架 ----

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """加载配置并按需异步运行一次。"""
        self.stop_service()
        self._stop = threading.Event()
        saved = config or {}
        self.config = {name: copy.deepcopy(saved.get(name, default)) for name, default in DEFAULTS.items()}
        self._board = SeasonBoard(self.get_data_path(), self, self._stop, lambda text: logger.warning(f"MAL同步：{text}"))
        if self.config["onlyonce"]:
            self.config["onlyonce"] = False
            self.update_config(self.config.copy())
            threading.Thread(target=self.sync, kwargs={"force": True}, daemon=True).start()

    def get_state(self) -> bool:
        """返回启用状态。"""
        return bool(self.config["enabled"])

    @staticmethod
    def get_command() -> list[dict]:
        """不提供远程命令。"""
        return []

    def stop_service(self) -> None:
        """请求运行中的任务在下一个条目前停止。"""
        self._stop.set()

    def get_service(self) -> list[dict]:
        """启用且定时表达式有效时注册周期任务。"""
        if not self.config["enabled"]:
            return []
        try:
            trigger = CronTrigger.from_crontab(self.config["cron"])
        except (ValueError, TypeError):
            logger.warning("MAL同步：定时表达式无效，定时任务没有启动")
            return []
        return [{"id": "MalSync", "name": "MAL列表同步订阅", "trigger": trigger, "func": self.sync, "kwargs": {}}]

    @staticmethod
    def get_render_mode() -> tuple[str, str]:
        """使用 Vue 页面。"""
        return "vue", "dist/assets"

    @staticmethod
    def get_sidebar_nav() -> list[dict]:
        """侧栏「订阅」分组里的新番订阅页，仅管理员可见。"""
        return [{"nav_key": "main", "title": "新番订阅", "icon": "mdi-calendar-star", "section": "subscribe", "permission": "admin", "order": 5}]

    def get_form(self) -> tuple[list, dict]:
        """配置界面由 Vue 提供，这里只给默认值。"""
        return [], copy.deepcopy(DEFAULTS)

    def get_page(self) -> list:
        """详情界面由 Vue 提供。"""
        return []

    def get_api(self) -> list[dict]:
        """页面用的接口，都要求超级管理员。"""
        def route(path: str, endpoint: Callable, method: str, model: type, summary: str) -> dict:
            return {"path": path, "endpoint": endpoint, "methods": [method], "summary": summary, "response_model": model,
                    "auth": "bear", "dependencies": [Depends(get_current_active_superuser)]}

        return [
            route("/season", self.api_season, "GET", SeasonData, "季度新番"),
            route("/subscribe", self.api_subscribe, "POST", ActionResult, "订阅整季"),
            route("/forget", self.api_forget, "POST", ActionResult, "取消等待或忘记条目"),
            route("/result", self.api_result, "GET", SyncResult, "同步结果"),
            route("/account", self.api_account, "GET", AccountData, "MAL 账号设置"),
            route("/account", self.api_save_account, "POST", AccountData, "保存 MAL 账号设置"),
        ]

    # ---- 网络 ----

    def _send(self, method: str, url: str, headers: Optional[dict] = None, **kwargs: Any) -> Any:
        """直连和代理都试，记住每个网站哪条路通，下次先走那条。"""
        host = urlsplit(url).hostname or ""
        routes = [False, True] if settings.PROXY else [False]
        if settings.PROXY and host.endswith("bgm.tv"):
            routes = [True]  # Bangumi 在国内直连不通，试了也是白等
        elif self._routes.get(host):
            routes.reverse()
        for proxied in routes:
            client = RequestUtils(proxies=settings.PROXY if proxied else None, verify=True,
                                  headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json", **(headers or {})})
            response = client.request(method.lower(), url, timeout=(8, 25), **kwargs)
            if response is not None:
                self._routes[host] = proxied
                return response
        return None

    def _request(self, method: str, url: str, headers: Optional[dict] = None, **kwargs: Any) -> tuple[int, Any]:
        """发请求，返回状态码和 JSON。"""
        response = self._send(method, url, headers, **kwargs)
        if response is None:
            return 0, None
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None

    def _get_list(self, url: str) -> tuple[int, Any]:
        """读取一页 MAL 列表，页间留一秒。"""
        self._stop.wait(1)
        return self._request("GET", url)

    def html(self, url: str) -> str:
        """读取 MAL 网页。"""
        response = self._send("GET", url, {"Accept": "text/html"})
        if response is None or response.status_code != 200:
            raise core.MalError(f"MAL 页面暂时打不开（HTTP {getattr(response, 'status_code', 0)}）")
        return response.content.decode("utf-8", "replace")

    def anilist(self, mal_ids: list[int]) -> dict[int, core.Info]:
        """批量读取 AniList 信息，限流时退避重试。"""
        code, data = 0, None
        for attempt in range(3):
            code, data = self._request("POST", "https://graphql.anilist.co", json={"query": core.ANILIST_QUERY, "variables": {"ids": mal_ids}})
            if code == 200:
                self._stop.wait(0.7)
                return core.parse_anilist(data)
            if self._stop.wait(5 * (attempt + 1)):
                break
        raise core.MalError(f"AniList 暂时读取失败（HTTP {code}）")

    def _bangumi(self, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        """请求 Bangumi。NAS 的代理到 Bangumi 时好时坏，失败时重试两次。"""
        code, body = 0, None
        for attempt in range(3):
            code, body = self._request(method, f"https://api.bgm.tv/v0/{path}", {"User-Agent": "mp-malsync/1.0"}, **kwargs)
            if code in (200, 400, 404) or self._stop.wait(attempt + 1):
                break
        return code, body

    def bangumi_month(self, year: int, month: int) -> tuple[list[dict], bool]:
        """读取 Bangumi 某个月开播的动画，返回 (条目, 是否读全)；读不全只影响中文名和标签。"""
        result: list[dict] = []
        for page in range(6):
            code, body = self._bangumi("GET", f"subjects?type=2&year={year}&month={month}&sort=date&limit=50&offset={page * 50}")
            if code != 200 or not isinstance(body, dict):
                logger.warning(f"MAL同步：Bangumi {year}-{month} 没读全（HTTP {code}），稍后再补")
                return result, False
            result += body.get("data") or []
            if (page + 1) * 50 >= (body.get("total") or 0) or not body.get("data"):
                break  # 按页数算：Bangumi 一页可能少给几条，多翻一页会报 400
            if self._stop.wait(0.3):
                return result, False
        return result, True

    def bangumi_subject(self, subject_id: int) -> Optional[dict]:
        """读取一个 Bangumi 条目；不存在时返回空。"""
        code, body = self._bangumi("GET", f"subjects/{int(subject_id)}")
        if code not in (200, 404):
            raise core.MalError(f"Bangumi 暂时读取失败（HTTP {code}）")
        return body if code == 200 else None

    def bangumi_search(self, keyword: str) -> list[dict]:
        """按日文名搜索 Bangumi。"""
        code, body = self._bangumi("POST", "search/subjects?limit=5", json={"keyword": keyword, "filter": {"type": [2]}})
        if code != 200:
            raise core.MalError(f"Bangumi 暂时搜索失败（HTTP {code}）")
        return (body or {}).get("data") or []

    def bangumi_links(self, year: int, month: int) -> dict[int, dict]:
        """bangumi-data 整理的 MAL 编号、Bangumi 编号和官方中文名对照；太新的月份可能还没有。"""
        code, rows = self._request("GET", f"{LINKS_URL}/{year}/{month:02d}.json")
        if code != 200 or not isinstance(rows, list):
            if code != 404:
                logger.warning(f"MAL同步：中文名对照表 {year}-{month} 读取失败（HTTP {code}）")
            return {}
        return season_lib.parse_links(rows)

    def _mapping(self) -> dict[str, list]:
        """读取 ID 对照表，每天更新一次；更新失败时继续用旧的。"""
        path = self.get_data_path() / "mapping.json"
        fresh = path.is_file() and time.time() - path.stat().st_mtime < MAPPING_TTL
        if not fresh:
            code, rows = self._request("GET", MAPPING_URL)
            if code == 200 and rows:
                temp = path.with_suffix(f".{threading.get_ident()}.tmp")
                temp.write_text(json.dumps(core.compact_mapping(rows), separators=(",", ":")), encoding="utf-8")
                temp.replace(path)
            elif not path.is_file():
                raise core.MalError(f"ID 对照表下载失败（HTTP {code}）")
            else:
                logger.warning(f"MAL同步：ID 对照表更新失败（HTTP {code}），继续用旧的")
        return json.loads(path.read_text(encoding="utf-8"))

    # ---- MoviePilot 适配 ----

    def resolver(self, mal_ids: list[int]) -> core.Resolver:
        """建立匹配器并预取 AniList 信息。"""
        result = core.Resolver(self._mapping(), self.anilist, self._seasons, self._episodes, self._search)
        result.preload(mal_ids)
        return result

    @staticmethod
    def _seasons(tmdb_id: int) -> list[core.Season]:
        return [core.Season(s.season_number, core.to_date(s.air_date)) for s in TmdbChain().tmdb_seasons(tmdb_id) if s.season_number is not None]

    @staticmethod
    def _episodes(tmdb_id: int, season: int) -> list[tuple[int, Optional[date]]]:
        return [(e.episode_number, core.to_date(e.air_date)) for e in TmdbChain().tmdb_episodes(tmdb_id, season) if e.episode_number]

    def _search(self, title: str, kind: str, year: Optional[int]) -> Optional[tuple[int, Optional[date]]]:
        """按片名在 TMDB 搜索。"""
        meta = MetaInfo(title)
        meta.year = str(year) if year else None
        mtype = MediaType.MOVIE if kind == "movie" else MediaType.TV
        meta.type = mtype
        media = self.chain.recognize_media(meta=meta, mtype=mtype, media_source=MediaSource.TMDB, cache=False)
        if not media or str(media.media_source) != str(MediaSource.TMDB) or not str(media.media_id).isdigit():
            return None
        return int(media.media_id), core.to_date(media.release_date)

    def _media(self, kind: str, tmdb_id: int) -> Any:
        mtype = MediaType.MOVIE if kind == "movie" else MediaType.TV
        return self.chain.recognize_media(mtype=mtype, media_source=MediaSource.TMDB, media_id=str(tmdb_id))

    def media(self, kind: str, tmdb_id: int) -> Optional[dict]:
        """TMDB 的中文名和简介。"""
        media = self._media(kind, tmdb_id)
        return {"title": media.title or "", "overview": media.overview or ""} if media else None

    def _apply(self, decision: core.Decision, episodes: int, dry_run: bool) -> tuple[str, str, str]:
        """执行订阅，返回 (状态, 对应条目, 说明)。"""
        media = self._media(decision.kind, decision.tmdb_id)
        if not media:
            return "error", f"TMDB {decision.tmdb_id}", "TMDB 条目读取失败"
        mtype = MediaType.MOVIE if decision.kind == "movie" else MediaType.TV
        target = f"{media.title} ({media.year})"
        if decision.kind == "tv":
            target += f" 第 {decision.season} 季"
            if decision.start_episode:
                target += f"，从第 {decision.start_episode} 集开始"
        meta = MetaInfo(media.title)
        meta.year, meta.type = media.year, mtype
        if decision.kind == "tv":
            meta.begin_season = decision.season
        exists, _ = DownloadChain().get_no_exists_info(meta=meta, mediainfo=media)
        if exists:
            return "exists", target, IN_LIBRARY
        if any(self._same(sub, decision) for sub in SubscribeChain().subscription_repository.list()):
            return "exists", target, "已经在订阅中"
        if dry_run:
            return "preview", target, decision.reason
        options = {"start_episode": decision.start_episode} if decision.start_episode else {}
        key = (str(decision.tmdb_id), decision.season)
        self._expect[key] = (decision.start_episode, episodes)
        try:
            sid, message = SubscribeChain().add(
                title=media.title, year=media.year, mtype=mtype, media_source=MediaSource.TMDB, media_id=str(decision.tmdb_id),
                season=decision.season, username="MAL同步", message=bool(self.config["notify"]), exist_ok=True, **options,
            )
        finally:
            self._expect.pop(key, None)
        if not sid:
            return "error", target, message or "订阅失败"
        logger.info(f"MAL同步：已订阅 {target}")
        return "subscribed", target, decision.reason

    @staticmethod
    def _key(sub: Any) -> tuple:
        """订阅对应的 (类型, TMDB 编号, 季)。TMDB 的电影和剧集分开编号，编号相同也可能是两部作品。"""
        movie = str(sub.type) == str(MediaType.MOVIE.value)
        return "movie" if movie else "tv", str(sub.media_id), None if movie else sub.season

    @classmethod
    def _same(cls, sub: Any, decision: core.Decision) -> bool:
        """判断现有订阅（不分用户）是否就是同一部电影或同一季。"""
        season = None if decision.kind == "movie" else decision.season
        return str(sub.media_source) == str(MediaSource.TMDB) and cls._key(sub) == (decision.kind, str(decision.tmdb_id), season)

    # ---- 整季订阅 ----

    def _airing_item(self, media_source: Any, media_id: Any, season: Any) -> Optional[dict]:
        """找到对应这一季、MAL 还没完结的条目。"""
        if not self.config["enabled"] or str(media_source) != str(MediaSource.TMDB):
            return None
        for item in (self.get_data("items") or {}).values():
            kind, tmdb_id, number = item.get("tmdb") or (None, None, None)
            if kind == "tv" and str(tmdb_id) == str(media_id) and number == season and item.get("airing") in (1, 3) and not item.get("missing"):
                return item
        return None

    @eventmanager.register(ChainEventType.SubscribeEpisodesRefresh)
    def whole_season(self, event: Event) -> None:
        """按整季补足总集数。TMDB 对新番常常只登记了一两集，MP 会以为整季只有这么多。"""
        data = event.event_data
        plan = self._expect.get((str(data.media_id or getattr(data.mediainfo, "media_id", "")), data.season))
        if not plan:
            item = self._airing_item(data.media_source, data.media_id, data.season)
            if not item:
                return
            plan = (item.get("start"), item.get("episodes") or 0)
        listed = data.current_total_episode or 0
        total = core.whole_total(listed, *plan)
        if total > max(listed, data.total_episode or 0):
            data.updated, data.total_episode, data.source, data.reason = True, total, self.plugin_name, "按 MAL 的整季集数"

    @eventmanager.register(ChainEventType.SubscribeCompletionCheck)
    def keep_airing(self, event: Event) -> None:
        """MAL 还没完结时不让 MP 结束订阅。"""
        data = event.event_data
        sub = getattr(data, "subscribe", None)
        if sub and not data.cancel and self._airing_item(sub.media_source, sub.media_id, sub.season):
            data.cancel, data.source, data.reason = True, self.plugin_name, "MAL 显示还没完结"

    # ---- 条目记录 ----

    def _edit(self, change: Callable[[dict], Any]) -> dict:
        """在锁内修改条目记录并保存，返回修改后的副本。"""
        with self._items_lock:
            items = copy.deepcopy(self.get_data("items") or {})
            change(items)
            self.save_data("items", items)
            return items

    def _process(self, entry: core.Entry, decision: core.Decision, dry_run: bool) -> dict:
        """按匹配结论处理一个条目，返回要保存的记录。"""
        if decision.state == core.OK:
            with self._action_lock:
                state, target, reason = self._apply(decision, entry.episodes, dry_run)
        else:
            state, reason = decision.state, decision.reason
            target = f"TMDB {decision.tmdb_id}" if decision.tmdb_id else ""
        return self._record(entry, decision, state, target, reason)

    @staticmethod
    def _record(entry: core.Entry, decision: core.Decision, state: str, target: str, reason: str) -> dict:
        return {
            "title": entry.title, "type": entry.media_type, "url": entry.url, "state": state, "target": target, "reason": reason,
            "next": time.time() + RETRY_AFTER, "airing": entry.airing, "episodes": entry.episodes, "start": decision.start_episode,
            "tmdb": [decision.kind, decision.tmdb_id, decision.season] if decision.tmdb_id else None,
        }

    # ---- 同步 ----

    def sync(self, force: bool = False) -> None:
        """同步一次。force 为真时忽略重试间隔。"""
        if not self._lock.acquire(blocking=False):
            logger.info("MAL同步：上一次还没跑完，这次跳过")
            return
        try:
            message = self._sync(force, self._stop)
        except core.MalError as error:
            message = str(error)
            logger.warning(f"MAL同步：{message}")
        except Exception as error:
            message = f"运行出错：{type(error).__name__}"
            logger.error(f"MAL同步：{error}", exc_info=True)
        finally:
            self._lock.release()
        self.save_data("last_run", {"time": datetime.now().strftime("%Y-%m-%d %H:%M"), "message": message})
        if self._board and self.config["enabled"]:
            self._board.get(*season_lib.upcoming(date.today()))  # 过期或没读全时在后台更新，打开页面就是现成的

    def _entries(self) -> list[core.Entry]:
        """读取列表；预览模式下可以额外指定 MAL 编号试跑。"""
        preview = [int(x) for x in str(self.config["preview_ids"] or "").replace(",", " ").split() if x.isdigit()]
        if preview and self.config["dry_run"]:
            return [core.Entry(i, str(i), "", url=f"https://myanimelist.net/anime/{i}") for i in preview]
        statuses = self.config["statuses"] or [6]
        return core.fetch_list(self._get_list, core.parse_username(self.config["username"]), statuses)

    def _due(self, old: Optional[dict], force: bool, now: float) -> bool:
        """判断条目这次要不要处理。"""
        if not old:
            return True
        if old.get("dropped"):
            return False
        if old["state"] in FINAL:
            return "start" not in old  # 旧版本没有记录 TMDB 对应关系，补一次
        if old["state"] == "preview" and not self.config["dry_run"]:
            return True
        return force or now >= old.get("next", 0)

    def _merge(self, entries: list[core.Entry]) -> dict:
        """用最新列表更新已有记录。"""
        current = {str(e.mal_id): e for e in entries}

        def change(items: dict) -> None:
            for key in list(items):
                item, entry = items[key], current.get(key)
                if entry:
                    item.pop("missing", None)
                    item.pop("wish", None)
                    item["airing"], item["episodes"] = entry.airing, entry.episodes
                elif not item.get("wish"):
                    # 连续几次都不在列表里才忘掉，避免 MAL 偶尔返回空列表后重复订阅
                    item["missing"] = item.get("missing", 0) + 1
                    if item["missing"] >= MISSING_LIMIT:
                        del items[key]
        return self._edit(change)

    def _wishes(self, items: dict, known: set, now: float) -> list[core.Entry]:
        """在页面上点的、但不在 MAL 列表里的条目；每天更新一次播出状态。"""
        wishes = {key: item for key, item in items.items() if item.get("wish") and key not in known}
        stale = [int(key) for key, item in wishes.items() if item.get("airing") != 2 and now - item.get("checked", 0) > 24 * 3600]
        if stale:
            infos: dict[int, core.Info] = {}
            for index in range(0, len(stale), 50):
                infos.update(self.anilist(stale[index:index + 50]))

            def change(rows: dict) -> None:
                for mal_id in stale:
                    row, info = rows.get(str(mal_id)), infos.get(mal_id)
                    if row and info:
                        row.update(airing=info.airing, episodes=info.episodes, checked=now)
            items.update(self._edit(change))
        return [core.Entry(int(key), items[key]["title"], items[key].get("type") or "TV", url=items[key]["url"],
                           airing=items[key].get("airing") or 0, episodes=items[key].get("episodes") or 0) for key in wishes]

    def _sync(self, force: bool, stop: threading.Event) -> str:
        """核心流程，返回一句总结。"""
        overrides = core.parse_overrides(self.config["overrides"])
        entries = self._entries()
        listed = len(entries)
        items, now = self._merge(entries), time.time()
        entries += self._wishes(items, {str(e.mal_id) for e in entries}, now)

        def changed(entry: core.Entry) -> bool:
            override = overrides.get(entry.mal_id)
            return bool(override) and items.get(str(entry.mal_id), {}).get("override") != repr(override)

        due = [e for e in entries if changed(e) or self._due(items.get(str(e.mal_id)), force, now)]
        added = 0
        if due:
            resolver = self.resolver([e.mal_id for e in due if e.mal_id not in overrides])
            limit = max(1, int(self.config["max_new"] or 1))
            for entry in due:
                if stop.is_set() or added >= limit:
                    break
                override, old = overrides.get(entry.mal_id), items.get(str(entry.mal_id))
                try:
                    decision = override or resolver.resolve(entry)
                    if old and old["state"] in FINAL and not changed(entry):
                        # 只补对应关系，不重新订阅，否则会把用户在 MP 里删掉的加回来
                        record = self._record(entry, decision, old["state"], old["target"], old["reason"])
                    else:
                        record = self._process(entry, decision, self.config["dry_run"])
                except core.MalError:
                    raise
                except Exception as error:
                    logger.error(f"MAL同步：处理 {entry.title} 出错：{error}", exc_info=True)
                    record = self._record(entry, core.Decision("error"), "error", "", f"处理出错：{type(error).__name__}")
                added += record["state"] == "subscribed"
                info = resolver.info(entry.mal_id) if entry.title.isdigit() else None
                if info:
                    record["title"] = info.romaji or info.native or entry.title
                if override:
                    record["override"] = repr(override)

                def change(rows: dict) -> None:
                    before = rows.get(str(entry.mal_id)) or {}
                    if not before.get("dropped"):
                        rows[str(entry.mal_id)] = {**{k: before[k] for k in ("wish", "checked") if k in before}, **record}
                items = self._edit(change)
        keys = {str(e.mal_id) for e in entries}
        counts = {label: sum(items.get(k, {}).get("state") == state for k in keys) for state, label in LABELS.items()}
        summary = "，".join(f"{label} {n}" for label, n in counts.items() if n) or "列表是空的"
        extra = f"，另有页面订阅 {len(entries) - listed} 部" if len(entries) > listed else ""
        message = f"列表共 {listed} 部{extra}：{summary}"
        logger.info(f"MAL同步：{message}")
        return message

    # ---- 页面接口 ----

    @classmethod
    def _live(cls) -> dict[tuple, Any]:
        """MP 当前的订阅，按 TMDB 条目和季索引。"""
        return {cls._key(sub): sub for sub in SubscribeChain().subscription_repository.list() if str(sub.media_source) == str(MediaSource.TMDB)}

    @staticmethod
    def _status(row: dict, record: dict, live: dict) -> ItemState:
        """一部番在页面上的状态。始终以 MP 现有订阅为准。"""
        tmdb, link = row.get("tmdb") or {}, record.get("tmdb")
        if not link and tmdb.get("state") == core.OK:
            link = [tmdb["kind"], tmdb["id"], tmdb.get("season")]
        sub = live.get((link[0], str(link[1]), None if link[0] == "movie" else link[2])) if link else None
        if sub:
            start, total = sub.start_episode or 1, sub.total_episode or 0
            whole = max(total - start + 1, 0)
            return ItemState(
                state="on", sub_id=sub.id, season=sub.season, start=start, episodes_total=whole,
                episodes_have=max(whole - (sub.lack_episode or 0), 0), movie=link[0] == "movie",
                guess=whole == core.DEFAULT_COUR and not (record.get("episodes") or row.get("episodes")),
            )
        if record.get("dropped"):
            return ItemState()
        if record.get("state") in WAITING:
            return ItemState(state="wait", reason=record.get("reason") or "")
        if record.get("state") == "exists" and record.get("reason") == IN_LIBRARY:
            return ItemState(state="have")
        return ItemState()

    def api_season(self, year: int = 0, season: str = "", refresh: bool = False) -> SeasonData:
        """某一季的新番，按 MAL 关注人数排序。"""
        if not year or season not in season_lib.SEASONS:
            year, season = season_lib.upcoming(date.today())
        try:
            data = self._board.get(year, season, refresh)
        except ValueError as error:
            return SeasonData(error=str(error))
        items, live = self.get_data("items") or {}, self._live()
        rows = []
        for row in data["items"]:
            state = self._status(row, items.get(str(row["mal_id"])) or {}, live)
            rows.append(SeasonItem(
                **state.model_dump(), mal_id=row["mal_id"], title=row["title"], name=row["name"], native=row.get("native") or "",
                section=row.get("section") or "", members=row.get("members") or 0, score=row.get("score") or 0, date=row.get("date") or "",
                episodes=row.get("episodes") or 0, image=row.get("image") or "", studios=row.get("studios") or [], source=row.get("source") or "",
                plot="" if row.get("plot_from") == "MAL" else row.get("plot") or "",  # 英文简介不显示
                tags=season_lib.merge_tags(row.get("bgm_tags") or [], row.get("tags") or []),
            ))
        return SeasonData(year=year, season=season, busy=data["busy"], message=data["message"], items=rows)

    def api_subscribe(self, mal_id: int = Body(..., embed=True)) -> ActionResult:
        """在页面上点订阅：订整季；TMDB 还没有的先记下，之后自动补。"""
        row = self._board.find(mal_id)
        if not row:
            return ActionResult(error="没找到这部番，请刷新页面")
        kind = {"剧场版": "Movie", "OVA": "OVA", "特别篇": "Special"}.get(row["section"], "TV")
        entry = core.Entry(mal_id, row["title"], kind, url=f"https://myanimelist.net/anime/{mal_id}",
                           airing=row.get("airing") or 0, episodes=row.get("episodes") or 0)
        try:
            tmdb = row.get("tmdb") or {}
            override = core.parse_overrides(self.config["overrides"]).get(mal_id)
            if override:
                decision = override
            elif tmdb.get("state") == core.OK:
                decision = core.Decision(core.OK, tmdb["kind"], tmdb["id"], tmdb.get("season"), tmdb.get("start"), tmdb.get("reason") or "")
            else:
                decision = self.resolver([mal_id]).resolve(entry)
            if decision.state == core.SKIP:
                return ActionResult(error=decision.reason)
            record = self._process(entry, decision, False)
        except core.MalError as error:
            return ActionResult(error=str(error))
        except Exception as error:
            logger.error(f"MAL同步：订阅 {row['title']} 出错：{error}", exc_info=True)
            return ActionResult(error=f"订阅出错：{type(error).__name__}")

        def change(items: dict) -> None:
            before = items.get(str(mal_id))
            wish = {"wish": True, "checked": time.time()} if not before or before.get("wish") else {}
            items[str(mal_id)] = {**wish, **record}
        items = self._edit(change)
        name = row["name"]
        text = {"subscribed": f"已订阅《{name}》整季", "exists": f"《{name}》{record['reason']}", "error": f"《{name}》暂时没订上：{record['reason']}，会自动重试"}
        return ActionResult(message=text.get(record["state"], f"已记下《{name}》，TMDB 收录后自动订阅"),
                            item=self._status(row, items[str(mal_id)], self._live()))

    def api_forget(self, mal_id: int = Body(..., embed=True)) -> ActionResult:
        """取消等待，或在 MP 里取消订阅后忘掉这部番；不改动 MAL 列表。"""
        def change(items: dict) -> None:
            item = items.get(str(mal_id))
            if item and item.get("wish"):
                del items[str(mal_id)]
            elif item:
                item["dropped"] = True
        self._edit(change)
        return ActionResult(message="已取消", item=ItemState())

    def api_result(self) -> SyncResult:
        """最近一次同步的结果。"""
        order = ("error", "unsure", "wait", "preview", "subscribed", "exists", "skip")
        rows = [SyncRow(title=x["title"], url=x["url"], state=x["state"], label="你已取消" if x.get("dropped") else LABELS.get(x["state"], x["state"]),
                        target=x.get("target") or "", reason=x.get("reason") or "")
                for x in (self.get_data("items") or {}).values() if not x.get("missing")]
        rows.sort(key=lambda row: (order.index(row.state) if row.state in order else len(order), row.title))
        last = self.get_data("last_run") or {}
        return SyncResult(time=last.get("time") or "", message=last.get("message") or "", items=rows)

    def api_account(self) -> AccountData:
        """当前的 MAL 用户名。"""
        return AccountData(username=self.config["username"])

    def api_save_account(self, username: str = Body(..., embed=True)) -> AccountData:
        """保存 MAL 用户名，并同步一次。"""
        try:
            name = core.parse_username(username)
        except core.MalError as error:
            return AccountData(error=str(error))
        self.config["username"] = name
        self.update_config(self.config.copy())
        if self.config["enabled"]:
            threading.Thread(target=self.sync, daemon=True).start()
        return AccountData(username=name, message="已保存，正在同步一次" if self.config["enabled"] else "已保存，自动同步还没启用")
