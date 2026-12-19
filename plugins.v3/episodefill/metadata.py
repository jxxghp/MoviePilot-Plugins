"""按字段合并 Emby、TMDB 和公开网页资料。"""

import collections
import datetime as dt
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from . import movies
from . import sources as src

FIELDS = ("title", "plot", "image", "date")
TAGS = {"title": "title", "plot": "plot", "date": "aired"}
LABELS = {"title": "标题", "plot": "简介", "image": "剧照", "date": "上映日期"}


def date(value):
    try:
        return dt.date.fromisoformat((value or "")[:10]).isoformat()
    except (ValueError, TypeError):
        return ""


def official(item, season, key):
    """凭据只随固定域名的请求头或参数发送，禁止跳转。"""
    ident = str((item.get("ProviderIds") or {}).get("Tmdb", ""))
    if not key or not re.fullmatch("[0-9]+", ident):
        return {}
    endpoint = (
        f"movie/{ident}" if season is None else f"tv/{ident}/season/{int(season)}"
    )
    with requests.get(
        "https://api.themoviedb.org/3/" + endpoint,
        params={"api_key": key, "language": "zh-CN"},
        allow_redirects=False,
        timeout=(4, 10),
    ) as r:
        if r.status_code != 200:
            return {}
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


def attempt(fn, *args):
    try:
        return fn(*args)
    except (
        requests.RequestException,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        OSError,
    ):
        # 不把包含密钥的请求地址或异常内容记入日志。
        return {}


class Season:
    """同季资料只取一次。备用来源按实际可用字段决定是否请求。"""

    def __init__(self, show, season, key, workers=2):
        self.show, self.season, self.key, self.workers = show, season, key, workers
        self.rows = {}
        self.plots = {}
        self.guide = None

    def add(self, name, rows):
        self.rows[name] = rows
        self.plots[name] = collections.Counter(
            row[1].strip() for row in rows.values() if row[1]
        )

    def resolve(self, item, missing):
        values = local_values(item, missing)
        labels = dict.fromkeys(values, "Emby")
        todo = missing - set(values)
        n = item["IndexNumber"]

        def take(name, row):
            if not row:
                return
            title, plot, img = row[:3]
            if len(row) > 3:
                if row[4] != str(item["ProviderIds"]["Tmdb"]):
                    return
                if "date" in todo and row[3]:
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
                picture = attempt(src.picture, img)
                if picture:
                    values["image"] = picture
            for field in todo.intersection(values):
                labels[field] = name
            todo.difference_update(values)

        if todo:
            if "TMDB API" not in self.rows:
                self.add(
                    "TMDB API", attempt(official, self.show, self.season, self.key)
                )
            take("TMDB API", self.rows["TMDB API"].get(n))
        if todo - {"date"}:
            if "爱奇艺" not in self.rows:
                with ThreadPoolExecutor(max_workers=self.workers) as pool:
                    tasks = [
                        (name, pool.submit(attempt, fn, self.show, self.season))
                        for name, fn in (("爱奇艺", src.iqiyi), ("TMDB", src.tmdb))
                    ]
                    for name, future in tasks:
                        self.add(name, future.result())
            for name in ("爱奇艺", "TMDB"):
                take(name, self.rows[name].get(n))
        if todo - {"date"}:
            if self.guide is None:
                self.guide = attempt(src.Guide, self.show, self.season)
            if self.guide:
                take("电视指南", attempt(self.guide.episode, n))
        return values, labels


def movie(item, missing, key):
    values = local_values(item, missing)
    labels = dict.fromkeys(values, "Emby")
    if missing - set(values):
        row = attempt(official, item, None, key).get(0)
        if row:
            for field, value in zip(FIELDS, row):
                if (
                    field in missing
                    and field not in values
                    and value
                    and (field != "plot" or src.useful(value))
                ):
                    values[field] = value
                    labels[field] = "TMDB API"
        pending = (missing - set(values)) & {"plot", "title"}
        if pending:
            for field, value in attempt(movies.lookup, item, pending).items():
                values[field] = value
                labels[field] = "TMDB"
    return values, labels
