"""CrossSeed 校验任务调度与下载器故障恢复。"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app.plugins import crossseed
from app.plugins.crossseed import CrossSeed


@pytest.mark.parametrize("enabled, cron, onlyonce", [
    (True, "0 4 * * *", False),
    (True, "", False),
    (True, "0 4 * * *", True),
    (False, "", True),
    (False, "", False),
])
def test_recheck_schedule(monkeypatch, enabled, cron, onlyonce):
    """定时和立即辅种共用一个校验任务，禁用时不启动调度器。"""
    plugin = object.__new__(CrossSeed)
    monkeypatch.setattr(plugin, "get_config", Mock(return_value={}))
    monkeypatch.setattr(plugin, "update_config", Mock())
    monkeypatch.setattr(crossseed, "SiteOper", Mock())
    crossseed.SiteOper.return_value.list_order_by_pri.return_value = []
    monkeypatch.setattr(crossseed, "CrossSeedHelper", Mock())
    start = Mock()
    monkeypatch.setattr(crossseed.BackgroundScheduler, "start", start)

    plugin.init_plugin({
        "enabled": enabled, "cron": cron, "onlyonce": onlyonce,
        "token": "test:dummy", "downloaders": ["test"], "torrentpath": "/torrents",
    })

    if not enabled and not onlyonce:
        start.assert_not_called()
        return
    start.assert_called_once()
    jobs = plugin._scheduler.get_jobs()
    checks = [job for job in jobs if job.func == plugin.check_recheck]
    assert len(checks) == 1
    assert checks[0].trigger.interval == timedelta(minutes=3)
    assert sum(job.func == plugin.auto_seed for job in jobs) == int(onlyonce)


@pytest.fixture
def pending(monkeypatch):
    """模拟仅有一条待校验任务的下载器。"""
    plugin = object.__new__(CrossSeed)
    plugin._downloaders = ["test"]
    plugin._recheck_torrents = {}
    client = Mock()
    client.is_inactive.return_value = False
    client.start_torrents.return_value = True
    service = SimpleNamespace(name="test", type="qbittorrent", instance=client)
    plugin._CrossSeed__add_recheck_torrents(service, "queued")
    monkeypatch.setattr(crossseed, "DownloaderHelper", Mock())
    crossseed.DownloaderHelper.return_value.get_services.return_value = {"test": service}
    return plugin, client


@pytest.mark.parametrize("failure", ["offline", "exception", "query_error", "checking"])
def test_recheck_retries_pending_torrent(pending, failure):
    """离线、异常、查询失败或仍在校验时保留队列，恢复后只启动一次。"""
    plugin, client = pending
    if failure == "offline":
        client.is_inactive.return_value = True
    elif failure == "exception":
        client.get_torrents.side_effect = TimeoutError
    elif failure == "query_error":
        client.get_torrents.return_value = ([], True)
    else:
        client.get_torrents.return_value = ([{"hash": "queued", "state": "checkingUP"}], False)

    if failure == "exception":
        with pytest.raises(TimeoutError):
            plugin.check_recheck()
    else:
        plugin.check_recheck()
    client.start_torrents.assert_not_called()
    assert list(plugin._recheck_torrents["test"]) == ["queued"]

    client.is_inactive.return_value = False
    client.get_torrents.side_effect = None
    client.get_torrents.return_value = ([{"hash": "queued", "state": "stoppedUP"}], False)
    plugin.check_recheck()
    plugin.check_recheck()
    client.get_torrents.assert_called_with(ids=["queued"])
    client.start_torrents.assert_called_once_with(ids=["queued"])
    assert not plugin._recheck_torrents["test"]


def test_recheck_clears_missing_torrent(pending):
    """成功查询且任务已删除时，不再重试。"""
    plugin, client = pending
    client.get_torrents.return_value = ([], False)
    plugin.check_recheck()
    plugin.check_recheck()
    client.get_torrents.assert_called_once_with(ids=["queued"])
    client.start_torrents.assert_not_called()


def test_recheck_retries_failed_start_without_resuming_unrelated_torrents(pending):
    """即使下载器返回额外的暂停任务，也只重试本插件入队的任务。"""
    plugin, client = pending
    client.get_torrents.return_value = ([
        {"hash": "queued", "state": "stoppedUP"},
        {"hash": "manual", "state": "pausedUP"},
    ], False)
    client.start_torrents.side_effect = [False, True]
    plugin.check_recheck()
    plugin.check_recheck()
    plugin.check_recheck()
    assert client.start_torrents.call_args_list == [call(ids=["queued"])] * 2


def test_recheck_preserves_new_tasks_during_query(pending):
    """查询期间新入队的任务留到下一轮处理。"""
    plugin, client = pending

    def query(ids):
        assert ids == ["queued"]
        plugin._CrossSeed__add_recheck_torrents(SimpleNamespace(name="test"), "new")
        return [], False

    client.get_torrents.side_effect = query
    plugin.check_recheck()
    assert list(plugin._recheck_torrents["test"]) == ["new"]


def test_transmission_waits_for_complete_torrent(pending):
    """Transmission 暂停且数据完整后才可启动。"""
    plugin, client = pending
    service = SimpleNamespace(name="test", type="transmission", instance=client)
    torrent = SimpleNamespace(hashString="queued", status=SimpleNamespace(stopped=True), percent_done=0.9)
    client.get_torrents.return_value = ([torrent], False)
    plugin.check_recheck_service(service)
    client.start_torrents.assert_not_called()
    torrent.percent_done = 1
    plugin.check_recheck_service(service)
    client.start_torrents.assert_called_once_with(ids=["queued"])
