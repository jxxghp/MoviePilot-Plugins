import datetime as dt
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from . import metadata as meta
from . import sources as src
from .library import bindings, client, translate
from .movies import inspect_movie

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


FIELDS = "Path,Overview,ProviderIds,DateCreated,LockedFields,LockData,ImageTags,SeriesName,PremiereDate"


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
    if not str(tid).isdigit() or tid != (
        tree.findtext("tmdbid") or tree.findtext("uniqueid[@type='tmdb']")
    ):
        return
    missing = set()
    if src.generic(tree.findtext("title")) or tree.findtext("title") == video.stem:
        missing.add("title")
    if not (tree.findtext("plot") or "").strip():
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
        if key not in ("title", "plot", "aired", "premiered"):
            raise ValueError("未知字段")
        tag = f"<{key}>{escape(val)}</{key}>"
        text, count = re.subn(
            rf"<{key}\s*/>|<{key}>.*?</{key}>",
            lambda m, tag=tag: tag,
            text,
            flags=re.DOTALL,
        )
        if not count:
            text = re.sub(
                r"</(episodedetails|movie)>", lambda m, tag=tag: tag + "\n" + m[0], text
            )
        if count > 1:
            raise ValueError("duplicate")
    root = ET.fromstring(text)
    if any(root.findtext(k) != v for k, v in updates.items()):
        raise ValueError("xml")
    return text.encode("utf-8")


