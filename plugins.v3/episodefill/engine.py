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
from . import review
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


FIELDS = "Path,Overview,ProviderIds,DateCreated,LockedFields,LockData,ImageTags,SeriesName,PremiereDate,ProductionYear,OriginalTitle"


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


class EpisodeConflict(ValueError):
    """本地编号相互矛盾，不能降级为按季集匹配。"""


def episode_evidence(x, tree, video):
    emby = str((x.get("ProviderIds") or {}).get("Tmdb") or "").strip()
    ids = {
        t.text.strip()
        for t in tree
        if t.text
        and t.text.strip()
        and (
            t.tag == "tmdbid"
            or (t.tag == "uniqueid" and t.get("type", "").lower() == "tmdb")
        )
    }
    ids = {i for i in ids if i.lower() not in ("none", "null", "0")}
    if emby.lower() in ("none", "null", "0"):
        emby = ""
    nfo_ids = bool(ids)
    if emby:
        ids.add(emby)
    if len(ids) > 1 or any(not re.fullmatch(r"[1-9][0-9]*", i) for i in ids):
        raise EpisodeConflict("Emby 与 NFO 分集编号不符")
    if emby and nfo_ids:
        return None
    # 编号缺一端时，需要文件名、NFO 和 Emby 三者的季集一致。
    matches = re.findall(r"(?i)(?<![a-z0-9])S([0-9]+)E([0-9]+)(?![0-9])", video.stem)
    if (
        len(matches) != 1
        or tuple(map(int, matches[0])) != (x["ParentIndexNumber"], x["IndexNumber"])
        or re.search(r"(?i)S[0-9]+E[0-9]+(?:[ ._-]*E[0-9]+| *[-~] *[0-9]+)", video.stem)
        or len(tree.findall("season")) != 1
        or len(tree.findall("episode")) != 1
    ):
        raise EpisodeConflict("缺少分集编号，文件名与季集无法核对")
    return next(iter(ids), "")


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
        if x.get("Type") == "Episode":
            raise EpisodeConflict("Emby 与 NFO 季集编号不符")
        return
    evidence = episode_evidence(x, tree, video)
    if evidence is not None:
        x["_episode_hint"] = evidence
    else:
        x.pop("_episode_hint", None)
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


class ThumbnailWriteError(OSError):
    """剧照写入失败，正文可能已提交。"""


def commit(
    base,
    api,
    x,
    f,
    raw,
    changes,
    image,
    video,
    server="",
    before_refresh=None,
    batch="",
):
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
    if "_episode_hint" in latest or "_verified_series" in x:
        parent = api(
            Ids=x["SeriesId"], IncludeItemTypes="Series", Fields="ProviderIds"
        )[0]
        if (
            parent.get("Id") != x["SeriesId"]
            or "_verified_series" not in x
            or str((parent.get("ProviderIds") or {}).get("Tmdb"))
            != x["_verified_series"]
        ):
            raise ValueError("剧集编号变化")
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
        "batch": batch,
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
        except OSError as err:
            info["thumb"] = ""
            if edits or raw is None:
                save(backup / "restore.json", info)
                if before_refresh:
                    before_refresh()
            raise ThumbnailWriteError from err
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
        except ValueError, OSError:
            continue


def restore(base, api, token, roots, mapped, server, before_refresh, verify=False):
    """仅恢复本实例、当前所选范围且补刮后未经修改的文件。"""
    if not token or not str(token).isdigit():
        raise ValueError("请选择有效备份")
    folder = base / "backup" / str(token)
    manifest = folder / "restore.json"
    if (
        folder.parent.is_symlink()
        or folder.is_symlink()
        or manifest.is_symlink()
        or not manifest.is_file()
    ):
        raise ValueError("请选择有效备份")
    data = read(manifest)
    if data.get("server") != server or data.get("restored") or not data.get("after"):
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
    if not data["created"]:
        original_path = folder / f.name
        if (
            original_path.is_symlink()
            or digest(original_path.read_bytes()) != data["original"]
        ):
            raise ValueError("备份损坏")
    if verify:
        return x["Id"]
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
    return any(
        j["due"] <= time.time()
        and (j.get("refresh") or j.get("group") not in state.get("paused", {}))
        for j in state.get("jobs", {}).values()
    )


