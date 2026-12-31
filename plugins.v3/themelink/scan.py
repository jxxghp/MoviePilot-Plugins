"""Match local shows by shared episode inodes. Standalone invocation is preview only."""
import os
import re
import stat
from pathlib import Path
from collections import defaultdict, Counter

SOURCE = ""
LIBRARY = ""
VIDEO = set(".mkv .mp4 .avi .mov .ts .m2ts .wmv .flv .webm .m4v .mpg .mpeg".split())
THEME = "theme.mp3"


def identity(path):
    st = path.lstat()
    if stat.S_ISREG(st.st_mode) and st.st_size and st.st_ino:
        return st.st_dev, st.st_ino


def fail(error):
    raise error


def walk(root, stopped):
    for base, dirs, names in os.walk(root, onerror=fail, followlinks=False):
        if stopped():
            raise InterruptedError("任务已停止")
        base = Path(base)
        dirs[:] = [d for d in dirs if not d.startswith((".", "@", "#"))
                   and stat.S_ISDIR((base / d).lstat().st_mode)]
        yield base, names


def scan(source=SOURCE, library=LIBRARY, preview=True, report=print, stopped=lambda: False, movie=False):
    """Collect all matches before writing so conflicting candidates cannot win by order."""
    src, lib = Path(source), Path(library)
    for root in (src, lib):
        if not root.is_absolute() or root == root.parent or root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError(f"请检查目录或符号链接 {root}")
    if src.is_relative_to(lib) or lib.is_relative_to(src):
        raise ValueError("源与媒体库不能重叠")
    songs, episodes = {}, defaultdict(list)
    counts = Counter()
    for base, names in walk(src, stopped):
        if base == src:
            continue
        song = base / THEME
        if THEME in names and (key := identity(song)):
            songs[base] = key
        owner = next((p for p in (base, *base.parents) if p in songs), None)
        if owner:
            for name in names:
                path = base / name
                if path.suffix.lower() in VIDEO and (key := identity(path)):
                    episodes[key].append((owner, path))
    counts["源主题曲"] = len(songs)
    targets, owners = defaultdict(dict), defaultdict(set)
    if episodes:
        for base, names in walk(lib, stopped):
            parts = base.relative_to(lib).parts
            if movie:
                if len(parts) != 2:
                    continue
                show = base
            elif len(parts) == 3 and re.fullmatch(r"season\s*\d+|specials", base.name, re.I):
                show = base.parent
            elif len(parts) == 2 and not re.fullmatch(r"season\s*\d+|specials", base.name, re.I):
                show = base
            else:
                continue
            for name in names:
                video = base / name
                if video.suffix.lower() not in VIDEO:
                    continue
                key = identity(video)
                for owner, original in episodes.get(key, ()):
                    targets[owner][show] = (original, video, key)
                    owners[show].add(owner)
    for owner, audio_id in songs.items():
        if stopped():
            break
        links = targets[owner]
        if not links:
            counts["未匹配"] += 1
            report(f"未找到相同硬链接视频 {owner}")
            continue
        show = next(iter(links))
        if len(links) != 1 or len(owners[show]) != 1:
            counts["歧义"] += 1
            report(f"匹配不唯一，跳过 {owner}")
            continue
        song, dest = owner / THEME, show / THEME
        original, video, key = links[show]
        try:
            if any(p.name.casefold() == THEME for p in show.iterdir()):
                counts["已有"] += 1
                continue
            if any(p.resolve(strict=True) != p for p in (song, original, video, show)):
                raise ValueError("路径发生变化")
            if identity(song) != audio_id or identity(original) != key or identity(video) != key:
                raise ValueError("文件发生变化")
            if show.stat().st_dev != audio_id[0]:
                raise ValueError("跨文件系统")
            if stopped():
                break
            if not preview:
                os.link(song, dest, follow_symlinks=False)
            action = "预览" if preview else "已创建"
            counts[action] += 1
            report(f"{action} {song} → {dest}")
        except FileExistsError:
            counts["已有"] += 1
        except (OSError, ValueError) as error:
            counts["错误"] += 1
            report(f"跳过 {dest} {error}")
    return dict(counts)


if __name__ == "__main__":
    print(scan())