def record(base, msg):
    """追加运行摘要，不记录凭据。"""
    base.mkdir(parents=True, exist_ok=True)
    path = base / "history.log"
    if path.exists() and path.stat().st_size >= 2_000_000:
        path.replace(base / "history.log.1")
    msg = " ".join(msg.splitlines())
    with path.open("a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def save(path, data):
    atomic(path, json.dumps(data, ensure_ascii=False).encode())


def read(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inspect(x, video, create=False):
    """只对带独立 TMDB 编号的本地文件生成新 NFO。"""
    movie = x["Type"] == "Movie"
    f = video.with_suffix(".nfo")
    if (
        f.is_symlink()
        or not video.is_file()
        or video.is_symlink()
        or x.get("LockData")
        or x.get("LockedFields")
    ):
        return
    moviefile = video.parent / "movie.nfo"
    if not f.exists() and movie and moviefile.is_symlink():
        return
    if not f.exists() and not (movie and moviefile.exists()):
        if (
            not create
            or not str((x.get("ProviderIds") or {}).get("Tmdb", "")).isdigit()
        ):
            return
        if not movie and (
            not x.get("IndexNumber")
            or not x.get("ParentIndexNumber")
            or x.get("IndexNumberEnd", x["IndexNumber"]) != x["IndexNumber"]
        ):
            return
        missing = {"title", "plot", "date"}
        if (
            not movie
            and not x.get("ImageTags", {}).get("Primary")
            and not video.with_suffix(".jpg").exists()
            and not any(video.parent.glob(video.stem + "-thumb.*"))
        ):
            missing.add("image")
        return f, None, missing
    info = (inspect_movie if movie else inspect_episode)(x, video)
    if not info:
        return
    f, raw, missing = info
    tree = ET.fromstring(raw)
    if not any(
        (tree.findtext(t) or "").strip() for t in ("aired", "premiered", "releasedate")
    ):
        missing.add("date")
    return f, raw, missing


def template(x):
    movie = x["Type"] == "Movie"
    tree = ET.Element("movie" if movie else "episodedetails")
    ET.SubElement(tree, "tmdbid").text = str(x["ProviderIds"]["Tmdb"])
    if not movie:
        ET.SubElement(tree, "season").text = str(x["ParentIndexNumber"])
        ET.SubElement(tree, "episode").text = str(x["IndexNumber"])
    return ET.tostring(tree, encoding="utf-8", xml_declaration=True)


def refresh(api, ident):
    api(
        "Items/" + ident + "/Refresh",
        "POST",
        Recursive="false",
        MetadataRefreshMode="Default",
        ImageRefreshMode="Default",
        ReplaceAllMetadata="false",
        ReplaceAllImages="false",
    )


def identity(x):
    return [
        x["Id"],
        x["Type"],
        x["Path"],
        (x.get("ProviderIds") or {}).get("Tmdb"),
        x.get("SeriesId"),
        x.get("ParentIndexNumber"),
        x.get("IndexNumber"),
    ]


def exclusive_write(path, data):
    """不覆盖其他程序刚生成的文件。"""
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fd, 0o644)
            fh.write(data)
            fh.flush()
            os.fsync(fd)
        os.link(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def commit(base, api, x, f, raw, changes, image, video, server="", before_refresh=None):
    """二次核对锁定和编号，保留原件及写后摘要。"""
    latest = api(Ids=x["Id"], Fields=FIELDS)[0]
    if identity(latest) != identity(x) or meta.local_values(
        latest, set(changes)
    ) != meta.local_values(x, set(changes)):
        raise ValueError("身份变化")
    result = inspect(latest, video, raw is None)
    if (
        not result
        or result[:2] != (f, raw)
        or not set(changes) <= result[2]
        or (image and "image" not in result[2])
    ):
        raise ValueError("文件变化")
    edits = changes.copy()
    if "date" in edits:
        edits["premiered" if x["Type"] == "Movie" else "aired"] = edits.pop("date")
    new = patch(template(x) if raw is None else raw, edits)
    thumb = f.with_name(f.stem + "-thumb.jpg")
    backup = base / "backup" / str(time.time_ns())
    backup.mkdir(parents=True)
    if raw is not None:
        atomic(backup / f.name, raw)
    info = {
        "id": x["Id"],
        "path": str(f),
        "identity": identity(x),
        "server": server,
        "created": raw is None,
        "original": digest(raw) if raw is not None else "",
        "after": digest(new),
        "thumb": digest(image) if image else "",
    }
    save(backup / "pending.json", info)
    if f.is_symlink() or f.resolve() != f:
        raise ValueError("路径变化")
    if raw is None:
        exclusive_write(f, new)
    elif f.read_bytes() != raw or f.stat().st_nlink != 1:
        raise ValueError("文件变化")
    elif edits:
        atomic(f, new, stat.S_IMODE(f.stat().st_mode))
    if image:
        try:
            exclusive_write(thumb, image)
        except OSError:
            info["thumb"] = ""
            if edits or raw is None:
                save(backup / "restore.json", info)
                if before_refresh:
                    before_refresh()
            raise
    (backup / "pending.json").replace(backup / "restore.json")
    if before_refresh:
        before_refresh()
    refresh(api, x["Id"])
    time.sleep(0.45)


def backups(base, include_restored=False):
    root = base / "backup"
    if not root.is_dir() or root.is_symlink():
        return
    for folder in sorted(root.iterdir(), reverse=True):
        if not folder.name.isdigit() or folder.is_symlink():
            continue
        path = folder / "restore.json"
        if not path.is_file() or path.is_symlink():
            continue
        try:
            data = read(path)
            if data.get("after") and (include_restored or not data.get("restored")):
                yield folder, data
        except (ValueError, OSError):
            continue


def restore(base, api, token, roots, mapped, server, before_refresh):
    """仅恢复本实例、当前所选范围且补刮后未经修改的文件。"""
    folder, data = next(
        ((d, r) for d, r in backups(base) if d.name == token and r["server"] == server),
        (None, None),
    )
    if not folder:
        raise ValueError("请选择有效备份")
    x = api(Ids=data["id"], Fields=FIELDS)[0]
    f = Path(data["path"])
    if (
        identity(x) != data["identity"]
        or f.is_symlink()
        or f.resolve() != f
        or not any(f.is_relative_to(root) for root in roots)
    ):
        raise ValueError("检查备份路径或编号")
    for _, remote, local, scope in mapped:
        video = translate(x["Path"], remote, local, scope)
        if video:
            info = inspect(x, video)
            if info and info[0] == f and digest(info[1]) == data["after"]:
                break
    else:
        raise ValueError("检查文件，已变化或已锁定")
    thumb = f.with_name(f.stem + "-thumb.jpg")
    if (
        data["thumb"]
        and (thumb.exists() or thumb.is_symlink())
        and (
            thumb.is_symlink()
            or thumb.stat().st_nlink != 1
            or digest(thumb.read_bytes()) != data["thumb"]
        )
    ):
        raise ValueError("检查剧照，已变化")
    if (
        f.is_symlink()
        or f.stat().st_nlink != 1
        or digest(f.read_bytes()) != data["after"]
    ):
        raise ValueError("检查文件，已变化")
    if data["created"]:
        f.unlink()
    else:
        original = (folder / f.name).read_bytes()
        if digest(original) != data["original"]:
            raise ValueError("检查备份完整性")
        atomic(f, original, stat.S_IMODE(f.stat().st_mode))
    if data["thumb"]:
        thumb.unlink(missing_ok=True)
    data["restored"] = True
    save(folder / "restore.json", data)
    before_refresh(x)
    refresh(api, x["Id"])
    return x["Id"]


def cleanup(base, days, instance, roots):
    """仅清理本版本生成、超过保留期的备份。"""
    if days <= 0:
        return
    for folder, data in backups(base, True):
        if data.get("server") != instance or not any(
            Path(data["path"]).is_relative_to(r) for r in roots
        ):
            continue
        if folder.stat().st_mtime < time.time() - days * 86400:
            shutil.rmtree(folder)


def report(base, stats):
    save(base / "progress.json", stats)


def summary(stats):
    if not stats:
        return "暂无记录"
    return (
        f"{stats['phase']} · 扫描 {stats['scanned']} · 匹配 {stats['matched']} · "
        f"跳过 {stats['skipped']} · 失败 {stats['failed']} · 待重试 {stats['pending']}"
    )


def scope_id(server, roots):
    return digest(
        json.dumps([server.get("host", ""), sorted(map(str, roots))]).encode()
    )[:24]


def due(base, scope):
    state = read(base / f"queue-{scope}.json")
    return any(0 < j["due"] <= time.time() for j in state.get("jobs", {}).values())


def retry(job, now):
    first = job.get("first", now)
    count = job.get("count", 0)
    delay = (6, 24, 72)
    return {
        "first": first,
        "count": count + 1,
        "due": first + delay[count] * 3600 if count < len(delay) else 0,
    }


def run(base, config, available, roots, server, stop):
    """先限定所选库与实例，再执行增量、定向重试或手动全量任务。"""
    base.mkdir(parents=True, exist_ok=True)
    with exclusive(base):
        stats = {
            "phase": "检查中",
            "scanned": 0,
            "matched": 0,
            "skipped": 0,
            "failed": 0,
            "pending": 0,
            "total": 0,
            "eta": None,
        }
        report(base, stats)
        try:
            result = scan(base, config, available, roots, server, stop, stats)
            stats["phase"] = (
                "已停止" if stop() else ("试跑结束" if config["dry"] else "已结束")
            )
            return result
        except Exception:
            stats["phase"] = "任务中断"
            raise
        finally:
            stats["eta"] = None
            report(base, stats)
            record(base, summary(stats))


def scan(base, cfg, available, roots, server, stop, stats):
    log = partial(record, base)
    dry = cfg["dry"]
    kind = cfg.get("kind", "manual")
    limit = int(cfg.get("limit") or 0)
    fields = set(cfg.get("fields", ["title", "plot", "image"])) & set(meta.FIELDS)
    if not fields:
        raise ValueError("请至少选择一个字段")
    target = {s.strip() for s in (cfg.get("target") or "").split("|") if s.strip()}
    scope = scope_id(server, roots)
    queue_file = base / f"queue-{scope}.json"
    state = read(queue_file)
    jobs = state.setdefault("jobs", {})
    start = time.time()
    changed = {}
    instance = digest(str(server.get("host", "")).encode())[:24]
    api = client(server)
    mapped = list(bindings(api("Library/VirtualFolders"), available, roots))
    if set(roots) != {m[3] for m in mapped}:
        raise ValueError("未找到对应 Emby 库，请检查挂载路径")

    def persist():
        stats["pending"] = len(jobs)
        if not dry:
            save(queue_file, state)

    def mark(x):
        jobs[x["Id"]] = {
            "refresh": True,
            "identity": identity(x),
            "due": time.time() + 300,
        }
        persist()

    if kind == "restore":
        if dry:
            raise ValueError("请关闭试跑后再恢复")
        ident = restore(base, api, cfg.get("backup"), roots, mapped, instance, mark)
        jobs.pop(ident, None)
        persist()
        log("已恢复 #" + ident)
        return {}

    if not dry:
        cleanup(base, int(cfg.get("retention") or 0), instance, roots)
    candidates = []
    visited = set()
    shows = {}
    seasons = OrderedDict()
    wanted = {k for k, j in jobs.items() if kind == "retry" or 0 < j["due"] <= start}
    restricted = kind in ("retry", "due")
    if restricted and not wanted:
        persist()
        return {}
    zone = ZoneInfo(str(cfg.get("zone") or "Asia/Shanghai"))
    today = dt.datetime.now(zone).date()
    days = int(cfg.get("days") or 0)
    cutoff = today - dt.timedelta(days=min(days, 365000)) if days else None
    if kind == "transfer":
        cutoff = today - dt.timedelta(days=2)
    elif kind == "scheduled" and cfg.get("incremental", True) and state.get("last"):
        cursor = dt.datetime.fromtimestamp(state["last"], zone).date() - dt.timedelta(
            days=1
        )
        cutoff = max(cutoff, cursor) if cutoff else cursor
    log(("试跑 " if dry else "开始 ") + kind)
    for lib, remote, local, root in mapped:
        if stop():
            return {}
        query = {
            "ParentId": lib["ItemId"],
            "Recursive": "true",
            "IncludeItemTypes": "Movie"
            if lib["CollectionType"] == "movies"
            else "Episode",
            "Fields": FIELDS,
            "SortBy": "DateCreated",
            "SortOrder": "Descending",
            "stream": True,
        }
        ids = sorted(wanted)
        batches = (
            [{"Ids": ",".join(ids[i : i + 80])} for i in range(0, len(ids), 80)]
            if restricted
            else [{}]
        )
        for batch in batches:
            for x in api(**query, **batch):
                if stop():
                    return {}
                ident = x.get("Id", "")
                if (
                    not str(ident).isdigit()
                    or ident in visited
                    or (restricted and ident not in wanted)
                ):
                    continue
                if x.get("Type") != query["IncludeItemTypes"]:
                    continue
                created = meta.date(x.get("DateCreated"))
                if cutoff and not restricted:
                    if not created:
                        stats["skipped"] += 1
                        log(f"#{ident} 跳过：入库日期无效，全量检查可处理")
                        continue
                    if dt.date.fromisoformat(created) < cutoff:
                        break
                if (
                    kind in ("scheduled", "transfer")
                    and ident in jobs
                    and ident not in wanted
                ):
                    continue
                if target and (x.get("SeriesName") or x.get("Name")) not in target:
                    continue
                video = translate(x.get("Path", ""), remote, local, root)
                if not video:
                    continue
                visited.add(ident)
                stats["scanned"] += 1
                if stats["scanned"] % 100 == 0:
                    report(base, stats)
                if jobs.get(ident, {}).get("refresh"):
                    candidates.append((x, video, None))
                    continue
                try:
                    info = inspect(x, video, cfg.get("create", False))
                except (ValueError, OSError, KeyError, ET.ParseError, TypeError):
                    info = None
                if not info:
                    if ident in jobs:
                        jobs[ident].update(retry(jobs[ident], start))
                    stats["skipped"] += 1
                    log(f"#{ident} 跳过：文件、锁定或编号检查未通过")
                    continue
                info[2].intersection_update(fields)
                if not info[2]:
                    stats["skipped"] += 1
                    jobs.pop(ident, None)
                    continue
                # 不在内存长期保留所有分集 NFO 原文。
                f, raw, missing = info
                candidates.append(
                    (x, video, (f, digest(raw) if raw is not None else None, missing))
                )
    if restricted:
        for ident in wanted - visited:
            jobs[ident].update(retry(jobs[ident], start))
            log(f"#{ident} 暂不可访问，延后重试")
    stats.update(total=len(candidates), phase="补全中")
    report(base, stats)
    began = time.monotonic()
    key = cfg.get("_key", "")
    for i, (x, video, info) in enumerate(candidates):
        if stop() or limit and len(changed) >= limit:
            break
        ident = x["Id"]
        job = jobs.get(ident, {})
        name = x.get("SeriesName") or x.get("Name") or video.stem
        tag = f"{name} #{ident}"
        if x["Type"] == "Episode":
            tag += f" S{x.get('ParentIndexNumber')}E{x.get('IndexNumber')}"
        try:
            if job.get("refresh"):
                if (
                    identity(x) != job["identity"]
                    or x.get("LockData")
                    or x.get("LockedFields")
                ):
                    raise ValueError("身份变化")
                if not dry:
                    refresh(api, ident)
                    if job.get("remaining"):
                        jobs[ident] = retry({}, start)
                    else:
                        jobs.pop(ident, None)
                log(tag + (" 试跑：待刷新" if dry else " 已补发刷新"))
                continue
            f, expected, missing = info
            if f.is_symlink() or f.resolve() != f:
                raise ValueError("路径变化")
            raw = f.read_bytes() if expected is not None else None
            if expected is not None and digest(raw) != expected:
                raise ValueError("文件变化")
            if x["Type"] == "Movie":
                values, labels = meta.movie(x, missing, key)
            else:
                sid = x.get("SeriesId", "")
                season = x["ParentIndexNumber"]
                if not str(sid).isdigit():
                    raise ValueError("剧集编号无效")
                if not (missing - set(meta.local_values(x, missing))):
                    values = meta.local_values(x, missing)
                    labels = dict.fromkeys(values, "Emby")
                else:
                    if sid not in shows:
                        show = api(
                            Ids=sid,
                            IncludeItemTypes="Series",
                            Fields=FIELDS + ",People",
                        )[0]
                        if show["Id"] != sid:
                            raise ValueError("剧集不匹配")
                        shows[sid] = show
                    if (sid, season) not in seasons:
                        seasons[sid, season] = meta.Season(
                            shows[sid], season, key, int(cfg.get("workers", 2))
                        )
                        if len(seasons) > 32:
                            seasons.popitem(last=False)
                    values, labels = seasons[sid, season].resolve(x, missing)
            if stop():
                break
            if not values:
                jobs[ident] = retry(job, start)
                stats["skipped"] += 1
                log(tag + " 暂无匹配资料")
                continue
            image = values.pop("image", None)
            if not dry:
                commit(
                    base,
                    api,
                    x,
                    f,
                    raw,
                    values,
                    image,
                    video,
                    instance,
                    partial(mark, x),
                )
            if missing - set(labels):
                jobs[ident] = retry(job, start)
            else:
                jobs.pop(ident, None)
            changed[ident] = values
            stats["matched"] += 1
            old = ET.fromstring(raw) if raw else None
            changes = []
            for field, source in labels.items():
                previous = (
                    old.findtext(meta.TAGS[field])
                    if old is not None and field in meta.TAGS
                    else ""
                )
                changes.append(
                    f"{meta.LABELS[field]}（{source}）{previous or '空'} → {values.get(field, '新增剧照')}"
                )
            log(tag + (" 试跑 " if dry else " 已提交 ") + "；".join(changes))
        except Exception as exc:  # noqa: BLE001 - 单条来源异常不应打断整库
            stats["failed"] += 1
            if jobs.get(ident, {}).get("refresh"):
                jobs[ident].update(retry(job, start))
                if info and missing - set(labels):
                    jobs[ident]["remaining"] = True
                log(tag + " 已写入，刷新待重试 " + type(exc).__name__)
            else:
                jobs[ident] = retry(job, start)
                log(tag + " 处理失败 " + type(exc).__name__)
        finally:
            stats["done"] = i + 1
            stats["eta"] = int(
                (time.monotonic() - began) * (len(candidates) - i - 1) / (i + 1)
            )
            if not dry and (
                i % 25 == 0
                or job.get("refresh")
                or ident in changed
                or jobs.get(ident, {}).get("refresh")
            ):
                persist()
            report(base, stats)
    else:
        if kind in ("scheduled", "full") and not stop() and not target:
            state["last"] = start
    persist()
    return changed
