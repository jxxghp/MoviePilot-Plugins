"""按字段合并 Emby、TMDB 和公开网页资料。"""

import collections
import datetime as dt
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.sdk.utilities import convert

from . import movies, review
from . import sources as src
from .catalog import Catalog

FIELDS = ("title", "plot", "image", "date")
TAGS = {"title": "title", "plot": "plot", "date": "aired"}
LABELS = {"title": "标题", "plot": "简介", "image": "剧照", "date": "上映日期"}


def date(value):
    try:
        return dt.date.fromisoformat((value or "")[:10]).isoformat()
    except ValueError, TypeError:
        return ""


def official(item, season, key, language="zh-CN"):
    """凭据只随固定域名的请求头或参数发送，禁止跳转。"""
    ident = str((item.get("ProviderIds") or {}).get("Tmdb", ""))
    if not key or not re.fullmatch("[0-9]+", ident):
        return {}
    endpoint = (
        f"movie/{ident}" if season is None else f"tv/{ident}/season/{int(season)}"
    )
    with src.external_get(
        "https://api.themoviedb.org/3/" + endpoint,
        params={"api_key": key, "language": language},
        timeout=(4, 10),
    ) as r:
        if 300 <= r.status_code < 400:
            return {}
        if r.status_code != 200:
            raise ValueError("HTTP " + str(r.status_code))
        data = r.json()
    if season is None:
        if str(data.get("id")) != ident:
            return {}
        return {
            0: (
                data.get("title") or "",
                data.get("overview") or "",
                "",
                date(data.get("release_date")),
                ident,
            )
        }
    if data.get("season_number") != season:
        return {}
    result = {}
    for row in data.get("episodes", []):
        if row.get("season_number") != season or not row.get("episode_number"):
            continue
        if str(row.get("show_id")) != ident or row["episode_number"] in result:
            return {}
        still = row.get("still_path") or ""
        url = (
            "https://image.tmdb.org/t/p/w780" + still
            if re.fullmatch("/[a-zA-Z0-9_-]+[.]jpg", still)
            else ""
        )
        result[row["episode_number"]] = (
            row.get("name") or "",
            row.get("overview") or "",
            url,
            date(row.get("air_date")),
            str(row.get("id", "")),
            row.get("runtime") if isinstance(row.get("runtime"), int) else None,
        )
    return result


def local_values(item, missing):
    """已有资料不经外站改写，分集占位标题除外。"""
    values = {}
    title = (item.get("Name") or "").strip()
    if (
        "title" in missing
        and title
        and title != Path(item["Path"]).stem
        and (item["Type"] == "Movie" or not src.generic(title))
    ):
        values["title"] = title
    if "plot" in missing and (item.get("Overview") or "").strip():
        values["plot"] = item["Overview"].strip()
    if "date" in missing and date(item.get("PremiereDate")):
        values["date"] = date(item["PremiereDate"])
    return values


