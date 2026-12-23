"""硬链接模式：目录分类、隔离目录与添加流程的回归测试。"""

import errno
import hashlib
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.plugins import iyuuautoseed
from app.plugins.iyuuautoseed import IYUUAutoSeed, hardlink_helper
from app.plugins.iyuuautoseed.iyuu_helper import IyuuHelper

DOWNLOAD = "_IYUUAutoSeed__download"
DOWNLOAD_TORRENT = "_IYUUAutoSeed__download_torrent"
SEED_TORRENTS = "_IYUUAutoSeed__seed_torrents"


def _bstr(value: bytes) -> bytes:
    return str(len(value)).encode() + b":" + value


# 单文件、无根目录的种子，内容为 1 个字节
_TORRENT_INFO = b"d" + _bstr(b"length") + b"i1e" + _bstr(b"name") + _bstr(b"test.iso") + b"e"
SEED_HASH = hashlib.sha1(_TORRENT_INFO).hexdigest()
TORRENT_CONTENT = b"d" + _bstr(b"info") + _TORRENT_INFO + b"e"


def _source(tmp_path, files):
    """在磁盘上铺出原种文件，返回 {相对路径: 字节数}。"""
    sizes = {}
    for name, size in files.items():
        target = tmp_path / "source" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * size)
        sizes[name] = size
    return sizes


# ---------------------------------------------------------------- 目录分类

@pytest.mark.parametrize("preset, group, expected", [
    ("flat", "", "base/Torrent.Name"),
    ("by-tracker", "M-Team", "base/M-Team/Torrent.Name"),
    ("by-instance", "QB", "base/QB/Torrent.Name"),
])
def test_presets_group_trees_below_base_dir(tmp_path, preset, group, expected):
    """三种分类只决定种子目录挂在哪一级，种子自身仍独占一个隔离目录。"""
    sizes = _source(tmp_path, {"a.bin": 3})
    base = tmp_path / "base"
    base.mkdir()

    tree, reason = hardlink_helper.build_tree({"a.bin": 3}, "Torrent.Name", SEED_HASH,
                                              str(tmp_path / "source"), [str(base)], group)

    assert reason == ""
    assert os.path.relpath(tree, tmp_path) == expected
    linked = os.path.join(tree, "a.bin")
    assert os.stat(linked).st_nlink == 2 and os.stat(linked).st_size == 3
    assert os.stat(tmp_path / "source" / "a.bin").st_nlink == 2


def test_rooted_torrent_brings_its_own_folder(tmp_path):
    """带根目录的种子不再套隔离目录，文件落在根目录名下。"""
    _source(tmp_path, {"Pack.Name/a.bin": 3, "Pack.Name/b.bin": 4})
    base = tmp_path / "base"
    base.mkdir()

    tree, reason = hardlink_helper.build_tree({"Pack.Name/a.bin": 3, "Pack.Name/b.bin": 4},
                                              "Pack.Name", SEED_HASH,
                                              str(tmp_path / "source"), [str(base)])

    assert reason == ""
    assert tree == str(base)
    assert os.path.getsize(os.path.join(tree, "Pack.Name", "b.bin")) == 4


def test_existing_folder_gets_hash_suffix(tmp_path):
    """同名目录已存在时改用 种子名--hash 前 8 位，不与已有文件混放。"""
    sizes = _source(tmp_path, {"a.bin": 3})
    base = tmp_path / "base" / "TV"
    (base / "Torrent.Name").mkdir(parents=True)

    tree, reason = hardlink_helper.build_tree(sizes, "Torrent.Name", SEED_HASH,
                                              str(tmp_path / "source"), [str(tmp_path / "base")], "TV")

    assert reason == ""
    assert os.path.basename(tree) == f"Torrent.Name--{SEED_HASH[:8]}"


def test_unsafe_and_long_names_are_sanitized(tmp_path):
    """站点名与种子名中的非法字符被替换，超长名按字节截断。"""
    sizes = _source(tmp_path, {"a.bin": 3})
    base = tmp_path / "base"
    base.mkdir()

    tree, _ = hardlink_helper.build_tree(sizes, 'a:b/c?*<d>|"' + "长" * 200, SEED_HASH,
                                         str(tmp_path / "source"), [str(base)], "U2:Demo")

    assert os.path.relpath(os.path.dirname(tree), base) == "U2_Demo"
    assert len(os.path.basename(tree).encode()) <= 255


