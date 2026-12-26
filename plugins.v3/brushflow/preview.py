"""只读容量预演。此模块不持有下载器、站点或写入接口。"""
from collections.abc import Mapping, Sequence
from pathlib import Path

from .models import ReclaimEvidence


def sample_upload(record, uploaded, now):
    """刷新实时统计前保留一个成熟基线和一个待成熟样本，计数回退时重新计时。"""
    at, previous = record.get("sample_at"), record.get("uploaded")
    if type(uploaded) is not int or uploaded < 0:
        record.pop("sample_at", None)
        record.pop("upload_samples", None)
        return
    samples = []
    if (type(at) is int and 0 <= now - at <= 86400
            and type(previous) is int and 0 <= previous <= uploaded):
        samples = record.get("upload_samples") or [[at, previous]]
    if not samples or now - samples[-1][0] >= 900:
        samples = samples[-1:] + [[now, uploaded]]
    record.update(sample_at=now, upload_samples=samples)


def _baseline(record, now):
    """兼容只有最近一次采样的旧记录，预演不修改持久记录。"""
    for at, count in reversed(record.get("upload_samples", [])):
        if 900 <= now - at <= 86400:
            return at, count
    return record.get("sample_at") or 0, record.get("uploaded")


def _files(key, item, get_files):
    """只展开下载器清单，拒绝不完整的清单及不能还原为本地路径的布局。"""
    base = Path(item["save_path"])
    root = Path(item["content_path"])
    files = get_files(key)
    if not base.is_absolute() or not isinstance(files, Sequence) or not files:
        raise ValueError
    paths = set()
    total = 0
    for index, row in enumerate(files):
        if (not isinstance(row, Mapping) or type(row.get("index")) is not int or row["index"] != index
                or type(row.get("size")) is not int or row["size"] < 0 or not isinstance(row.get("name"), str)):
            raise ValueError
        name = Path(row["name"])
        path = base / name
        if (name.is_absolute() or ".." in name.parts or path == root
                or not path.is_relative_to(root) or path in paths):
            raise ValueError
        paths.add(path)
        total += row["size"]
        yield path, row["size"]
    if type(item.get("total_size")) is not int or total != item["total_size"]:
        raise ValueError


def _shared(live, get_files, candidates):
    """一次索引所有内容根。按各文件实际目标向上查找引用，不递归扫描媒体库。"""
    roots, owners, blocked = {}, {}, set()
    try:
        for key, item in live.items():
            path = Path(item["content_path"])
            if not path.is_absolute():
                raise ValueError
            root = path.resolve(strict=True)
            roots[key] = root
            if root in owners:
                blocked.update((key, owners[root]))
            owners[root] = key

        def check(key, target):
            for parent in (target, *target.parents):
                owner = owners.get(parent)
                if owner is not None and owner != key:
                    blocked.update((key, owner))

        for key, root in roots.items():
            check(key, root)
            if root.is_file():
                continue
            if not root.is_dir() or get_files is None:
                raise ValueError
            children = {}
            for path, size in _files(key, live[key], get_files):
                target = path.resolve(strict=True)
                if not target.is_file():
                    raise ValueError
                check(key, target)
                if key in candidates and key not in blocked:
                    stat = target.stat()
                    if target != path or not path.is_relative_to(root) or stat.st_nlink != 1 or stat.st_size != size:
                        blocked.add(key)
                        continue
                    while path != root:
                        children.setdefault(path.parent, set()).add(path)
                        path = path.parent
            # 仅核对候选清单涉及的目录。遇到未列出的附件或链接就保留，不进入额外子树。
            if key in candidates and key not in blocked and any(
                set(folder.iterdir()) != expected for folder, expected in children.items()
            ):
                blocked.add(key)
    except Exception:
        # 下载器异常或某一份清单缺失，无法证明其他路径独占。
        return set(candidates)
    return blocked