class Season:
    """同季资料只取一次。备用来源按实际可用字段决定是否请求。"""

    def __init__(self, show, season, key, workers=2):
        self.show, self.season, self.key, self.workers = show, season, key, workers
        self.catalog = Catalog()
        self.reason = ""
        self.source_error = ""
        self.rows = {}
        self.plots = {}
        self.guide = None

    def add(self, name, rows):
        if name in ("TMDB 繁中", "TMDB 港澳"):
            rows = {
                index: (
                    convert(row[0] or "", "zh-hans"),
                    convert(row[1] or "", "zh-hans"),
                    *row[2:],
                )
                for index, row in rows.items()
            }
        self.rows[name] = rows
        self.plots[name] = collections.Counter(
            row[1].strip() for row in rows.values() if row[1]
        )

    def resolve(self, item, missing):
        self.reason = ""
        before = len(self.catalog.events)
        sid = str((self.show.get("ProviderIds") or {}).get("Tmdb", ""))
        cache_key = (
            (
                "series-runtime-v2",
                sid,
                self.season,
                self.show.get("Name"),
                self.show.get("ProductionYear"),
            )
            if sid.isdigit()
            else None
        )
        fallback = "_episode_hint" in item
        if fallback:
            item.pop("_verified_series", None)
            if not self.key or not re.fullmatch("[1-9][0-9]*", sid):
                self.reason = "缺少剧集编号或 TMDB 密钥，不能核对分集"
                return {}, {}
            if "TMDB API" not in self.rows:
                self.add(
                    "TMDB API",
                    self.catalog.get(
                        "TMDB API",
                        cache_key,
                        official,
                        self.show,
                        self.season,
                        self.key,
                        "zh-CN",
                    ),
                )
            if self.rows["TMDB API"]:
                self.reason = review.compare(item, self.rows["TMDB API"])
                if self.reason:
                    return {}, {}
            match = self.rows["TMDB API"].get(item["IndexNumber"])
            if (
                not match
                or len(match) < 5
                or not re.fullmatch("[1-9][0-9]*", str(match[4]))
            ):
                self.reason = "TMDB 无对应季集，未写入"
                return {}, {}
            if item["_episode_hint"] and item["_episode_hint"] != str(match[4]):
                self.reason = "分集编号不符"
                return {}, {}
            item["_verified_series"] = self.show.get("_original", sid)
            expected = str(match[4])
        else:
            expected = str((item.get("ProviderIds") or {}).get("Tmdb"))
        values = {} if "_original" in self.show else local_values(item, missing)
        labels = dict.fromkeys(values, "Emby")
        todo = missing - set(values)
        n = item["IndexNumber"]

        tried = set()

        def take(name, row):
            if not row:
                return
            title, plot, img = row[:3]
            if len(row) > 3 and "date" in todo and row[3]:
                values["date"] = row[3]
            if (
                "title" in todo
                and not src.generic(title)
                and len(title) < 80
                and re.search("[一-鿿]", title)
            ):
                values["title"] = title.strip()
            if (
                "plot" in todo
                and src.useful(plot)
                and self.plots.get(name, {}).get(plot.strip(), 0) <= 1
            ):
                values["plot"] = plot.strip()
            if "image" in todo and img:
                for url in src.pictures(img):
                    if url in tried:
                        continue
                    tried.add(url)
                    before_errors = len(self.catalog.events)
                    picture = self.catalog.get(name + "剧照", None, src.picture, url)
                    if picture:
                        values["image"] = picture
                        break
                    if self.catalog.events[before_errors:] and self.catalog.events[
                        -1
                    ] in ("来源限流", "来源冷却"):
                        break
            for _ in todo.intersection(values):
                self.catalog.add(name, "used")
            for field in todo.intersection(values):
                labels[field] = name
            todo.difference_update(values)

        if self.key and sid.isdigit():
            for name, language in (
                ("TMDB API", "zh-CN"),
                ("TMDB 繁中", "zh-TW"),
                ("TMDB 港澳", "zh-HK"),
            ):
                if not todo or (
                    language != "zh-CN" and not todo.intersection({"title", "plot"})
                ):
                    break
                if name not in self.rows:
                    self.add(
                        name,
                        self.catalog.get(
                            name,
                            cache_key,
                            official,
                            self.show,
                            self.season,
                            self.key,
                            language,
                        ),
                    )
                if name == "TMDB API" and self.rows[name] and not fallback:
                    self.reason = review.compare(item, self.rows[name])
                    if self.reason:
                        return {}, {}
                row = self.rows[name].get(n)
                if row and str(row[4]) != expected:
                    # 已知编号冲突时，不能再按集序从网页匹配。
                    self.reason = "分集编号不符"
                    return {}, {}
                take(name, row)
        if not fallback and todo - {"date"}:
            if "TMDB" not in self.rows:
                album = src.album(self.show, self.season)
                with ThreadPoolExecutor(max_workers=self.workers) as pool:
                    tasks = [
                        (
                            name,
                            pool.submit(
                                self.catalog.get,
                                name,
                                (cache_key, album) if name == "爱奇艺" else cache_key,
                                fn,
                                self.show,
                                self.season,
                            ),
                        )
                        for name, fn in (("爱奇艺", src.iqiyi), ("TMDB", src.tmdb))
                        if name != "爱奇艺" or album
                    ]
                    for name, future in tasks:
                        self.add(name, future.result())
            for name in ("爱奇艺", "TMDB"):
                take(name, self.rows.get(name, {}).get(n))
        if not fallback and todo - {"date"}:
            if self.guide is None:
                self.guide = (
                    self.catalog.get(
                        "电视指南目录", None, src.Guide, self.show, self.season
                    )
                    or False
                )
            if self.guide and getattr(self.guide, "root", None):
                rows = self.catalog.get(
                    "电视指南",
                    (cache_key, n) if cache_key else None,
                    lambda: {n: row} if any(row := self.guide.episode(n)) else {},
                )
                take("电视指南", rows.get(n))
        if todo:
            if len(self.catalog.events) > before:
                self.source_error = self.catalog.events[-1]
            if self.source_error and not self.reason:
                self.reason = self.source_error
            if not self.reason:
                self.reason = "暂无独立标题" if todo == {"title"} else "暂无匹配资料"
        return values, labels


def movie(item, missing, key, catalog=None):
    values = local_values(item, missing)
    labels = dict.fromkeys(values, "Emby")
    if missing - set(values):
        catalog = catalog or Catalog()
        tid = (item.get("ProviderIds") or {}).get("Tmdb")
        for source, lang in (
            ("TMDB API", "zh-CN"),
            ("TMDB 繁中", "zh-TW"),
            ("TMDB 港澳", "zh-HK"),
        ):
            if not key or not tid or not missing - set(values):
                break
            row = catalog.get(
                source, ("movie", tid), official, item, None, key, lang
            ).get(0)
            if not row:
                continue
            for field, value in zip(FIELDS, row):
                if (
                    field in missing
                    and field not in values
                    and value
                    and (field != "plot" or src.useful(value))
                ):
                    values[field] = (
                        convert(value, "zh-hans") if lang != "zh-CN" else value
                    )
                    labels[field] = source
                    catalog.add(source, "used")
        pending = (missing - set(values)) & {"plot", "title"}
        if pending:
            for field, value in catalog.get(
                "TMDB", None, movies.lookup, item, pending
            ).items():
                values[field] = value
                labels[field] = "TMDB"
                catalog.add("TMDB", "used")
    return values, labels


def check_api(key):
    """使用公开配置端点检查密钥和代理，不跟随跳转。"""
    if not key:
        return False
    with src.external_get(
        "https://api.themoviedb.org/3/configuration",
        params={"api_key": key},
        timeout=(4, 8),
    ) as response:
        return response.status_code == 200 and bool(response.json().get("images"))
