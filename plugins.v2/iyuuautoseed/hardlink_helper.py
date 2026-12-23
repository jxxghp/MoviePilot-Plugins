"""辅种硬链接目录树：按辅种种的目录结构，把原种文件硬链接到独立的目录。

参照 qui 硬链接模式的目录组织方式，支持三种分类：

- ``flat``：每个种子直接放在根目录下，``base/Torrent.Name/...``
- ``by-tracker``：按站点名分组，``base/TrackerName/Torrent.Name/...``
- ``by-instance``：按下载器名分组，``base/MyInstance/Torrent.Name/...``

本模块不依赖宿主，路径均为下载器侧路径（要求 MoviePilot 以相同路径挂载）。
"""

import errno
import os
import re
from typing import Dict, List, Optional, Sequence, Tuple

PRESET_FLAT = "flat"
PRESET_BY_TRACKER = "by-tracker"
PRESET_BY_INSTANCE = "by-instance"
PRESETS = (PRESET_FLAT, PRESET_BY_TRACKER, PRESET_BY_INSTANCE)

# 文件系统目录名上限多为 255 字节，留出 ``--`` 与 8 位 hash 的余量
_NAME_MAX_BYTES = 245
_UNSAFE_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
# 硬链接失败且允许换下一个根目录重试的错误码
_RETRY_ERRNOS = (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP)


def parse_base_dirs(text: Optional[str]) -> List[str]:
    """拆分逗号分隔的根目录配置，去空白并保序去重。"""
    dirs: List[str] = []
    for item in str(text or "").replace("\n", ",").split(","):
        item = item.strip()
        if item and item not in dirs:
            dirs.append(item)
    return dirs


def sanitize_folder_name(name: Optional[str]) -> str:
    """把站点名、种子名转成文件系统安全的目录名，超长时按 UTF-8 字节截断。"""
    text = _UNSAFE_CHARS.sub("_", str(name or "")).strip(" .")
    text = text.encode("utf-8")[:_NAME_MAX_BYTES].decode("utf-8", "ignore").strip(" .")
    return text or "unknown"


def portable_path(path: str) -> str:
    """分隔符归一为当前平台，便于与下载器返回的路径拼接。"""
    return path.replace("\\", os.sep).replace("/", os.sep) if os.sep != "/" else path.replace("\\", "/")


def layout(names: Sequence[str], torrent_name: str, info_hash: str,
           base_dir: str, group: str) -> str:
    """
    计算目录树的根目录（不创建），即辅种任务在下载器中的保存路径。

    带根目录的种子自带隔离目录，保存路径就是分类目录本身；无根目录的种子放进以种子名
    命名的隔离目录。根目录文件夹必须是新目录，已存在时改用 ``<种子名>--<hash 前 8 位>``；
    自带根目录的种子已存在同名目录时拒绝创建，避免与已有文件混放。
    """
    base = portable_path(base_dir.strip())
    if not base:
        raise ValueError("硬链接根目录为空")
    parts = [base]
    if group:
        parts.append(sanitize_folder_name(group))
    splits = [str(name).replace("\\", "/").split("/") for name in names]
    roots = {parts_[0] for parts_ in splits if len(parts_) > 1}
    if splits and len(roots) == 1 and all(len(parts_) > 1 for parts_ in splits):
        root_folder = next(iter(roots))
        if os.path.exists(os.path.join(*parts, *root_folder.split("/"))):
            # 文件路径里已含根目录名，不能再套隔离目录
            raise ValueError(f"目录已存在，为避免与已有文件混放不再硬链接："
                             f"{os.path.join(*parts, *root_folder.split('/'))}")
        return os.path.join(*parts)
    folder = sanitize_folder_name(torrent_name)
    if os.path.exists(os.path.join(*parts, folder)):
        folder = f"{folder}--{str(info_hash or '')[:8].lower()}"
    return os.path.join(*parts, folder)