def test_cross_device_falls_back_to_next_base_dir(tmp_path, monkeypatch):
    """第一个根目录跨设备时换下一个根目录，前一次建出的链接被回滚。"""
    sizes = _source(tmp_path, {"a.bin": 3})
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    real_link = os.link

    def flaky(src, dst):
        if dst.startswith(str(first)):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", flaky)

    tree, reason = hardlink_helper.build_tree(sizes, "Torrent.Name", SEED_HASH,
                                              str(tmp_path / "source"), [str(first), str(second)])

    assert reason == "" and os.path.dirname(tree) == str(second)
    assert not any(first.iterdir())


def test_failed_tree_is_rolled_back(tmp_path, monkeypatch):
    """中途失败时不留半棵目录树，也不把失败当成成功。"""

    def refuse(src, dst):
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(os, "link", refuse)
    sizes = _source(tmp_path, {"a.bin": 3})
    base = tmp_path / "base"
    base.mkdir()

    tree, reason = hardlink_helper.build_tree(sizes, "Torrent.Name", SEED_HASH,
                                              str(tmp_path / "source"), [str(base)])

    assert tree is None and "Permission denied" in reason
    assert not list(base.iterdir())


def test_base_dir_sharing_longest_prefix_is_tried_first(tmp_path, monkeypatch):
    """多个根目录时优先与源文件公共前缀最长的。"""
    source = tmp_path / "pool" / "source"
    source.mkdir(parents=True)
    (source / "a.bin").write_bytes(b"xxx")
    for name in ("other", os.path.join("pool", "links")):
        (tmp_path / name).mkdir()
    order = []
    real_link = os.link

    def spy(src, dst):
        order.append(os.path.basename(os.path.dirname(os.path.dirname(dst))))
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", spy)

    tree, reason = hardlink_helper.build_tree({"a.bin": 3}, "Torrent.Name", SEED_HASH, str(source),
                                              [str(tmp_path / "other"), str(tmp_path / "pool" / "links")])

    assert reason == "" and order == ["links"]
    assert tree == str(tmp_path / "pool" / "links" / "Torrent.Name")


def test_rooted_torrent_is_refused_when_folder_exists(tmp_path):
    """自带根目录的种子遇到同名目录时拒绝创建，不与已有文件混放。"""
    _source(tmp_path, {"Pack.Name/a.bin": 3})
    base = tmp_path / "base"
    (base / "Pack.Name").mkdir(parents=True)

    tree, reason = hardlink_helper.build_tree({"Pack.Name/a.bin": 3}, "Pack.Name", SEED_HASH,
                                              str(tmp_path / "source"), [str(base)])

    assert tree is None and "目录已存在" in reason
    assert not list(base.joinpath("Pack.Name").iterdir())


@pytest.mark.parametrize("text, expected", [
    ("", []), (" , ,", []), ("/a, /b ,/a", ["/a", "/b"]), ("/a\n/b", ["/a", "/b"]),
])
def test_base_dirs_are_split_and_deduped(text, expected):
    assert hardlink_helper.parse_base_dirs(text) == expected


def test_incompatible_paths_are_refused_without_touching_disk(tmp_path):
    """路径形态与当前系统不一致（如 Linux 遇到盘符路径）时直接拒绝，不尝试链接。"""
    sizes = _source(tmp_path, {"a.bin": 3})

    tree, reason = hardlink_helper.build_tree(sizes, "Torrent.Name", SEED_HASH,
                                              "D:\\media" if os.name != "nt" else "/data",
                                              ["D:\\links" if os.name != "nt" else "/links"])

    assert tree is None and "路径与 MoviePilot 所在系统不一致" in reason