def retry_batch(jobs, now, size=24):
    """先补发刷新，再按到期时间选择，按剧聚合，限制每轮请求数。"""
    ready = [k for k, j in jobs.items() if j["due"] <= now]
    ready.sort(
        key=lambda k: (
            not jobs[k].get("refresh", False),
            not jobs[k].get("priority", False),
            jobs[k]["due"],
            jobs[k].get("group", ""),
            k,
        )
    )
    return set(ready[:size])


def selection(cfg, target):
    season, episode = (
        str(cfg[k]).strip() if cfg.get(k) is not None else ""
        for k in ("season", "episode")
    )
    if not season and not episode:
        return None, None
    if (
        len(target) != 1
        or not season.isdecimal()
        or len(season) > 5
        or not int(season)
        or (
            episode
            and (not episode.isdecimal() or len(episode) > 6 or not int(episode))
        )
    ):
        raise ValueError("请指定一个剧名和正整数季号，集号须为正整数或留空")
    return int(season), int(episode) if episode else None


def retry(job, now, reason="暂无匹配资料", missing=(), item=None):
    """短期按首次缺项计时，后续按周复查。"""
    first = job.get("first", now)
    n = job.get("count", 0)
    title_retries = (
        job.get("title_retries", n if job.get("reason") == "暂无独立标题" else 0)
        if reason == "暂无独立标题"
        else 0
    )
    item = item or {}
    show = str(item.get("SeriesId") or item.get("Id") or job.get("group", ""))
    recent = False
    aired = meta.date(item.get("PremiereDate")) or meta.date(item.get("DateCreated"))
    if aired:
        recent = (
            abs(
                (
                    dt.datetime.fromtimestamp(now, dt.UTC).date()
                    - dt.date.fromisoformat(aired)
                ).days
            )
            <= 14
        )
    if reason in (
        "剧照写入失败",
        "网络异常",
        "来源限流",
        "来源冷却",
        "来源响应异常",
        "刷新失败",
    ):
        due = now + min(21600, 900 * 2 ** min(n, 5))
    elif (
        review.anomalies(reason)
        or reason == "暂不可访问"
        or (reason == "暂无独立标题" and n >= 2 and not recent)
    ):
        due = (
            now + (28 if reason == "暂无独立标题" and title_retries >= 5 else 7) * 86400
        )
    elif (
        not recent
        and n >= 5
        and reason == "暂无匹配资料"
        and job.get("reason") == reason
    ):
        due = now + 28 * 86400
    elif n < 3:
        due = max(now + 3600, first + (6, 24, 72)[n] * 3600)
    elif recent and now - first < 14 * 86400:
        due = now + 86400
    else:
        due = now + 604800
    if show:
        # 同剧共用季资料，错开不同作品，短时网络故障最多多等五分钟。
        window = min(300 if due - now <= 21600 else 21600, int((due - now) / 3))
        due += int(digest(show.encode())[:8], 16) % max(1, window)
    return dict(  # noqa: C408
        season=item.get("ParentIndexNumber", job.get("season")),
        episode=item.get("IndexNumber", job.get("episode")),
        first=first,
        count=n + 1,
        title_retries=title_retries + 1 if reason == "暂无独立标题" else 0,
        due=due,
        reason=reason,
        missing=sorted(missing) or job.get("missing", []),
        group=show,
        name=item.get("SeriesName") or item.get("Name") or job.get("name", ""),
        aired=aired or job.get("aired", ""),
    )