def _prefix_score(base_dir: str, source_path: str) -> int:
    """根目录与源文件路径的公共前缀长度，越长越优先；无法比较时为 0。"""
    try:
        return len(os.path.commonpath([os.path.normpath(portable_path(base_dir)),
                                       os.path.normpath(portable_path(source_path))]))
    except ValueError:
        # Windows 下不同盘符没有公共路径
        return 0


def _link_tree(source_path: str, files: Dict[str, int], tree_root: str) -> List[str]:
    """在目标目录内逐个创建硬链接，返回已创建的链接；失败时抛出 OSError 并清理本次创建的内容。"""
    created: List[str] = []
    created_dirs: List[str] = []
    try:
        for name in files:
            relative = str(name).replace("\\", "/").split("/")
            if any(part in ("", ".", "..") for part in relative):
                raise OSError(errno.EINVAL, f"非法的文件相对路径：{name}")
            target = os.path.join(tree_root, *relative)
            parent = os.path.dirname(target)
            if parent and parent not in created_dirs and not os.path.isdir(parent):
                # 记录本次新建的每一级目录，回滚时才只删自己建的
                missing, walk = [], parent
                while walk and not os.path.isdir(walk):
                    missing.append(walk)
                    walk = os.path.dirname(walk)
                for directory in reversed(missing):
                    os.mkdir(directory)
                    created_dirs.append(directory)
            os.link(os.path.join(portable_path(source_path), *relative), target)
            created.append(target)
    except OSError:
        for path in created:
            try:
                os.unlink(path)
            except OSError:
                pass
        for directory in reversed(created_dirs):
            try:
                os.rmdir(directory)
            except OSError:
                pass
        raise
    return created


def compatible_path(path: Optional[str]) -> bool:
    """路径形态与当前系统一致才可能硬链接，例如 Linux 下无法处理 ``D:\\media`` 这类盘符路径。"""
    text = str(path or "")
    if not text:
        return False
    windows = bool(_WINDOWS_DRIVE.match(text)) or text.startswith("\\\\")
    return windows if os.name == "nt" else not windows


def build_tree(files: Dict[str, int], torrent_name: str, info_hash: str, source_path: str,
               base_dirs: Sequence[str], group: str = "") -> Tuple[Optional[str], str]:
    """
    创建硬链接目录树。

    :param files: 辅种种的文件清单，键为相对路径，值为字节数
    :param torrent_name: 辅种种的种子名
    :param info_hash: 辅种种的 info_hash
    :param source_path: 原种在下载器中的保存目录
    :param base_dirs: 硬链接根目录，多个时优先与源文件公共前缀最长的
    :param group: 分类目录名，空表示不分组
    :return: (目录树根目录, 失败原因)；成功时失败原因为空
    """
    if not files:
        return None, "辅种种子没有文件清单"
    if not compatible_path(source_path) or not all(compatible_path(item) for item in base_dirs):
        return None, (f"路径与 MoviePilot 所在系统不一致，无法硬链接：原种目录 {source_path or '为空'}，"
                      f"根目录 {','.join(base_dirs) or '为空'}")
    candidates = sorted(base_dirs, key=lambda item: _prefix_score(item, source_path), reverse=True)
    errors: List[str] = []
    for base_dir in candidates:
        if not os.path.isdir(portable_path(base_dir)):
            errors.append(f"{base_dir} 不存在或不是目录")
            continue
        try:
            tree_root = layout(list(files), torrent_name, info_hash, base_dir, group)
        except ValueError as err:
            return None, str(err)
        try:
            _link_tree(source_path, files, tree_root)
        except OSError as err:
            errors.append(f"{base_dir}：{err.strerror or err}")
            # 跨设备、不支持硬链接或权限问题时换下一个根目录；其余错误重试也无济于事
            if err.errno not in _RETRY_ERRNOS:
                break
            continue
        return tree_root, ""
    return None, "；".join(errors) or "未配置硬链接根目录"