def test_missing_or_empty_base_dir_reports_reason(tmp_path):
    sizes = _source(tmp_path, {"a.bin": 3})

    assert hardlink_helper.build_tree(sizes, "T", SEED_HASH, str(tmp_path / "source"), [""])[0] is None
    tree, reason = hardlink_helper.build_tree(sizes, "T", SEED_HASH,
                                              str(tmp_path / "source"), [str(tmp_path / "nope")])
    assert tree is None and "不存在" in reason


def test_traversal_like_file_name_is_rejected(tmp_path, monkeypatch):
    sizes = _source(tmp_path, {"a.bin": 3})
    base = tmp_path / "base"
    base.mkdir()

    tree, reason = hardlink_helper.build_tree({"../a.bin": 3}, "T", SEED_HASH,
                                              str(tmp_path / "source"), [str(base)])

    assert tree is None
    assert not list(base.iterdir())


# ---------------------------------------------------------------- 添加流程

def _plugin():
    plugin = object.__new__(IYUUAutoSeed)
    plugin.iyuu_helper = IyuuHelper("")
    plugin._sites = []
    plugin._labelsafterseed = "辅种"
    plugin._addhosttotag = False
    plugin._recheck_torrents = {}
    plugin._error_caches = {}
    plugin._success_caches = {}
    plugin._permanent_error_caches = {}
    plugin._site_round_counts = {}
    plugin._site_round_limit = 100
    plugin._site_cooldown = {}
    plugin._site_healthy = {}
    plugin._site_probe_note = {}
    plugin._site_down = set()
    plugin._site_down_reason = {}
    plugin._site_fail_streak = {}
    plugin._site_fail_rounds = {}
    plugin._site_hold_until = {}
    plugin._site_ok = set()
    plugin._credential_sites = set()
    plugin._failure_reasons = {}
    plugin._site_fail_counts = {}
    plugin._probe_reason = False
    plugin._api_bases = {}
    plugin._skipverify = False
    plugin._auto_start = False
    plugin._auto_category = False
    plugin._categoryafterseed = None
    plugin._reuse_save_path = False
    plugin._auto_downloader = None
    plugin._size = 0
    plugin._nopaths = None
    plugin._nolabels = None
    plugin._use_hardlinks = False
    plugin._hardlink_base_dir = None
    plugin._hardlink_dir_preset = "flat"
    return plugin


def _qb_service():
    service = SimpleNamespace(name="QB", type="qbittorrent", instance=Mock())
    service.instance.get_torrents.return_value = ([], None)
    service.instance.add_torrent.return_value = (True, ["added-hash"])
    service.instance.get_torrent_id_by_tag.return_value = "tag-hash"
    service.instance.delete_torrents_tag.return_value = True
    return service


@pytest.fixture
def reseed(monkeypatch):
    """取种链路可跑通的 qB 场景。"""
    plugin = _plugin()
    seed = {"sid": 3, "torrent_id": 42, "info_hash": SEED_HASH}
    service = _qb_service()
    sites = Mock()
    torrent = Mock()
    request = Mock()
    sites.get_indexer.side_effect = {}.get
    sites.get_indexers.return_value = [
        {"id": 6, "name": "M-Team", "domain": "m-team.io", "url": "https://kp.m-team.io/", "apikey": "test-key"}
    ]
    sites.check.return_value = (False, "")
    torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)
    request.return_value.post_res.return_value.json.return_value = {
        "data": "https://download.example/torrent"
    }
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    monkeypatch.setattr(iyuuautoseed, "TorrentHelper", lambda: torrent)
    monkeypatch.setattr(iyuuautoseed, "RequestUtils", request)
    plugin.iyuu_helper._sites = {
        3: {"base_url": "api.m-team.cc", "download_page": "api/torrent/genDlToken"}
    }
    return SimpleNamespace(plugin=plugin, seed=seed, service=service, sites=sites, torrent=torrent)