def history(base, stats):
    """累计正式提交的条目次数，试跑、刷新和恢复不算补全。"""
    path = base / "totals.json"
    data = read(path)
    day = stats["day"]
    days = data.setdefault("days", {})
    days[day] = days.get(day, 0) + stats["matched"]
    data["total"] = data.get("total", 0) + stats["matched"]
    data["days"] = {k: days[k] for k in sorted(days)[-31:]}
    for key in ("attempts", "complete"):
        data[key] = data.get(key, 0) + stats.get(key, 0)
    for name, values in stats.get("sources", {}).items():
        dest = data.setdefault("sources", {}).setdefault(name, {})
        for k, v in values.items():
            dest[k] = dest.get(k, 0) + v
    save(path, data)


def run(base, config, available, roots, server, stop):
    """先限定所选库与实例，再执行增量、定向重试或手动全量任务。"""
    base.mkdir(parents=True, exist_ok=True)
    with exclusive(base):
        stats = {
            "day": dt.datetime.now(ZoneInfo(str(config.get("zone") or "Asia/Shanghai")))
            .date()
            .isoformat(),
            "kind": config.get("kind", "manual"),
            "phase": "检查中",
            "scanned": 0,
            "matched": 0,
            "attempts": 0,
            "complete": 0,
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
            if not config["dry"] and config.get("kind") not in (
                "restore",
                "batch",
                "verify",
            ):
                history(base, stats)


def scan(base, cfg, available, roots, server, stop, stats):
    log = partial(record, base)
    dry = cfg["dry"]
    kind = cfg.get("kind", "manual")
    limit = int(cfg.get("limit") or 0)
    fields = set(cfg.get("fields", ["title", "plot", "image"])) & set(meta.FIELDS)
    if not fields:
        raise ValueError("请至少选择一个字段")
    target = {s.strip() for s in (cfg.get("target") or "").split("|") if s.strip()}
    select_season, select_episode = selection(cfg, target)
    scope = scope_id(server, roots)
    queue_file = base / f"queue-{scope}.json"
    state = read(queue_file)
    jobs = state.setdefault("jobs", {})
    stats["pending"] = len(jobs)
    ignored = state.setdefault("ignored", {})
    catalog = meta.Catalog(base / "catalog", kind in ("retry", "manual"))
    stats["sources"] = catalog.counts
    start = time.time()
    changed = {}
    instance = digest(str(server.get("host", "")).encode())[:24]
    api = client(server)
    mapped = list(bindings(api("Library/VirtualFolders"), available, roots))
    if set(roots) != {m[3] for m in mapped}:
        raise ValueError("未找到对应 Emby 库，请检查挂载路径")

    def persist():
        if not dry:
            stats["pending"] = len(jobs)
            save(queue_file, state)

    def mark(x):
        jobs[x["Id"]] = {
            "refresh": True,
            "identity": identity(x),
            "due": time.time() + 300,
        }
        persist()

    if kind in ("restore", "batch", "verify"):
        if kind == "verify":
            good = bad = 0
            for folder, info in backups(base):
                if stop():
                    break
                if info.get("server") != instance or not any(
                    Path(info["path"]).is_relative_to(root) for root in roots
                ):
                    continue
                try:
                    srcfile = folder / Path(info["path"]).name
                    if not info["created"] and (
                        srcfile.is_symlink()
                        or digest(srcfile.read_bytes()) != info["original"]
                    ):
                        raise ValueError
                    good += 1
                except (OSError, ValueError, KeyError):
                    bad += 1
                    log(f"备份损坏：{folder.name}")
            pending = len(list((base / "backup").glob("*/pending.json")))
            log(f"备份校验：原件通过 {good}，损坏 {bad}，中断待检查 {pending}")
            stats.update(scanned=good + bad, failed=bad)
            return {}
        if dry:
            raise ValueError("请关闭试跑后再恢复")
        if kind == "batch":
            tokens = [
                folder.name
                for folder, info in backups(base)
                if info.get("batch") == cfg.get("_batch")
                and info.get("server") == instance
                and any(Path(info["path"]).is_relative_to(root) for root in roots)
            ]
            if not tokens or tokens != cfg.get("_tokens"):
                raise ValueError("备份已变化")
            for token in tokens:
                if stop():
                    return {}
                restore(base, api, token, roots, mapped, instance, mark, verify=True)
            for token in tokens:
                if stop():
                    return {}
                ident = restore(base, api, token, roots, mapped, instance, mark)
                jobs.pop(ident, None)
                stats["scanned"] += 1
                persist()
                log("已恢复 #" + ident)
            return {}
        ident = restore(base, api, cfg.get("backup"), roots, mapped, instance, mark)
        jobs.pop(ident, None)
        persist()
        log("已恢复 #" + ident)
        return {}

    mappings = review.mappings(cfg.get("mapping"))
    if not dry:
        cleanup(base, int(cfg.get("retention") or 0), instance, roots)
    candidates = []
    visited = set()
    selected_series = set()
    shows = {}
    seasons = OrderedDict()
    batch_id = str(time.time_ns())
    paused = state.setdefault("paused", {})
    checkfile = base / f"checkpoint-{scope}.json"
    cache = read(checkfile) if checkfile.is_file() else {}
    entries = cache.setdefault("entries", {})
    if cache.get("interrupted") and not dry:
        log("继续上次扫描，重新核对文件变化")
    cache["interrupted"] = True
    discovery = {}
    issues = {}
    previews = []
    checked = set()
    scanned_ids = set()
    counted = set()
    group = cfg.get("_group")
    wanted = {
        k
        for k, j in jobs.items()
        if (not group or j.get("group") == group)
        and (not cfg.get("_ids") or k in cfg["_ids"])
        and (j.get("group") not in paused or j.get("refresh"))
        and (kind == "retry" or j["due"] <= start)
    }
    if kind in ("scheduled", "full", "due") and cfg.get("retry", True):
        wanted = retry_batch({k: jobs[k] for k in wanted}, start)
    paths = {Path(v) for v in cfg.get("_paths", [])} if kind == "transfer" else set()
    remaining = paths.copy()
    restricted = kind in ("retry", "due")
    if restricted and not wanted:
        persist()
        return {}
    zone = ZoneInfo(str(cfg.get("zone") or "Asia/Shanghai"))
    today = dt.datetime.now(zone).date()
    days = int(cfg.get("days") or 0)
    cutoff = today - dt.timedelta(days=min(days, 365000)) if days else None
    if kind == "transfer" and paths:
        cutoff = None
    if kind == "transfer" and not paths:
        cutoff = today - dt.timedelta(days=2)
    elif kind == "scheduled" and cfg.get("incremental", True) and state.get("last"):
        cursor = dt.datetime.fromtimestamp(state["last"], zone).date() - dt.timedelta(
            days=1
        )
        cutoff = max(cutoff, cursor) if cutoff else cursor
    log(("试跑 " if dry else "开始 ") + kind)
    inventory = not target and not cutoff and kind in ("manual", "full", "scheduled")

    def snapshot(done=False):
        if not dry and not restricted and kind != "transfer":
            cache["interrupted"] = not done
            if done and inventory:
                cache["entries"] = {
                    k: v for k, v in entries.items() if k in scanned_ids
                }
            save(checkfile, cache)
        if inventory and done:
            state["inventory"] = discovery
            state["duplicates"] = review.duplicates(discovery)
            state["checked_at"] = start
            if not dry and counted:
                for removed in review.reconcile(jobs, scanned_ids, start, api):
                    log(f"#{removed} 两轮检查均已移出媒体库，清理失效重试")
        if previews or issues or inventory:
            save(
                base / f"preview-{scope}.json",
                {
                    "changes": previews[-150:],
                    "issues": issues,
                    "dry": dry,
                    "time": start,
                    "inventory": discovery if inventory and done else {},
                    "duplicates": review.duplicates(discovery)
                    if inventory and done
                    else [],
                },
            )

    for lib, remote, local, root in mapped:
        if stop():
            snapshot()
            return {}
        if paths and not any(v.is_relative_to(root) for v in remaining):
            continue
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
                    snapshot()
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
                group_id = str(x.get("SeriesId") or ident)
                scanned_ids.add(ident)
                mapped_video = (
                    translate(x.get("Path", ""), remote, local, root)
                    if inventory
                    else None
                )
                if mapped_video and ident not in counted:
                    counted.add(ident)
                    review.record_item(discovery, x, ident)
                if (group_id in ignored or group_id in paused) and not jobs.get(
                    ident, {}
                ).get("refresh"):
                    continue
                if paths:
                    if not remaining:
                        break
                    raw_path = Path(x.get("Path") or "")
                    if (
                        not raw_path.is_relative_to(remote)
                        or local / raw_path.relative_to(remote) not in remaining
                    ):
                        continue
                if (
                    kind == "full"
                    and ident in jobs
                    and jobs[ident].get("group") == group_id
                    and x["Type"] == "Episode"
                ):
                    jobs[ident].update(
                        season=x.get("ParentIndexNumber"), episode=x.get("IndexNumber")
                    )
                created = meta.date(x.get("DateCreated"))
                if cutoff and not restricted:
                    if not created:
                        stats["skipped"] += 1
                        log(f"#{ident} 跳过：入库日期无效，全量检查可处理")
                        continue
                    if dt.date.fromisoformat(created) < cutoff:
                        break
                if (
                    (
                        kind in ("scheduled", "transfer")
                        or (kind == "full" and cfg.get("retry", True))
                    )
                    and ident in jobs
                    and ident not in wanted
                ):
                    continue
                if target and (x.get("SeriesName") or x.get("Name")) not in target:
                    continue
                if select_season is not None and (
                    x.get("Type") != "Episode"
                    or x.get("ParentIndexNumber") != select_season
                    or (
                        select_episode is not None
                        and x.get("IndexNumber") != select_episode
                    )
                ):
                    continue
                video = (
                    mapped_video
                    if inventory
                    else translate(x.get("Path", ""), remote, local, root)
                )
                if not video:
                    continue
                if select_season is not None:
                    selected_series.add(group_id)
                    if len(selected_series) > 1:
                        raise ValueError("所选范围有同名剧，请用文件夹限定到单部作品")
                remaining.discard(video)
                visited.add(ident)
                stats["scanned"] += 1
                if stats["scanned"] % 100 == 0:
                    report(base, stats)
                if jobs.get(ident, {}).get("refresh"):
                    candidates.append((x, video, None))
                    continue
                if x["Type"] == "Episode":
                    x.pop("_episode_hint", None)
                    x.pop("_verified_series", None)
                marker = (
                    review.signature(x, video)
                    if not restricted and not dry and kind != "transfer"
                    else None
                )
                previous = entries.get(ident, {})
                if (
                    not dry
                    and not restricted
                    and kind != "transfer"
                    and previous.get("signature") == marker
                    and start - previous.get("at", 0) < 86400
                    and not jobs.get(ident)
                    and previous.get("map") == mappings.get(group_id)
                    and previous.get("file")
                    and previous.get("digest")
                ):
                    stats["cached"] = stats.get("cached", 0) + 1
                    need = fields.intersection(previous["missing"])
                    if need:
                        if "hint" in previous:
                            x["_episode_hint"] = previous["hint"]
                        candidates.append(
                            (
                                x,
                                video,
                                (
                                    video.parent / previous["file"],
                                    previous["digest"],
                                    need,
                                ),
                            )
                        )
                    else:
                        stats["skipped"] += 1
                    continue
                if stats["scanned"] % 300 == 0 and not dry and not restricted:
                    save(checkfile, cache)
                try:
                    info = inspect(x, video, cfg.get("create", False))
                except EpisodeConflict as conflict:
                    stats["skipped"] += 1
                    issues[ident] = f"{x.get('SeriesName', '')} #{ident} · {conflict}"
                    log(f"#{ident} 跳过：{conflict}")
                    if ident in jobs:
                        jobs[ident].update(
                            retry(jobs[ident], start, str(conflict), item=x)
                        )
                    continue
                except ValueError, OSError, KeyError, ET.ParseError, TypeError:
                    info = None
                if not info:
                    if x["Type"] == "Episode" and (
                        not x.get("IndexNumber") or not x.get("ParentIndexNumber")
                    ):
                        issues[ident] = (
                            f"{x.get('SeriesName', '')} #{ident} · 季集编号为空或为零，请手动核对特辑"
                        )
                    if ident in jobs:
                        jobs[ident].update(
                            retry(jobs[ident], start, "编号或文件异常", item=x)
                        )
                    stats["skipped"] += 1
                    log(f"#{ident} 跳过：文件、锁定或编号检查未通过")
                    continue
                entries[ident] = {
                    "signature": marker,
                    "missing": sorted(info[2]),
                    "at": start,
                    "file": info[0].name,
                    "digest": digest(info[1]) if info[1] is not None else None,
                    "map": mappings.get(group_id),
                }
                if "_episode_hint" in x:
                    entries[ident]["hint"] = x["_episode_hint"]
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
    if paths:
        cfg["_unseen"] = [
            str(v) for v in remaining if any(v.is_relative_to(r) for r in roots)
        ]
    if restricted:
        for ident in wanted - visited:
            jobs[ident].update(retry(jobs[ident], start, "暂不可访问"))
            log(f"#{ident} 暂不可访问，延后重试")
    stats.update(total=len(candidates), phase="补全中")
    report(base, stats)
    began = last_report = time.monotonic()
    key = cfg.get("_key", "")
    for i, (x, video, info) in enumerate(candidates):
        if stop():
            break
        if limit and len(changed) >= limit:
            if kind == "transfer":
                cfg["_deferred"] = [str(v) for _, v, _ in candidates[i:]]
            break
        ident = x["Id"]
        job = jobs.get(ident, {})
        reason = "暂无匹配资料"
        labels = {}
        missing = set()
        errors = len(catalog.events)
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
                    jobs.pop(ident, None)
                log(tag + (" 试跑：待刷新" if dry else " 已补发刷新"))
                if dry or not job.get("remaining"):
                    continue
                # 正文已提交，补发刷新后重新核对文件，只补仍缺的字段。
                job = {}
                info = inspect(x, video, cfg.get("create", False))
                if not info:
                    raise ValueError("文件变化")
                f, raw, missing = info
                missing.intersection_update(fields)
                if not missing:
                    continue
                info = (f, digest(raw) if raw is not None else None, missing)
            stats["attempts"] += 1
            f, expected, missing = info
            if (
                f not in (video.with_suffix(".nfo"), video.parent / "movie.nfo")
                or f.is_symlink()
                or f.resolve() != f
            ):
                raise ValueError("路径变化")
            raw = f.read_bytes() if expected is not None else None
            if expected is not None and digest(raw) != expected:
                raise ValueError("文件变化")
            if x["Type"] == "Movie":
                values, labels = meta.movie(x, missing, key, catalog)
            else:
                sid = x.get("SeriesId", "")
                season = x["ParentIndexNumber"]
                if not str(sid).isdigit():
                    raise ValueError("剧集编号无效")
                if (
                    sid not in mappings
                    and "_episode_hint" not in x
                    and not (missing - set(meta.local_values(x, missing)))
                ):
                    values = meta.local_values(x, missing)
                    labels = dict.fromkeys(values, "Emby")
                else:
                    if sid not in shows:
                        show = api(
                            Ids=sid,
                            IncludeItemTypes="Series",
                            Fields=FIELDS + ",People,ExternalUrls",
                        )[0]
                        if show["Id"] != sid:
                            raise ValueError("剧集不匹配")
                        if sid in mappings:
                            original = str((show.get("ProviderIds") or {}).get("Tmdb"))
                            show = {
                                **show,
                                "ProviderIds": {"Tmdb": mappings[sid]},
                                "_original": original,
                            }
                        shows[sid] = show
                    if (sid, season) not in seasons:
                        seasons[sid, season] = meta.Season(
                            shows[sid], season, key, int(cfg.get("workers", 2))
                        )
                        seasons[sid, season].catalog = catalog
                        if len(seasons) > 32:
                            seasons.popitem(last=False)
                    if sid in mappings:
                        if "_episode_hint" not in x:
                            x["_episode_hint"] = str(
                                (x.get("ProviderIds") or {}).get("Tmdb") or ""
                            )
                        log(f"{tag} 使用人工映射 {sid} → TMDB {mappings[sid]}")
                    if "_episode_hint" in x:
                        log(tag + " 缺少分集编号，按剧集和季集核对 TMDB")
                    values, labels = seasons[sid, season].resolve(x, missing)
                    reason = seasons[sid, season].reason or reason
                    rows = seasons[sid, season].rows.get("TMDB API")
                    if rows and (sid, season) not in checked:
                        checked.add((sid, season))
                        review.prioritize(
                            jobs,
                            sid,
                            season,
                            rows,
                            state.setdefault("verified", {}),
                            start,
                        )
                    if review.anomalies(reason):
                        issues[ident] = f"{tag} · {reason}"
            if (
                len(catalog.events) > errors
                and reason not in ("分集编号不符", "剧集编号不符")
                and "错位" not in reason
            ):
                reason = catalog.events[-1]
            if stop():
                break
            if not values:
                jobs[ident] = retry(job, start, reason, missing - set(labels), x)
                stats["skipped"] += 1
                log(
                    tag
                    + " "
                    + reason
                    + " · "
                    + "/".join(meta.LABELS[k] for k in sorted(missing))
                )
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
                    batch_id,
                )
            if missing - set(labels):
                jobs[ident] = retry(job, start, reason, missing - set(labels), x)
            else:
                jobs.pop(ident, None)
                stats["complete"] += 1
            for source in labels.values():
                catalog.add(source, "written")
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
            previews.append(tag + " · " + "；".join(changes))
            log(tag + (" 试跑 " if dry else " 已提交 ") + "；".join(changes))
        except Exception as exc:  # noqa: BLE001 - 单条来源异常不应打断整库
            stats["failed"] += 1
            image_error = isinstance(exc, ThumbnailWriteError)
            if image_error:
                labels.pop("image", None)
                log(tag + " 剧照写入失败")
            if jobs.get(ident, {}).get("refresh"):
                jobs[ident].update(
                    retry(
                        job,
                        start,
                        "剧照写入失败" if image_error else "刷新失败",
                        missing - set(labels),
                        x,
                    )
                )
                if info and missing - set(labels):
                    jobs[ident]["remaining"] = True
                log(tag + " 已写入，刷新待重试 " + type(exc).__name__)
            else:
                jobs[ident] = retry(
                    job,
                    start,
                    "剧照写入失败"
                    if image_error
                    else "编号或文件异常"
                    if isinstance(exc, (ValueError, OSError))
                    else "处理失败",
                    missing,
                    x,
                )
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
            if (
                i % 20 == 0
                or time.monotonic() - last_report >= 2
                or i + 1 == len(candidates)
            ):
                report(base, stats)
                last_report = time.monotonic()
    else:
        if kind in ("scheduled", "full") and not stop() and not target:
            state["last"] = start
    snapshot(not stop())
    persist()
    return changed
