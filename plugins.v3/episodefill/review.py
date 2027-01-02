"""季集核对、缺项汇总与重试队列维护。只保存编号、摘要及展示所需信息。"""

import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from . import sources


def mappings(value):
    result = {}
    for line in (value or "").splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"\s*([1-9]\d{0,14})\s*=\s*([1-9]\d{0,10})\s*", line)
        if not match or match[1] in result:
            raise ValueError("映射须为 Emby 剧集编号=TMDB 剧集编号，每剧一行")
        result[match[1]] = match[2]
    return result


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()
    ).hexdigest()[:32]


def stamp(path):
    try:
        stat = path.lstat()
        return (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    except FileNotFoundError:
        return None


def signature(x, video):
    """目录变化可使外置剧照、电影 NFO 或硬链接状态失效。"""
    return fingerprint(
        [
            x,
            stamp(video),
            stamp(video.parent),
            stamp(video.with_suffix(".nfo")),
            stamp(video.parent / "movie.nfo") if x["Type"] == "Movie" else None,
        ]
    )


def compare(item, rows):
    """集序候选至少需要两项独立证据，时长相近本身不作匹配。"""
    n = item["IndexNumber"]
    title = (item.get("Name") or "").strip()
    if sources.generic(title) or title == Path(item["Path"]).stem:
        title = ""
    date = (item.get("PremiereDate") or "")[:10]
    minutes = (item.get("RunTimeTicks") or 0) / 600000000

    def score(row):
        runtime = row[5] if len(row) > 5 else None
        if minutes and runtime and abs(minutes - runtime) > max(3, runtime * 0.1):
            return -1
        return sum(
            (
                bool(title and row[0].strip() == title),
                bool(date and row[3] == date),
                bool(minutes and runtime and abs(minutes - runtime) <= 2),
            )
        )

    matches = [i for i, row in rows.items() if score(row) >= 2]
    if n not in rows:
        msg = f"季集错位：本地第 {n} 集，来源共 {len(rows)} 集"
        if len(matches) == 1:
            msg += f"，候选第 {matches[0]} 集，请核对"
        return msg
    if score(rows[n]) < 0:
        return "时长不符，请检查剪辑版本"
    if matches and n not in matches:
        return "集序疑似错位，候选第 " + "/".join(map(str, matches[:4])) + " 集"
    return ""


def anomalies(reason):
    return any(
        k in reason for k in ("编号", "错位", "时长", "季集", "冲突", "重复", "映射")
    )


def record_item(data, x, ident):
    group = str(x.get("SeriesId") or ident)
    name = x.get("SeriesName") or x.get("Name") or group
    row = data.setdefault(
        group,
        dict(
            name=name,
            total=0,
            fields=Counter(),
            missing=0,
            series=x["Type"] == "Episode",
        ),
    )
    row["total"] += 1
    missing = []
    if not x.get("Name") or (
        x["Type"] == "Episode"
        and (sources.generic(x["Name"]) or x["Name"] == Path(x["Path"]).stem)
    ):
        missing.append("title")
    if not (x.get("Overview") or "").strip():
        missing.append("plot")
    if not x.get("PremiereDate"):
        missing.append("date")
    if not x.get("ImageTags", {}).get("Primary"):
        missing.append("image")
    row["fields"].update(missing)
    row["missing"] += bool(missing)


def duplicates(data):
    names = defaultdict(list)
    for group, row in data.items():
        if row["series"]:
            names[re.sub(r"[\W_]+", "", row["name"]).casefold()].append(group)
    return [
        f"疑似重复剧集：{data[ids[0]]['name']} · Emby " + " / ".join(ids)
        for ids in names.values()
        if len(ids) > 1
    ]


def reconcile(jobs, seen, now, api):
    """两轮间隔至少一天的完整盘点均缺失，再向 Emby 单独复核；不清理待刷新任务。"""
    absent = []
    for ident, job in jobs.items():
        if ident in seen:
            job.pop("absent_since", None)
        elif (
            not job.get("refresh")
            and ident.isdigit()
            and now - job.setdefault("absent_since", now) >= 86400
        ):
            absent.append(ident)
    removed = []
    for start in range(0, len(absent), 80):
        batch = absent[start : start + 80]
        found = {str(i["Id"]) for i in api(Ids=",".join(batch), Fields="Path")}
        for ident in batch:
            if ident not in found:
                jobs.pop(ident)
                removed.append(ident)
    return removed


def prioritize(jobs, group, season, rows, signatures, now):
    """比较已查询季的元数据指纹，资料更新后优先复查受影响的集。"""
    key = f"{group}/{season}"
    current = {str(n): fingerprint(row) for n, row in rows.items()}
    if not current:
        return
    old = signatures.get(key)
    signatures[key] = current
    if old is None:
        return
    for job in jobs.values():
        n = str(job.get("episode"))
        if (
            job.get("group") == group
            and job.get("season") == season
            and n in current
            and current[n] != old.get(n)
            and not job.get("refresh")
        ):
            job["due"] = min(now - 1, job["due"])
            job["priority"] = True


def filtered(jobs, query, field):
    """按作品名、Emby 编号、季集和缺项筛选。"""
    query = (query or "").strip().casefold()

    def keep(key, j):
        tag = f"S{int(j.get('season') or 0):02}E{int(j.get('episode') or 0):02}"
        return (
            query
            in f"{key} {j.get('group', '')} {j.get('name', '')} {tag} {j.get('reason', '')}".casefold()
            and (
                not field
                or field in j.get("missing", [])
                or (field == "conflict" and anomalies(j.get("reason", "")))
            )
        )

    return {k: j for k, j in jobs.items() if keep(k, j)}
