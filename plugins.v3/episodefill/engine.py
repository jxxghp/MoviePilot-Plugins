import datetime as dt
import json
import os
import re
import stat
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape

import requests

from . import sources as src
from .library import bindings, client, translate
from .movies import inspect_movie, lookup

_running = Lock()


@contextmanager
def exclusive(base):
    """互斥手动与定时任务，Linux 上同时保护多进程写入。"""
    if not _running.acquire(blocking=False):
        raise BlockingIOError
    try:
        with (base / "run.lock").open("a") as lock:
            if os.name == "posix":
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
    finally:
        _running.release()


FIELDS = (
    "Path,Overview,ProviderIds,DateCreated,LockedFields,LockData,ImageTags,SeriesName"
)


def atomic(path, data, mode=0o600):
    """在目标目录内写入临时文件并原子替换。"""
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(fd, mode)
            f.write(data)
            f.flush()
            os.fsync(fd)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def inspect_episode(x, video):
    """核对分集编号、锁定标志和两端已有字段。"""
    if x.get("LockData") or x.get("LockedFields") or not video:
        return

    f = video.with_suffix(".nfo")
    if (
        not f.is_file()
        or f.is_symlink()
        or not video.is_file()
        or f.stat().st_nlink != 1
    ):
        return
    n = x["IndexNumber"]
    season = x["ParentIndexNumber"]
    if not season or not n or x.get("IndexNumberEnd", n) != n:
        return
    raw = f.read_bytes()
    tree = ET.fromstring(raw)
    if (
        tree.tag != "episodedetails"
        or tree.findtext("lockdata", "false").lower() != "false"
        or tree.findtext("lockedfields")
    ):
        return
    if (tree.findtext("season"), tree.findtext("episode")) != (str(season), str(n)):
        return
    tid = x.get("ProviderIds", {}).get("Tmdb")
    if not tid or tid != (
        tree.findtext("tmdbid") or tree.findtext("uniqueid[@type='tmdb']")
    ):
        return
    missing = set()
    if all(
        src.generic(t) or t == video.stem
        for t in [x.get("Name"), tree.findtext("title")]
    ):
        missing.add("title")
    if (
        not (x.get("Overview") or "").strip()
        and not (tree.findtext("plot") or "").strip()
    ):
        missing.add("plot")
    if (
        not x.get("ImageTags", {}).get("Primary")
        and not tree.findtext("thumb")
        and not any(video.parent.glob(video.stem + "-thumb.*"))
        and not video.with_suffix(".jpg").exists()
    ):
        missing.add("image")
    return f, raw, missing


def patch(raw, updates):
    """只替换允许的 XML 字段，复读确认转义结果。"""
    text = raw.decode("utf-8")
    for key, val in updates.items():
        if key not in ("title", "plot"):
            raise ValueError("未知字段")
        tag = f"<{key}>{escape(val)}</{key}>"
        text, count = re.subn(
            rf"<{key}\s*/>|<{key}>.*?</{key}>", lambda m: tag, text, flags=re.S
        )
        if not count:
            text = re.sub(
                r"</(episodedetails|movie)>", lambda m: tag + "\n" + m[0], text
            )
        if count > 1:
            raise ValueError("duplicate")
    root = ET.fromstring(text)
    if any(root.findtext(k) != v for k, v in updates.items()):
        raise ValueError("xml")
    return text.encode("utf-8")


