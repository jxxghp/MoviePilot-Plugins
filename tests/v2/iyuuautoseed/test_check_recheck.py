"""IYUUAutoSeed V2 校验轮询的自动补发校验测试。

qBittorrent 5.3+ 的 WebAPI 移除了 ``skip_checking`` 参数，跳过校验添加的种子
不再被标记为已完成，而是停在 ``stoppedDL`` 且进度为 0；校验轮询需要主动补发
校验，种子才能进入「校验完成 -> 自动开始辅种」的流程。
"""

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app.plugins.iyuuautoseed import IYUUAutoSeed


def _torrent(hash_str, state, progress):
    """构造 qBittorrent 风格的种子信息字典。"""
    completed = int(65536 * progress)
    return {"hash": hash_str, "state": state, "progress": progress,
            "total_size": 65536, "completed": completed, "amount_left": 65536 - completed}


def _service(torrents):
    """构造最小下载器服务对象，记录 recheck/start 调用。"""
    instance = SimpleNamespace(
        get_torrents=lambda ids: (torrents, None),
        recheck_torrents_calls=[],
        start_torrents_calls=[],
    )
    instance.recheck_torrents = lambda ids: instance.recheck_torrents_calls.append(list(ids))
    instance.start_torrents = lambda ids: instance.start_torrents_calls.append(list(ids))
    return SimpleNamespace(name="oes", type="qbittorrent", instance=instance)


def _plugin_with_queue(downloader, hashes):
    plugin = IYUUAutoSeed()
    plugin._recheck_torrents = {downloader: list(hashes)}
    plugin._auto_rechecked = set()
    return plugin


def test_unchecked_stopped_torrent_triggers_recheck():
    """停止且未校验（0%）的种子应被自动补发一次校验。"""
    service = _service([_torrent("a" * 40, "stoppedDL", 0)])
    plugin = _plugin_with_queue("oes", ["a" * 40])
    plugin.check_recheck_service(service)
    assert service.instance.recheck_torrents_calls == [["a" * 40]]
    assert "a" * 40 in plugin._auto_rechecked
    # 校验尚未完成，种子仍留在待处理队列
    assert plugin._recheck_torrents["oes"] == ["a" * 40]


def test_recheck_not_repeated_for_same_torrent():
    """同一种子只补发一次校验，避免校验后仍为 0% 时无限循环。"""
    service = _service([_torrent("a" * 40, "stoppedDL", 0)])
    plugin = _plugin_with_queue("oes", ["a" * 40])
    plugin.check_recheck_service(service)
    plugin.check_recheck_service(service)
    assert service.instance.recheck_torrents_calls == [["a" * 40]]


def test_completed_torrent_is_started_without_extra_recheck():
    """校验完成（stoppedUP）的种子直接开始辅种，不再补发校验。"""
    service = _service([_torrent("b" * 40, "stoppedUP", 1)])
    plugin = _plugin_with_queue("oes", ["b" * 40])
    plugin.check_recheck_service(service)
    assert service.instance.start_torrents_calls == [["b" * 40]]
    assert service.instance.recheck_torrents_calls == []
    assert plugin._recheck_torrents["oes"] == []


def test_selected_files_complete_waits_for_all_pieces():
    """勾选文件已完成也可能缺片，同批带填充的完整孤本仍能正常启动。"""
    partial, full = "a" * 40, "b" * 40
    torrent = dict(_torrent(partial, "stoppedUP", 1), completed=32768, pieces_have=2, pieces_num=4)
    padded = dict(_torrent(full, "stoppedUP", 1), completed=60000, pieces_have=4, pieces_num=4,
                  availability=0)
    service = _service([torrent, padded])
    service.instance.get_files = Mock()
    plugin = _plugin_with_queue("oes", [partial, full])
    plugin.check_recheck_service(service)
    assert service.instance.start_torrents_calls == [[full]]
    assert plugin._recheck_torrents["oes"] == [partial]

    torrent.update(completed=65536, pieces_have=4)
    plugin.check_recheck_service(service)
    assert service.instance.start_torrents_calls == [[full], [partial]]
    assert not plugin._recheck_torrents["oes"]
    assert service.instance.recheck_torrents_calls == []
    service.instance.get_files.assert_not_called()


