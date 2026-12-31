"""季度页面数据：先给出 MAL 列表，再在后台补中文名、标签和 TMDB 信息，并缓存到磁盘。"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import core, season as season_lib

FRESH = 6 * 3600
OK_TTL = 7 * 24 * 3600
RETRY_TTL = 24 * 3600
SEARCH_LIMIT = 40
PARTIAL_TTL = 1500  # 略短于默认的半小时同步间隔，保证下一次同步就能补


class SeasonBoard:
    """按季度缓存列表。source 负责联网和读取 MP。"""

    def __init__(self, folder: Path, source: Any, stop: threading.Event, warn: Callable[[str], None]) -> None:
        self._folder, self._source, self._stop, self._warn = folder, source, stop, warn
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {}
        self._workers: dict[str, threading.Thread] = {}

    def _path(self, key: str) -> Path:
        return self._folder / f"season-{key}.json"

    def _read(self, key: str) -> dict:
        if key not in self._data:
            try:
                self._data[key] = json.loads(self._path(key).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._data[key] = {"time": 0, "items": [], "message": ""}
        return self._data[key]

    def _write(self, key: str) -> None:
        with self._lock:
            text = json.dumps(self._data[key], ensure_ascii=False)
        temp = self._path(key).with_suffix(".tmp")
        temp.write_text(text, encoding="utf-8")
        temp.replace(self._path(key))

    def get(self, year: int, season: str, force: bool = False) -> dict:
        """返回当前已有的数据；没有或过期时启动后台更新。"""
        season_lib.page_url(year, season)
        key = f"{int(year)}-{season}"
        with self._lock:
            data = self._read(key)
            worker = self._workers.get(key)
            busy = bool(worker and worker.is_alive())
            # 失败后隔一分钟再试，避免页面轮询时反复请求
            cooling = time.time() - data.get("tried", 0) < 60
            if not busy and (force or (time.time() - data["time"] > FRESH and not cooling)):
                data["tried"] = time.time()
                worker = threading.Thread(target=self._build, args=(key, int(year), season), daemon=True)
                self._workers[key] = worker
                worker.start()
                busy = True
            return {"busy": busy, "time": data["time"], "message": data.get("message") or "", "items": [dict(item) for item in data["items"]]}

    def find(self, mal_id: int) -> Optional[dict]:
        """在已缓存的季度里找一个条目。"""
        with self._lock:
            for data in self._data.values():
                for item in data["items"]:
                    if item["mal_id"] == mal_id:
                        return dict(item)
        return None

    def _build(self, key: str, year: int, season: str) -> None:
        message, done = "", 0.0
        try:
            links = self._load(key, year, season)
            self._titles(key)
            complete = self._tags(key, year, season, links) and self._details(key)
            if not self._stop.is_set():
                # Bangumi 没读全就半小时后再补，否则按正常间隔更新
                done = time.time() - (0 if complete else FRESH - PARTIAL_TTL)
        except core.MalError as error:
            message = str(error)
        except Exception as error:
            message = f"更新出错：{type(error).__name__}"
            self._warn(f"更新 {key} 出错：{error}")
        with self._lock:
            self._data[key].update(message=message, **({"time": done} if done else {}))
        self._write(key)

    def _load(self, key: str, year: int, season: str) -> dict[int, dict]:
        """第一步：MAL 页面出来就能看，再补日文名和中文名。返回 MAL 到 Bangumi 的对照。"""
        items = [item for item in season_lib.parse_season(self._source.html(season_lib.page_url(year, season))) if not item["adult"]]
        if not items:
            raise core.MalError("MAL 这一季还没有内容，或页面改版了")
        with self._lock:
            old = {item["mal_id"]: item for item in self._data[key]["items"]}
        for item in items:
            before = old.get(item["mal_id"], {})
            item.update({name: before.get(name) for name in ("bangumi", "tmdb")}, searched=before.get("searched", 0),
                        airing=before.get("airing", 0), sequel=before.get("sequel", False))
        self._show(key, [self._named(item, old.get(item["mal_id"], {}).get("native") or "") for item in items])

        infos: dict[int, core.Info] = {}
        ids = [item["mal_id"] for item in items]
        try:
            for index in range(0, len(ids), 50):
                infos.update(self._source.anilist(ids[index:index + 50]))
        except core.MalError as error:
            self._warn(str(error))
        months = season_lib.months(year, season)
        links: dict[int, dict] = {}
        for month in months:
            links.update(self._source.bangumi_links(*month))
        natives = {}
        for item in items:
            info = infos.get(item["mal_id"]) or core.Info()
            natives[item["mal_id"]] = info.native or old.get(item["mal_id"], {}).get("native") or ""
            item["episodes"] = item["episodes"] or info.episodes
            item["airing"], item["sequel"] = info.airing or item["airing"], bool(info.prequels) or item["sequel"]
            item["bangumi"] = item["bangumi"] or links.get(item["mal_id"])
        self._show(key, [self._named(item, natives[item["mal_id"]]) for item in items])
        return links

    @staticmethod
    def _full(subject: dict, link: dict) -> dict:
        """整理 Bangumi 条目；自己没有中文名时用对照表里的官方译名。"""
        result = season_lib.slim(subject)
        result["name_cn"] = result["name_cn"] or link.get("name_cn") or ""
        return result

    def _show(self, key: str, items: list[dict]) -> None:
        with self._lock:
            self._data[key]["items"] = items
        self._write(key)

    @staticmethod
    def _named(item: dict, native: str) -> dict:
        """按已有的 TMDB、Bangumi 信息生成显示用的名字、简介和标签。"""
        tmdb = item.get("tmdb") or {}
        numbered = season_lib.season_number(item["title"], native)
        usable = tmdb if tmdb.get("state") == core.OK or (tmdb.get("state") == core.WAIT and numbered) else None
        return season_lib.localize(item, native, usable, item.get("bangumi"), item.get("sequel", False))

    def _each(self, key: str, work: Callable[[dict], bool]) -> None:
        """逐部处理，热门的在前；work 返回是否有变化，有变化就更新到页面。"""
        with self._lock:
            items = [dict(item) for item in self._data[key]["items"]]
        dirty = 0
        for item in items:
            if self._stop.is_set():
                break
            if not work(item):
                continue
            fresh = self._named(item, item["native"])
            with self._lock:
                rows = self._data[key]["items"]
                for index, row in enumerate(rows):
                    if row["mal_id"] == item["mal_id"]:
                        rows[index] = fresh
            dirty += 1
            if dirty % 15 == 0:
                self._write(key)
        self._write(key)

    def _titles(self, key: str) -> None:
        """第二步：对应 TMDB，拿中文名、简介和可订阅的季。"""
        now, box = time.time(), {}

        def work(item: dict) -> bool:
            tmdb = item.get("tmdb") or {}
            ttl = OK_TTL if tmdb.get("state") == core.OK and tmdb.get("overview") else RETRY_TTL
            if now - tmdb.get("at", 0) <= ttl:
                return False
            if "resolver" not in box:
                with self._lock:
                    ids = [row["mal_id"] for row in self._data[key]["items"]]
                box["resolver"] = self._source.resolver(ids)
            item["tmdb"] = {**self._resolve(box["resolver"], item), "at": now}
            return True

        self._each(key, work)

    def _tags(self, key: str, year: int, season: str, links: dict[int, dict]) -> bool:
        """第三步：按月读 Bangumi 的标签和简介，读到一个月就更新一次。返回是否读全。"""
        first, *rest = season_lib.months(year, season)
        for month in [rest[0], first, *rest[1:]]:
            subjects, whole = self._source.bangumi_month(*month)
            by_id = {subject.get("id"): subject for subject in subjects}

            def work(item: dict) -> bool:
                link = links.get(item["mal_id"]) or {}
                subject = by_id.get(link.get("id")) or season_lib.match_bangumi(item["native"], item["date"], subjects)
                if subject:
                    item["bangumi"] = self._full(subject, link)
                return bool(subject)

            self._each(key, work)
            if not whole:
                return False  # 网络不通时不再逐月硬试，留到下次
        return True

    def _details(self, key: str) -> bool:
        """第四步：月份列表里没有的，单独查 Bangumi。返回是否都查到了结果。"""
        now, state = time.time(), {"failed": 0, "searches": 0}

        def work(item: dict) -> bool:
            known = item.get("bangumi") or {}
            if known.get("tags") or state["failed"] >= 3 or now - item.get("searched", 0) <= RETRY_TTL:
                return False
            try:
                if known.get("id"):
                    subject = self._source.bangumi_subject(known["id"])
                elif item["native"] and state["searches"] < SEARCH_LIMIT:
                    state["searches"] += 1
                    keyword = re.sub(r"[!！?？~～★☆]+", " ", item["native"]).strip()
                    subject = season_lib.match_bangumi(item["native"], item["date"], self._source.bangumi_search(keyword))
                else:
                    return False
            except core.MalError:
                state["failed"] += 1
                return False
            item["searched"] = now
            if subject:
                item["bangumi"] = self._full(subject, known)
            return True

        self._each(key, work)
        return not state["failed"]

    def _resolve(self, resolver: core.Resolver, item: dict) -> dict:
        kind = {"剧场版": "Movie", "OVA": "OVA", "特别篇": "Special"}.get(item["section"], "TV")
        try:
            decision = resolver.resolve(core.Entry(item["mal_id"], item["title"], kind))
            media = self._source.media(decision.kind, decision.tmdb_id) if decision.tmdb_id else None
        except Exception as error:
            self._warn(f"对应 {item['title']} 出错：{error}")
            return {"state": "error"}
        return {"state": decision.state, "kind": decision.kind, "id": decision.tmdb_id, "season": decision.season,
                "start": decision.start_episode, "reason": decision.reason, **(media or {})}