def record(base, msg):
    """追加运行摘要，不记录凭据。"""
    with (base / "history.log").open("a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def commit(base, api, x, f, raw, changes, image, video):
    """重新核对文件和 Emby 状态，先备份再写入并刷新单项。"""
    latest = api(Ids=x["Id"], Fields=FIELDS)[0]
    if (
        latest["Path"] != x["Path"]
        or latest["Id"] != x["Id"]
        or latest.get("ProviderIds", {}).get("Tmdb")
        != x.get("ProviderIds", {}).get("Tmdb")
    ):
        raise ValueError("path changed")
    result = (inspect_movie if x["Type"] == "Movie" else inspect_episode)(latest, video)
    if (
        not result
        or result[0] != f
        or result[1] != raw
        or not set(changes) <= result[2]
    ):
        raise ValueError("changed")
    if "image" not in result[2]:
        image = None
    thumb = f.with_name(f.stem + "-thumb.jpg")
    new = patch(raw, changes)
    backup = base / "backup" / str(time.time_ns())
    backup.mkdir(parents=True)
    atomic(backup / f.name, raw)
    atomic(
        backup / "restore.json",
        json.dumps(
            dict(id=x["Id"], path=str(f), thumb=bool(image)), ensure_ascii=False
        ).encode(),
    )
    if f.is_symlink() or f.resolve() != f or f.read_bytes() != raw:
        raise ValueError("modified")
    if changes:
        atomic(f, new, stat.S_IMODE(f.stat().st_mode))
    if image:
        with thumb.open("xb") as stream:
            stream.write(image)
    api(
        "Items/" + x["Id"] + "/Refresh",
        "POST",
        Recursive="false",
        MetadataRefreshMode="Default",
        ImageRefreshMode="Default",
        ReplaceAllMetadata="false",
        ReplaceAllImages="false",
    )
    time.sleep(0.45)


def run(base, config, available, roots, server, stop):
    """按范围去重扫描，同一季的来源数据只加载一次。"""
    base.mkdir(parents=True, exist_ok=True)
    log = partial(record, base)
    dry = config["dry"]
    target = (config.get("target") or "").strip()
    days = int(config.get("days") or 0)
    limit = int(config.get("limit") or 0) or float("inf")
    with exclusive(base):
        api = client(server)
        libraries = api("Library/VirtualFolders")
        mapped = list(bindings(libraries, available, roots))
        if set(roots) != {scope for _, _, _, scope in mapped}:
            raise ValueError("未找到对应 Emby 库，请检查挂载路径")
        log(("试跑 " if dry else "开始 ") + (target or "所选媒体库"))
        total = checked = scanned = 0
        changed = {}
        visited = set()
        for lib, remote, local, scope in mapped:
            if stop() or total >= limit:
                break
            log("检查 " + lib["Name"] + " · " + str(scope))
            movie = lib["CollectionType"] == "movies"
            query = dict(ParentId=lib["ItemId"], Recursive="true")
            shows = api(
                **query,
                IncludeItemTypes="Movie" if movie else "Series",
                Fields=FIELDS + ",People",
            )
            for show in shows:
                if stop() or total >= limit:
                    break
                if target and show["Name"] not in target.split("|"):
                    continue
                sid = show["Id"]
                episodes = (
                    [show]
                    if movie
                    else api(
                        ParentId=sid,
                        Recursive="true",
                        IncludeItemTypes="Episode",
                        Fields=FIELDS,
                    )
                )
                seasons = {}
                for x in episodes:
                    if stop() or total >= limit:
                        break
                    if not movie and x.get("SeriesId") != sid:
                        continue
                    if x["Id"] in visited or not str(x["Id"]).isdigit():
                        continue
                    if (
                        days
                        and (
                            dt.date.today()
                            - dt.date.fromisoformat(
                                (x.get("DateCreated") or "0001-01-01")[:10]
                            )
                        ).days
                        > days
                    ):
                        continue
                    video = translate(x.get("Path", ""), remote, local, scope)
                    if video is None:
                        continue
                    visited.add(x["Id"])
                    scanned += 1
                    try:
                        info = (inspect_movie if movie else inspect_episode)(x, video)
                    except Exception:
                        info = None
                    if not info:
                        log(
                            show["Name"]
                            + " #"
                            + x["Id"]
                            + " 跳过：文件、锁定或编号检查未通过"
                        )
                        continue
                    if not info[2]:
                        continue
                    if movie:
                        checked += 1
                        f, raw, missing = info
                        try:
                            updates = lookup(x, missing)
                            if not updates:
                                log(show["Name"] + " 暂无匹配资料")
                                continue
                            if not dry:
                                commit(base, api, x, f, raw, updates, None, video)
                            changed[x["Id"]] = updates
                            total += 1
                            log(
                                show["Name"]
                                + (" 试跑 " if dry else " 已提交 ")
                                + ",".join(updates)
                            )
                        except Exception as exc:
                            log(show["Name"] + " 失败 " + type(exc).__name__)
                    else:
                        seasons.setdefault(x["ParentIndexNumber"], []).append(
                            (x, video, *info)
                        )
                for season, batch in seasons.items():
                    if stop() or total >= limit:
                        break
                    sources = {}
                    for label, fetch in [("爱奇艺", src.iqiyi), ("TMDB", src.tmdb)]:
                        try:
                            sources[label] = fetch(show, season)
                        except Exception as e:
                            log(
                                show["Name"]
                                + " "
                                + label
                                + " "
                                + (
                                    str(e)
                                    if str(e).startswith("HTTP ")
                                    else type(e).__name__
                                )
                            )
                    guide = None
                    for x, video, f, raw, missing in batch:
                        if stop() or total >= limit:
                            break
                        checked += 1
                        n = x["IndexNumber"]
                        tag = show["Name"] + f" S{season:02d}E{n:02d}"
                        try:
                            choices = {k: v[n] for k, v in sources.items() if n in v}
                            if (
                                "plot" in missing
                                and not any(src.useful(v[1]) for v in choices.values())
                            ) or (
                                "title" in missing
                                and not any(
                                    not src.generic(v[0]) for v in choices.values()
                                )
                            ):
                                try:
                                    if guide is None:
                                        guide = src.Guide(show, season)
                                    if guide:
                                        choices["电视指南"] = guide.episode(n)
                                except Exception as e:
                                    if guide is None:
                                        guide = False
                                    log(tag + " 电视指南 " + type(e).__name__)
                            updates = {}
                            image = None
                            labels = {}
                            for label, (title, plot, img) in choices.items():
                                if (
                                    "title" in missing
                                    and "title" not in updates
                                    and not src.generic(title)
                                    and len(title) < 80
                                    and re.search("[一-鿿]", title)
                                ):
                                    updates["title"] = title
                                    labels["title"] = label
                                if (
                                    "plot" in missing
                                    and "plot" not in updates
                                    and src.useful(plot)
                                    and sum(
                                        v[1] == plot
                                        for v in sources.get(label, {}).values()
                                    )
                                    <= 1
                                ):
                                    updates["plot"] = plot
                                    labels["plot"] = label
                                if "image" in missing and not image and img:
                                    try:
                                        image = src.picture(img)
                                    except requests.RequestException:
                                        pass
                                    if image:
                                        labels["image"] = label
                            if not labels:
                                log(tag + " 暂无匹配资料 " + ",".join(sorted(missing)))
                                continue
                            if not dry:
                                commit(base, api, x, f, raw, updates, image, video)
                            total += 1
                            changed[x["Id"]] = updates
                            log(
                                tag
                                + (" 试跑 " if dry else " 已提交 ")
                                + str(labels)
                                + " "
                                + updates.get("title", "")
                            )
                        except Exception as e:
                            log(tag + " 失败 " + type(e).__name__)
        log(f"结束：扫描 {scanned} 项，检查缺项 {checked} 项，匹配 {total} 项")
        return changed