@pytest.mark.parametrize("fields", [
    {"progress": 0.9}, {"amount_left": 1}, {"pieces_num": 0, "pieces_have": 0},
    {"pieces_num": 4}, {"completed": None}, {"total_size": 0, "completed": 0},
])
def test_inconsistent_stopped_upload_is_not_started(fields):
    """停止做种状态不能覆盖不完整或无效的校验数据。"""
    queued = "a" * 40
    service = _service([{**_torrent(queued, "stoppedUP", 1), **fields}])
    plugin = _plugin_with_queue("oes", [queued])
    plugin.check_recheck_service(service)
    assert not service.instance.start_torrents_calls
    assert not service.instance.recheck_torrents_calls
    assert plugin._recheck_torrents["oes"] == [queued]


def test_legacy_qb_checks_files_only_for_ambiguous_size():
    """旧版 qB 无分片数，字节差异可能来自未选文件或填充，查不到时下轮再判。"""
    queued, full = "a" * 40, "b" * 40
    service = _service([dict(_torrent(queued, "pausedUP", 1), completed=60000),
                        _torrent(full, "pausedUP", 1)])
    service.instance.get_files = Mock(side_effect=[
        [{"progress": 1}, {"progress": 0}], None, TimeoutError(), [{"progress": 1}, {"progress": 1}],
    ])
    plugin = _plugin_with_queue("oes", [queued, full])
    for _ in range(3):
        plugin.check_recheck_service(service)
        assert service.instance.start_torrents_calls == [[full]]
        assert plugin._recheck_torrents["oes"] == [queued]
    plugin.check_recheck_service(service)
    assert service.instance.start_torrents_calls == [[full], [queued]]
    assert service.instance.get_files.call_args_list == [call(queued)] * 4
    assert service.instance.recheck_torrents_calls == []
    assert not plugin._recheck_torrents["oes"]


def test_checking_or_partial_torrents_are_left_alone():
    """校验中或已下载部分的种子不补发校验，也不开始。"""
    service = _service([
        _torrent("c" * 40, "checkingDL", 0),
        _torrent("d" * 40, "stoppedDL", 0.4),
        _torrent("e" * 40, "downloading", 0.1),
    ])
    plugin = _plugin_with_queue("oes", ["c" * 40, "d" * 40, "e" * 40])
    plugin.check_recheck_service(service)
    assert service.instance.recheck_torrents_calls == []
    assert service.instance.start_torrents_calls == []


def test_seeding_torrent_is_dropped_from_queue():
    """已在做种的种子不补校验也不重新开始，直接出队。"""
    service = _service([_torrent("f" * 40, "uploading", 1)])
    plugin = _plugin_with_queue("oes", ["f" * 40])
    plugin.check_recheck_service(service)
    assert service.instance.recheck_torrents_calls == []
    assert service.instance.start_torrents_calls == []
    assert plugin._recheck_torrents["oes"] == []


def test_checking_up_torrent_stays_in_queue():
    """校验中的种子留在队列，等校验结束后再判定。"""
    service = _service([_torrent("g" * 40, "checkingUP", 1)])
    plugin = _plugin_with_queue("oes", ["g" * 40])
    plugin.check_recheck_service(service)
    assert plugin._recheck_torrents["oes"] == ["g" * 40]


def test_adopt_skips_seeding_torrent():
    """遗留认领不把正在做种的种子补入队列。"""
    service = _service([])
    plugin = _plugin_with_queue("oes", [])
    plugin._labelsafterseed = "辅种"
    torrent = {**_torrent("h" * 40, "stalledUP", 1), "tags": "辅种"}
    plugin._IYUUAutoSeed__adopt_recheck_torrents(service, torrent)
    assert plugin._recheck_torrents["oes"] == []


def test_adopt_keeps_unfinished_tagged_torrent():
    """未完成且带辅种标签的种子仍补入队列。"""
    service = _service([])
    plugin = _plugin_with_queue("oes", [])
    plugin._labelsafterseed = "辅种"
    torrent = {**_torrent("i" * 40, "pausedDL", 0.3), "tags": "辅种"}
    plugin._IYUUAutoSeed__adopt_recheck_torrents(service, torrent)
    assert plugin._recheck_torrents["oes"] == ["i" * 40]


def test_transmission_seeding_torrent_is_dropped_from_queue():
    """Transmission 做种中的种子同样出队。"""
    torrent = SimpleNamespace(hashString="j" * 40, labels=["辅种"], percent_done=1,
                              status=SimpleNamespace(stopped=False, checking=False))
    instance = SimpleNamespace(get_torrents=lambda ids: ([torrent], None),
                               recheck_torrents=lambda ids: None,
                               start_torrents=lambda ids: None)
    service = SimpleNamespace(name="tr", type="transmission", instance=instance)
    plugin = _plugin_with_queue("tr", ["j" * 40])
    plugin.check_recheck_service(service)
    assert plugin._recheck_torrents["tr"] == []


