"""MAL 列表读取与 TMDB 季数匹配。纯逻辑，不依赖 MoviePilot，网络访问全部由调用方注入。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Iterable, Optional

PAGE_SIZE = 300
MAX_PAGES = 100  # 每个状态最多读 3 万部
SEASON_TOLERANCE = 10  # 季首播日允许的误差（天），容纳先行放送和深夜档跨日
EPISODE_TOLERANCE = 3  # 分割放送按单集对日期，周更间隔 7 天，不能放得更宽
MAPPED_TOLERANCE = 60  # 对照表已给出季数时，日期只用来排除明显错误
MAX_ANCESTORS = 8
DEFAULT_COUR = 12  # 集数没公布时先按一季 12 集订阅
AIRING = {"RELEASING": 1, "FINISHED": 2, "NOT_YET_RELEASED": 3}

OK, WAIT, UNSURE, SKIP = "ok", "wait", "unsure", "skip"

ANILIST_QUERY = (
    "query($ids:[Int]){Page(perPage:50){media(idMal_in:$ids,type:ANIME){"
    "idMal format status episodes title{native romaji english} startDate{year month day}"
    " relations{edges{relationType(version:2) node{idMal type format}}}}}}"
)


class MalError(Exception):
    """可以直接给用户看的错误。"""


@dataclass
class Entry:
    """MAL 列表里的一个条目。"""

    mal_id: int
    title: str
    media_type: str = "TV"
    status: int = 6
    url: str = ""
    airing: int = 0  # MAL 播出状态：1 连载中，2 已完结，3 未开播
    episodes: int = 0  # 0 表示没公布


@dataclass
class Info:
    """AniList 提供的补充信息。"""

    native: str = ""
    romaji: str = ""
    english: str = ""
    start: Optional[date] = None
    year: Optional[int] = None
    month: Optional[int] = None
    format: str = ""
    airing: int = 0
    episodes: int = 0
    prequels: list[int] = field(default_factory=list)


@dataclass
class Season:
    number: int
    air_date: Optional[date]


@dataclass
class Decision:
    """匹配结论；只有 state 为 ok 时才允许订阅。"""

    state: str
    kind: str = "tv"
    tmdb_id: Optional[int] = None
    season: Optional[int] = None
    start_episode: Optional[int] = None
    reason: str = ""


def parse_username(raw: str) -> str:
    """接受用户名，或粘贴的 MAL 个人页、列表页地址。"""
    text = (raw or "").strip()
    found = re.search(r"myanimelist\.net/(?:profile|animelist)/([^/?#\s]+)", text, re.I)
    name = found.group(1) if found else text
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,20}", name):
        raise MalError("MAL 用户名格式不对，只填用户名或个人页地址")
    return name


def to_date(value: Any) -> Optional[date]:
    """解析 YYYY-MM-DD，无效时返回 None。"""
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def fetch_list(get: Callable[[str], tuple[int, Any]], username: str, statuses: Iterable[int]) -> list[Entry]:
    """读取公开列表。get(url) 返回 (HTTP 状态码, JSON 或 None)。任何一页失败都整体失败，避免把半份列表当成全部。"""
    entries: dict[int, Entry] = {}
    for status in statuses:
        for page in range(MAX_PAGES):
            url = f"https://myanimelist.net/animelist/{username}/load.json?status={int(status)}&offset={page * PAGE_SIZE}"
            code, rows = get(url)
            if code in (400, 403, 404):
                raise MalError("读不到这个 MAL 列表：用户名不对，或列表没有设为公开")
            if code != 200 or not isinstance(rows, list):
                raise MalError(f"MAL 暂时读取失败（HTTP {code}）")
            for row in rows:
                mal_id = int(row["anime_id"])
                entries[mal_id] = Entry(
                    mal_id=mal_id,
                    title=str(row.get("anime_title") or mal_id),
                    media_type=str(row.get("anime_media_type_string") or ""),
                    status=int(row.get("status") or status),
                    url=f"https://myanimelist.net/anime/{mal_id}",
                    airing=int(row.get("anime_airing_status") or 0),
                    episodes=int(row.get("anime_num_episodes") or 0),
                )
            if len(rows) < PAGE_SIZE:
                break
        else:
            raise MalError(f"MAL 列表太长，一个状态超过 {MAX_PAGES * PAGE_SIZE} 部，没有读完")
    return list(entries.values())


def whole_total(listed: int, start: Optional[int], episodes: int) -> int:
    """整季应有的总集数。TMDB 常常只登记已公布的几集，这里按 MAL 的集数补足；MAL 也没公布时先按一季算。"""
    before = (start or 1) - 1
    if episodes:
        return max(listed, before + episodes)
    return max(listed, before + DEFAULT_COUR) if listed - before < DEFAULT_COUR // 2 else listed


def parse_anilist(payload: Any) -> dict[int, Info]:
    """把 AniList 响应转成 {MAL ID: Info}。"""
    media = (((payload or {}).get("data") or {}).get("Page") or {}).get("media")
    if not isinstance(media, list):
        raise MalError("AniList 返回的内容不对")
    result: dict[int, Info] = {}
    for item in media:
        if not item.get("idMal"):
            continue
        title, day = item.get("title") or {}, item.get("startDate") or {}
        start = None
        if day.get("year") and day.get("month") and day.get("day"):
            start = to_date(f"{day['year']:04d}-{day['month']:02d}-{day['day']:02d}")
        prequels = [
            edge["node"]["idMal"]
            for wanted in ("PREQUEL", "PARENT")
            for edge in ((item.get("relations") or {}).get("edges") or [])
            if edge.get("relationType") == wanted
            and (edge.get("node") or {}).get("type") == "ANIME"
            and (edge.get("node") or {}).get("idMal")
        ]
        result[int(item["idMal"])] = Info(
            native=title.get("native") or "", romaji=title.get("romaji") or "", english=title.get("english") or "",
            start=start, year=day.get("year"), month=day.get("month"),
            format=item.get("format") or "", prequels=prequels,
            airing=AIRING.get(item.get("status") or "", 0), episodes=int(item.get("episodes") or 0),
        )
    return result


def _first_int(value: Any) -> Optional[int]:
    if isinstance(value, list):
        value = value[0] if value else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def compact_mapping(rows: Any) -> dict[str, list]:
    """把 Fribb/anime-lists 压缩成 {MAL ID: [类型, TMDB ID, TMDB 季]}。"""
    if not isinstance(rows, list):
        raise MalError("ID 对照表格式不对")
    result: dict[str, list] = {}
    for row in rows:
        tmdb = row.get("themoviedb_id")
        if not isinstance(tmdb, dict):
            continue
        kind = "tv" if tmdb.get("tv") else "movie" if tmdb.get("movie") else None
        tmdb_id = _first_int(tmdb.get(kind)) if kind else None
        if not tmdb_id:
            continue
        season = row.get("season")
        season = _first_int(season.get("tmdb")) if isinstance(season, dict) else None
        ids = row.get("mal_id")
        for mal_id in ids if isinstance(ids, list) else [ids]:
            if mal_id:
                result[str(mal_id)] = [kind, tmdb_id, season]
    return result


def parse_overrides(text: str) -> dict[int, Decision]:
    """解析手动指定，每行：MAL_ID=TMDB_ID:S季[:E起始集]、MAL_ID=movie:TMDB_ID 或 MAL_ID=skip。"""
    result: dict[int, Decision] = {}
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip().replace(" ", "")
        if not line:
            continue
        tv = re.fullmatch(r"(\d+)=(\d+):S(\d+)(?::E(\d+))?", line, re.I)
        movie = re.fullmatch(r"(\d+)=movie:(\d+)", line, re.I)
        skip = re.fullmatch(r"(\d+)=skip", line, re.I)
        if tv:
            result[int(tv[1])] = Decision(OK, "tv", int(tv[2]), int(tv[3]), int(tv[4]) if tv[4] else None, "手动指定")
        elif movie:
            result[int(movie[1])] = Decision(OK, "movie", int(movie[2]), reason="手动指定")
        elif skip:
            result[int(skip[1])] = Decision(SKIP, reason="手动忽略")
        else:
            raise MalError(f"手动指定这一行看不懂：{line}")
    return result


def match_season(
    info: Info, seasons: list[Season], episodes: Callable[[int], list[tuple[int, Optional[date]]]], split: bool,
) -> Optional[tuple[int, Optional[int]]]:
    """按首播日找季，返回 (季, 起始集)。split 为真时允许匹配到某季中途（分割放送或 TMDB 合并季）。"""
    regular = [s for s in seasons if s.number > 0 and s.air_date]
    if not info.start:
        if info.year and info.month:
            same = [s for s in regular if (s.air_date.year, s.air_date.month) == (info.year, info.month)]
            if len(same) == 1:
                return same[0].number, None
        return None
    near = [s for s in regular if abs((s.air_date - info.start).days) <= SEASON_TOLERANCE]
    if near:
        return min(near, key=lambda s: abs((s.air_date - info.start).days)).number, None
    if not split:
        return None
    earlier = sorted((s for s in regular if s.air_date < info.start), key=lambda s: s.air_date, reverse=True)
    if not earlier:
        return None
    number = earlier[0].number
    hits = [
        (abs((aired - info.start).days), episode)
        for episode, aired in episodes(number)
        if aired and episode > 1 and abs((aired - info.start).days) <= EPISODE_TOLERANCE
    ]
    return (number, min(hits)[1]) if hits else None


class Resolver:
    """把 MAL 条目对应到 TMDB。"""

    def __init__(
        self,
        mapping: dict[str, list],
        anilist: Callable[[list[int]], dict[int, Info]],
        seasons: Callable[[int], list[Season]],
        episodes: Callable[[int, int], list[tuple[int, Optional[date]]]],
        search: Callable[[str, str, Optional[int]], Optional[tuple[int, Optional[date]]]],
    ) -> None:
        self.mapping, self._anilist = mapping, anilist
        self._seasons, self._episodes, self._search = seasons, episodes, search
        self._infos: dict[int, Info] = {}

    def preload(self, mal_ids: list[int]) -> None:
        """分批取回 AniList 信息。"""
        missing = [i for i in dict.fromkeys(mal_ids) if i not in self._infos]
        for index in range(0, len(missing), 50):
            self._infos.update(self._anilist(missing[index:index + 50]))

    def info(self, mal_id: int) -> Optional[Info]:
        """返回单个条目的补充信息。"""
        if mal_id not in self._infos:
            self.preload([mal_id])
        return self._infos.get(mal_id)

    def _ancestor_tv(self, info: Info) -> Optional[int]:
        """沿前作关系找到第一个有 TMDB 剧集 ID 的条目。"""
        queue, seen = list(info.prequels), set()
        while queue and len(seen) < MAX_ANCESTORS:
            mal_id = queue.pop(0)
            if mal_id in seen:
                continue
            seen.add(mal_id)
            mapped = self.mapping.get(str(mal_id))
            if mapped and mapped[0] == "tv":
                return mapped[1]
            older = self.info(mal_id)
            if older:
                queue.extend(older.prequels)
        return None

    def resolve(self, entry: Entry) -> Decision:
        """给出匹配结论，没有把握时返回 wait 或 unsure。"""
        media_type = entry.media_type.lower()
        if media_type not in ("tv", "ona", "movie", ""):
            return Decision(SKIP, reason="特别篇和 OVA 在 TMDB 上不单独成季，没法整季订阅，要看的话请在 MP 里手动搜索")
        info = self.info(entry.mal_id) or Info()
        mapped = self.mapping.get(str(entry.mal_id))
        if media_type == "movie" or (not media_type and info.format == "MOVIE"):
            return self._movie(entry, info, mapped)
        return self._tv(entry, info, mapped)

    def _movie(self, entry: Entry, info: Info, mapped: Optional[list]) -> Decision:
        if mapped and mapped[0] == "movie":
            return Decision(OK, "movie", mapped[1], reason="ID 对照表")
        found = self._search(info.native or entry.title, "movie", info.year)
        if found and found[1] and info.year and found[1].year == info.year:
            return Decision(OK, "movie", found[0], reason="片名和年份一致")
        return Decision(UNSURE, "movie", found[0] if found else None, reason="没找到能确认的 TMDB 电影")

    def _tv(self, entry: Entry, info: Info, mapped: Optional[list]) -> Decision:
        sequel = bool(info.prequels)
        if mapped and mapped[0] == "tv":
            return self._mapped_tv(info, mapped[1], mapped[2], sequel)
        tmdb_id = self._ancestor_tv(info) if sequel else None
        if tmdb_id:
            hit = match_season(info, self._seasons(tmdb_id), lambda n: self._episodes(tmdb_id, n), True)
            if hit:
                return Decision(OK, "tv", tmdb_id, hit[0], hit[1], "前作对应 + 播出日期一致")
            return Decision(WAIT, "tv", tmdb_id, reason="TMDB 上还没有这一季的播出日期")
        found = self._search(info.native or entry.title, "tv", None if sequel else info.year)
        if not found:
            return Decision(WAIT, reason="TMDB 上还搜不到")
        tmdb_id = found[0]
        hit = match_season(info, self._seasons(tmdb_id), lambda n: self._episodes(tmdb_id, n), sequel)
        if hit:
            return Decision(OK, "tv", tmdb_id, hit[0], hit[1], "片名 + 播出日期一致")
        return Decision(UNSURE, "tv", tmdb_id, reason="搜到同名条目，但播出日期对不上")

    def _mapped_tv(self, info: Info, tmdb_id: int, season: Optional[int], sequel: bool) -> Decision:
        seasons = self._seasons(tmdb_id)
        hit = match_season(info, seasons, lambda n: self._episodes(tmdb_id, n), sequel)
        if hit:
            return Decision(OK, "tv", tmdb_id, hit[0], hit[1], "ID 对照表 + 播出日期一致")
        regular = {s.number: s for s in seasons if s.number > 0}
        if season is None and not sequel and len(regular) == 1:
            season = next(iter(regular))
        target = regular.get(season) if season else None
        if not target:
            return Decision(WAIT, "tv", tmdb_id, reason="TMDB 上还没有这一季")
        if target.air_date and info.start and abs((target.air_date - info.start).days) > MAPPED_TOLERANCE:
            return Decision(UNSURE, "tv", tmdb_id, season, reason=f"对照表说是第 {season} 季，但播出日期差太多")
        return Decision(OK, "tv", tmdb_id, season, reason="ID 对照表")