def _unlinked(root: str, content: str, expected: int) -> bool:
    """目录的逐文件检查由共享索引完成。"""
    if not root or not content:
        return False
    try:
        base, path = Path(root), Path(content)
        if (not base.is_absolute() or not path.is_relative_to(base) or path == base
                or path.resolve(strict=True) != path or ".." in path.parts):
            return False
        if path.is_dir():
            return True
        stat = path.stat()
        return path.is_file() and stat.st_nlink == 1 and stat.st_size == expected
    except (OSError, RuntimeError, ValueError):
        return False


def protection(task, record: dict, live: dict, proof: ReclaimEvidence | None, now: int) -> str:
    """返回不能参与预演的原因，缺少任何必要证据时保留。"""
    if not proof or not proof.exclusive or not 0 <= now - proof.checked_at <= 300:
        return "缺少近期独占与考核证据"
    if record.get("task_id") != task.id or record.get("site") != task.site_id or not record.get("strict_owned"):
        return "接管或归属未知"
    if proof.duty != "released" and (
        task.site_hr_active or record.get("site_hr_active") or record.get("hit_and_run") is not False
    ):
        return "考核未解除"
    if (live.get("tags") != task.brush_tag or (live.get("category") or "") != (task.qb_category or "")
            or task.brush_tag in {tag.strip() for tag in (task.delete_except_tags or "").split(",")}):
        return "共享或排除标签"
    if live.get("progress") != 1 or live.get("state") not in {"stalledUP", "stoppedUP", "pausedUP"}:
        return "未完成或活跃"
    if live.get("upspeed") != 0 or not 0 < (live.get("completion_on") or 0) <= now - 86400:
        return "新种或正在上传"
    if not 0 < (live.get("last_activity") or 0) <= now - 3600:
        return "近期活跃或活动时间未知"
    at, count = _baseline(record, now)
    if not 900 <= now - at <= 86400:
        return "缺少近期上传快照"
    if (type(count) is not int or type(record.get("uploaded")) is not int or type(live.get("uploaded")) is not int
            or not 0 <= count <= record["uploaded"] <= live["uploaded"]):
        return "上传计数不可比"
    if not _unlinked(task.save_path, live.get("content_path"), record["size"]):
        return "文件共享、链接或路径无法核对"
    return ""


def plan_reclaim(task, records, live, evidence, deficit, now, *, protected=(), get_files=None):
    """先按最近单位体积上传速率选取，满足缺口即停止，移除多余项。"""
    result = {"deficit": deficit, "selected": [], "protected": {}, "freed": 0}
    if not deficit:
        return dict(result, reason="容量充足")
    candidates = {}
    eligible = []
    for key, record in records.items():
        if record.get("deleted"):
            continue
        if key in protected:
            result["protected"][key] = "其他任务仍保护或归属未知"
            continue
        item = live.get(key, {})
        reason = protection(task, record, item, evidence.get(key), now)
        if reason:
            result["protected"][key] = reason
        else:
            candidates[key] = record
    shared = _shared(live, get_files, candidates) if candidates else set()
    for key, record in candidates.items():
        if key in shared:
            result["protected"][key] = "文件路径共享或未知"
            continue
        item = live[key]
        size = record["size"]
        at, count = _baseline(record, now)
        rate = (item["uploaded"] - count) / size / (now - at)
        eligible.append(dict(hash=key, size=size, rate=rate))
    for row in sorted(eligible, key=lambda item: (item["rate"], item["size"], item["hash"])):
        result["selected"].append(row)
        result["freed"] += row["size"]
        if result["freed"] >= deficit:
            break
    if result["freed"] < deficit:
        return dict(result, selected=[], freed=0, reason="合格容量不足")
    for row in reversed(result["selected"].copy()):
        if result["freed"] - row["size"] >= deficit:
            result["selected"].remove(row)
            result["freed"] -= row["size"]
    return dict(result, reason="仅预演")
