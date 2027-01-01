"""只允许逐个解除已确认的本地媒体库目录项。"""

import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

VIDEO = frozenset(
    [
        ".mkv",
        ".mp4",
        ".avi",
        ".mov",
        ".m4v",
        ".wmv",
        ".flv",
        ".ts",
        ".m2ts",
        ".mpg",
        ".mpeg",
        ".webm",
        ".rmvb",
        ".m2v",
        ".asf",
        ".vob",
        ".ogm",
    ]
)


class Blocked(Exception):
    """可安全展示给管理员的停止原因。"""


def absolute(value):
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or "\0" in value:
        raise Blocked("路径必须是本地绝对路径")
    path = Path(value)
    if ".." in path.parts or path == Path("/"):
        raise Blocked("禁止根目录或路径越界")
    return path


def mappings(text):
    result = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        left, sep, right = line.partition("=>")
        if not sep or "=>" in right:
            raise Blocked("路径映射应为 Plex目录 => MP目录")
        source = absolute(left.strip())
        if source in result:
            raise Blocked("Plex 映射目录重复")
        result[source] = absolute(right.strip())
    return sorted(result.items(), key=lambda pair: len(pair[0].parts), reverse=True)


def translate(value, rules):
    path = absolute(value)
    for source, target in rules:
        if path.is_relative_to(source):
            return str(target / path.relative_to(source))
    return str(path)


@contextmanager
def directory(path):
    """逐层打开目录，拒绝跟随任意一层符号链接。"""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for name in path.parts[1:]:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Volume:
    root: str
    device: int
    inode: int
    total: int
    free: int

    @property
    def identity(self):
        return self.device, self.inode

    def over(self, limit):
        return (self.total - self.free) * 100 > limit * self.total


def measure(root):
    path = absolute(root)
    with directory(path) as fd:
        info = os.fstat(fd)
        fs = os.fstatvfs(fd)
    if fs.f_blocks <= 0 or fs.f_frsize <= 0 or not 0 <= fs.f_bavail <= fs.f_blocks:
        raise Blocked("卷容量未知")
    return Volume(str(path), info.st_dev, info.st_ino, fs.f_blocks * fs.f_frsize, fs.f_bavail * fs.f_frsize)


def volumes(roots):
    result, unavailable = {}, []
    for root in sorted(set(roots)):
        try:
            volume = measure(root)
            result[volume.root] = volume
        except (OSError, Blocked):
            unavailable.append(root)
    return result, unavailable


def disk_rows(mounts, limit):
    groups = {}
    for volume in mounts.values():
        row = groups.setdefault(
            str(volume.device),
            {
                "roots": [],
                "device": volume.device,
                "total": volume.total,
                "free": volume.free,
                "percent": round(100 * (volume.total - volume.free) / volume.total, 2),
                "over": limit is not None and volume.over(limit),
            },
        )
        row["roots"].append(volume.root)
    return list(groups.values())


def root_for(path, mounts):
    matches = [root for root in mounts if path.is_relative_to(root)]
    if not matches:
        raise Blocked("文件不在所选媒体库")
    return mounts[max(matches, key=len)]


def fingerprint(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def hard_link_sources(dest, sources):
    """用当前目录项的设备号与 inode 确认原件，拒绝符号链接和同一目录项的别名。"""
    target = absolute(dest)
    matched = set()
    with directory(target.parent) as target_fd:
        item = os.stat(target.name, dir_fd=target_fd, follow_symlinks=False)
        if not stat.S_ISREG(item.st_mode) or item.st_nlink < 2:
            return matched
        for source_path in sources:
            try:
                source = absolute(source_path)
                with directory(source.parent) as source_fd:
                    src = os.stat(source.name, dir_fd=source_fd, follow_symlinks=False)
                    same_entry = source.name == target.name and os.path.samestat(
                        os.fstat(source_fd), os.fstat(target_fd)
                    )
                    if stat.S_ISREG(src.st_mode) and os.path.samestat(src, item) and not same_entry:
                        matched.add(source_path)
            except (Blocked, OSError):
                # 已移除或不可访问的历史原件不能作为证据。
                continue
    return matched


def inspect_file(
    record, mounts, downloads, *, expected=None, remove=False, absent=False, require_hardlink=True
):
    """重新打开父目录，核实挂载卷和路径，再验证文件身份或确认文件缺失。"""
    path = absolute(record.dest)
    volume = root_for(path, mounts)
    if path.suffix.lower() not in VIDEO or path == Path(volume.root):
        raise Blocked("不是支持的剧集视频")
    if any(path.is_relative_to(root) for root in downloads):
        raise Blocked("目标落在下载目录")
    if record.src == str(path) or not record.src:
        raise Blocked("无法区分原件与库文件")
    if measure(volume.root).identity != volume.identity:
        raise Blocked("媒体库挂载已变化")
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(directory(path.parent))
        except FileNotFoundError:
            if absent and measure(volume.root).identity == volume.identity:
                return None, 0, volume
            raise
        if os.fstat(fd).st_dev != volume.device:
            raise Blocked("文件目录所在磁盘不符")
        try:
            item = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            if absent:
                return None, 0, volume
            raise
        if absent:
            raise Blocked("库文件重新出现，需重新核对")
        if not stat.S_ISREG(item.st_mode) or item.st_dev != volume.device:
            raise Blocked("文件类型或所在磁盘不符")
        stamp = fingerprint(item)
        if expected is not None and stamp != expected:
            raise Blocked("文件已被替换或修改")
        if require_hardlink or remove:
            if not record.local_source or item.st_nlink < 2:
                raise Blocked("库文件不是可核实的本地硬链接")
            source = absolute(record.src)
            try:
                source_fd = stack.enter_context(directory(source.parent))
                src = os.stat(source.name, dir_fd=source_fd, follow_symlinks=False)
            except OSError as exc:
                raise Blocked("无法核实硬链接的下载原件") from exc
            if not stat.S_ISREG(src.st_mode) or not os.path.samestat(src, item):
                raise Blocked("库文件与下载原件不是同一硬链接")
            if source.name == path.name and os.path.samestat(os.fstat(source_fd), os.fstat(fd)):
                raise Blocked("目标与原件是同一个目录项")
        if remove:
            latest = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            original = os.stat(source.name, dir_fd=source_fd, follow_symlinks=False)
            if (
                expected is None
                or fingerprint(latest) != expected
                or latest.st_nlink < 2
                or not os.path.samestat(latest, original)
            ):
                raise Blocked("删除前硬链接或下载原件发生变化")
            os.unlink(path.name, dir_fd=fd)
            try:
                os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise Blocked("删除后目标仍存在")
        return stamp, item.st_nlink, volume