def test_hardlink_add_uses_tree_root_and_keeps_category(reseed, tmp_path):
    """辅种任务保存路径指向硬链接目录树，分类在添加后补设，不交给自动种子管理。"""
    plugin, qb = reseed.plugin, reseed.service.instance
    sizes = _source(tmp_path, {"test.iso": 1})
    base = tmp_path / "links"
    base.mkdir()
    plugin._use_hardlinks = True
    plugin._hardlink_base_dir = str(base)
    plugin._hardlink_dir_preset = "by-tracker"

    assert getattr(plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, str(tmp_path / "source"), "tv", source_files=sizes) is True

    kwargs = qb.add_torrent.call_args.kwargs
    assert kwargs["download_dir"] == str(base / "M-Team" / "test.iso")
    assert kwargs["category"] is None and kwargs["ignore_category_check"] is True
    qb.set_torrent_category.assert_called_once_with(hash_string="added-hash", category="tv")
    qb.recheck_torrents.assert_called_once_with(ids=["added-hash"])
    assert os.path.isfile(base / "M-Team" / "test.iso" / "test.iso")


def test_hardlink_never_skips_recheck(reseed, tmp_path):
    """跳过校验加自动开始会经硬链接改写原种数据，硬链接模式下始终校验。"""
    plugin, qb = reseed.plugin, reseed.service.instance
    sizes = _source(tmp_path, {"test.iso": 1})
    base = tmp_path / "links"
    base.mkdir()
    plugin._use_hardlinks = True
    plugin._hardlink_base_dir = str(base)
    plugin._skipverify = True
    plugin._auto_start = True

    getattr(plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, str(tmp_path / "source"), None,
                                      source_files=sizes)

    assert qb.add_torrent.call_args.kwargs["is_skip_checking"] is False
    qb.recheck_torrents.assert_called_once_with(ids=["added-hash"])


def test_hardlink_failure_skips_add_without_marking_seed(reseed, tmp_path):
    """目录树建不成就不添加任务，也不把配置问题记到种子失败缓存。"""
    plugin, qb = reseed.plugin, reseed.service.instance
    sizes = _source(tmp_path, {"test.iso": 1})
    plugin._use_hardlinks = True
    plugin._hardlink_base_dir = str(tmp_path / "not-exist")

    assert getattr(plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, str(tmp_path / "source"), None, source_files=sizes) is False

    qb.add_torrent.assert_not_called()
    assert not plugin._permanent_error_caches and not plugin._error_caches
    assert plugin._skip_reasons["硬链接创建失败"] == 1


def test_hardlink_reads_source_files_even_if_reuse_disabled(reseed, tmp_path):
    """关闭沿用原种路径时硬链接模式仍读取原种文件清单，并用原种目录作为链接来源。"""
    plugin, qb = reseed.plugin, reseed.service.instance
    _source(tmp_path, {"test.iso": 1})
    base = tmp_path / "links"
    base.mkdir()
    plugin._use_hardlinks = True
    plugin._hardlink_base_dir = str(base)
    plugin.iyuu_helper.get_seed_info = Mock(return_value=(
        {"source": {"torrent": [reseed.seed]}}, "", 0))
    plugin._IYUUAutoSeed__precheck_sites = Mock()
    plugin._IYUUAutoSeed__save_history = Mock()
    qb.get_files.return_value = [{"name": "test.iso", "size": 1}]

    getattr(plugin, SEED_TORRENTS)(
        [{"hash": "source", "save_path": str(tmp_path / "source"), "category": None}],
        reseed.service, set())

    qb.get_files.assert_called_once_with("source")
    assert qb.add_torrent.call_args.kwargs["download_dir"] == str(base / "test.iso")


def test_non_qb_downloader_falls_back_to_regular_add(reseed, tmp_path):
    """TR 下载器不支持硬链接，按普通方式添加。"""
    plugin = reseed.plugin
    sizes = _source(tmp_path, {"test.iso": 1})
    service = SimpleNamespace(name="TR", type="transmission", instance=Mock())
    service.instance.get_torrents.return_value = ([], None)
    service.instance.add_torrent.return_value = SimpleNamespace(hashString="tr-hash")
    plugin._use_hardlinks = True
    plugin._hardlink_base_dir = str(tmp_path / "links")

    assert getattr(plugin, DOWNLOAD_TORRENT)(
        reseed.seed, service, str(tmp_path / "source"), None, source_files=sizes) is True

    assert not (tmp_path / "links").exists()