def test_adopt_skips_paused_completed_torrent():
    """已暂停的做种种子与 2.28 一致，不重复补登。"""
    service = _service([])
    plugin = _plugin_with_queue("oes", [])
    plugin._labelsafterseed = "辅种"
    torrent = {**_torrent("k" * 40, "pausedUP", 1), "tags": "辅种"}
    plugin._IYUUAutoSeed__adopt_recheck_torrents(service, torrent)
    assert plugin._recheck_torrents["oes"] == []


def test_transmission_checking_torrent_stays_in_queue():
    """Transmission 校验中即使进度为 1 也留在队列。"""
    torrent = SimpleNamespace(hashString="l" * 40, labels=[], percent_done=1,
                              status=SimpleNamespace(stopped=False, checking=True))
    instance = SimpleNamespace(get_torrents=lambda ids: ([torrent], None),
                               recheck_torrents=lambda ids: None,
                               start_torrents=lambda ids: None)
    service = SimpleNamespace(name="tr", type="transmission", instance=instance)
    plugin = _plugin_with_queue("tr", ["l" * 40])
    plugin.check_recheck_service(service)
    assert plugin._recheck_torrents["tr"] == ["l" * 40]


@pytest.mark.parametrize("failure", [([], True), (None, False)])
def test_query_failure_keeps_queue_for_retry(failure):
    """下载器查询失败时保留队列，恢复后正常起种。"""
    queued = "a" * 40
    plugin = _plugin_with_queue("oes", [queued])
    service = _service([])
    service.instance.get_torrents = Mock(side_effect=[
        failure, ([_torrent(queued, "stoppedUP", 1)], False),
    ])
    plugin.check_recheck_service(service)
    assert plugin._recheck_torrents["oes"] == [queued]
    plugin.check_recheck_service(service)
    assert service.instance.start_torrents_calls == [[queued]]
    assert not plugin._recheck_torrents["oes"]


def test_failed_start_retries_only_stopped_torrents():
    """启动请求失败后只保留未启动的任务，已在做种的照常出队。"""
    queued, seeding = "a" * 40, "b" * 40
    plugin = _plugin_with_queue("oes", [queued, seeding])
    service = _service([_torrent(queued, "pausedUP", 1), _torrent(seeding, "uploading", 1)])
    service.instance.start_torrents = Mock(side_effect=[False, True])
    plugin.check_recheck_service(service)
    assert plugin._recheck_torrents["oes"] == [queued]
    plugin.check_recheck_service(service)
    assert service.instance.start_torrents.call_args_list == [call(ids=[queued])] * 2
    assert not plugin._recheck_torrents["oes"]


def test_failed_recheck_does_not_consume_attempt():
    """补发校验被拒绝后允许重试，请求成功后仍只补发一次。"""
    queued = "a" * 40
    plugin = _plugin_with_queue("oes", [queued])
    service = _service([_torrent(queued, "stoppedDL", 0)])
    service.instance.recheck_torrents = Mock(side_effect=[False, True])
    plugin.check_recheck_service(service)
    assert queued not in plugin._auto_rechecked
    plugin.check_recheck_service(service)
    plugin.check_recheck_service(service)
    assert service.instance.recheck_torrents.call_args_list == [call(ids=[queued])] * 2
    assert queued in plugin._auto_rechecked


def test_empty_result_only_removes_queried_torrents():
    """成功查无任务时，保留查询期间新入队的种子。"""
    missing, new = "a" * 40, "b" * 40
    plugin = _plugin_with_queue("oes", [missing])
    service = _service([])

    def query(ids):
        assert ids == [missing]
        plugin._IYUUAutoSeed__add_recheck_torrents(service, new)
        return [], False

    service.instance.get_torrents = query
    plugin.check_recheck_service(service)
    assert plugin._recheck_torrents["oes"] == [new]


def test_unrequested_torrents_are_not_started_or_rechecked():
    """下载器返回额外任务时，不启动或校验队列外的暂停任务。"""
    queued = "a" * 40
    plugin = _plugin_with_queue("oes", [queued])
    service = _service([
        _torrent(queued, "checkingUP", 1),
        _torrent("b" * 40, "stoppedUP", 1),
        _torrent("c" * 40, "stoppedDL", 0),
    ])
    plugin.check_recheck_service(service)
    assert service.instance.start_torrents_calls == []
    assert service.instance.recheck_torrents_calls == []
    assert plugin._recheck_torrents["oes"] == [queued]
