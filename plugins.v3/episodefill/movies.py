import re
import xml.etree.ElementTree as ET
from pathlib import Path

from . import sources as src


def inspect_movie(x, video):
    """校验电影 NFO 身份，找出空字段。"""
    if not video or x.get("LockData") or x.get("LockedFields"):
        return
    f = video.with_suffix(".nfo")
    if not f.exists():
        f = video.parent / "movie.nfo"
    if not f.is_file() or f.is_symlink() or f.stat().st_nlink != 1:
        return
    raw = f.read_bytes()
    tree = ET.fromstring(raw)
    if (
        tree.tag != "movie"
        or tree.findtext("lockdata", "false").lower() != "false"
        or tree.findtext("lockedfields")
    ):
        return
    tid = x.get("ProviderIds", {}).get("Tmdb")
    if (
        not tid
        or not str(tid).isdigit()
        or tid != (tree.findtext("tmdbid") or tree.findtext("uniqueid[@type='tmdb']"))
    ):
        return
    missing = set()
    if not (tree.findtext("title") or "").strip():
        missing.add("title")
    if not (tree.findtext("plot") or "").strip():
        missing.add("plot")
    return f, raw, missing


def lookup(x, missing):
    """优先使用 Emby 现有资料，缺少时按影片 ID 查询。"""
    result = {}
    title = x.get("Name", "")
    if "title" in missing and title and title != Path(x["Path"]).stem:
        result["title"] = title
    if "plot" in missing and (x.get("Overview") or "").strip():
        result["plot"] = x["Overview"]
    if missing - set(result):
        tid = x["ProviderIds"]["Tmdb"]
        url = f"https://www.themoviedb.org/movie/{tid}?language=zh-CN"
        soup = src.page(url)
        heading = soup.select_one('h2 a[href*="/movie/"]')
        if not heading or not re.search(rf"/movie/{tid}(?:-|$|\?)", heading["href"]):
            return result
        if "title" in missing:
            result.setdefault("title", heading.get_text(strip=True))
        plot = soup.select_one("div.overview p")
        if "plot" in missing and plot and src.useful(plot.text):
            result.setdefault("plot", plot.get_text(strip=True))
    return {k: v for k, v in result.items() if v.strip()}
