"""死辅种清理仅在能确认本地文件缺失时移除任务，始终保留数据。"""

import os
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.plugins import iyuuautoseed
from app.plugins.iyuuautoseed import IYUUAutoSeed


def _task(path, key="a", **fields):
    return {
        "hash": key * 40, "tags": "辅种, 已整理, 站点A", "state": "stalledUP",
        "added_on": int(time.time()) - 86400, "content_path": str(path), **fields,
    }


@pytest.fixture
def cleanup(monkeypatch, tmp_path):
    plugin = object.__new__(IYUUAutoSeed)
    plugin._enabled = plugin._dead_seed_clean = True
    plugin._labelsafterseed = "已整理,辅种"
    plugin._dead_protect_hours = 6
    client = Mock()
    client.delete_torrents.return_value = True
    service = SimpleNamespace(type="qbittorrent", name="qb", instance=client)
    monkeypatch.setattr(IYUUAutoSeed, "service_infos", property(lambda _: {"qb": service}))
    visible = tmp_path / "present.mkv"
    visible.touch()
    tasks = [_task(visible, "b")]
    client.get_torrents.return_value = (tasks, False)
    return plugin._IYUUAutoSeed__clean_dead_cross_seeds, client, tasks


def test_cleanup_removes_only_confirmed_missing_tasks(cleanup, tmp_path):
    """同一目录仍有可见内容，缺失的老任务可清理，其他目录不受影响。"""
    run, client, tasks = cleanup
    tasks.extend([
        _task(tmp_path / "gone.mkv"),
        _task(tmp_path / "missing-dir" / "movie.mkv", "c"),
        _task(tmp_path / "new.mkv", "d", added_on=int(time.time())),
    ])
    run()
    client.delete_torrents.assert_called_once_with(delete_file=False, ids=["a" * 40])
    client.recheck_torrents.assert_not_called()


def test_cleanup_skips_empty_mount_point(cleanup, tmp_path):
    """挂载目录仍存在但该目录下的辅种全部不可见时不能批量清理。"""
    run, client, tasks = cleanup
    mount = tmp_path / "mount"
    mount.mkdir()
    tasks.extend([_task(mount / "first"), _task(mount / "second", "c")])
    run()
    client.delete_torrents.assert_not_called()


@pytest.mark.parametrize("fields", [
    {"added_on": None}, {"added_on": 0}, {"added_on": "invalid"},
    {"tags": "已整理"}, {"hash": ""}, {"hash": "all"}, {"state": "moving"},
    {"state": "checkingUP"}, {"content_path": "relative/file.mkv"},
])
def test_cleanup_skips_uncertain_tasks(cleanup, tmp_path, fields):
    run, client, tasks = cleanup
    tasks.append(_task(tmp_path / "missing.mkv", **fields))
    run()
    client.delete_torrents.assert_not_called()


def test_cleanup_rechecks_visibility_before_deleting(cleanup, tmp_path, monkeypatch):
    """扫描后半段掉盘时，已读过的同目录任务不能继续用作依据。"""
    run, client, tasks = cleanup
    missing = tmp_path / "gone.mkv"
    tasks.append(_task(missing))
    original = os.stat

    def stat(target, *args, **kwargs):
        if str(target) == str(missing):
            (tmp_path / "present.mkv").unlink(missing_ok=True)
        return original(target, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    run()
    client.delete_torrents.assert_not_called()


def test_cleanup_disabled_skips_downloader(cleanup):
    run, client, _ = cleanup
    run.__self__._dead_seed_clean = False
    run()
    client.get_torrents.assert_not_called()


@pytest.mark.parametrize("error", [PermissionError, OSError])
def test_stat_error_is_not_evidence_of_missing_content(cleanup, tmp_path, monkeypatch, error):
    run, client, tasks = cleanup
    path = tmp_path / "unreadable"
    tasks.append(_task(path))
    original = os.stat

    def stat(target, *args, **kwargs):
        if str(target) == str(path):
            raise error
        return original(target, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    run()
    client.delete_torrents.assert_not_called()


def test_cleanup_skips_partial_query_result(cleanup, tmp_path):
    run, client, tasks = cleanup
    tasks.append(_task(tmp_path / "missing.mkv"))
    client.get_torrents.return_value = (tasks, True)
    run()
    client.delete_torrents.assert_not_called()


def test_cleanup_reports_rejected_delete(cleanup, tmp_path, monkeypatch):
    run, client, tasks = cleanup
    tasks.append(_task(tmp_path / "missing.mkv"))
    client.delete_torrents.return_value = False
    log = Mock()
    monkeypatch.setattr(iyuuautoseed, "logger", log)
    run()
    client.delete_torrents.assert_called_once_with(delete_file=False, ids=["a" * 40])
    log.warning.assert_called()
    log.info.assert_not_called()
