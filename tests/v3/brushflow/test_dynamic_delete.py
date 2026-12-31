"""单任务动态删种回归测试，下载器及持久化均使用替身。"""

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from transmission_rpc import Torrent

from app.plugins import brushflow
from app.plugins.brushflow import BrushFlow, BrushTaskConfig

GIB = 1024**3
BRUSH_TAG = "刷流-测试"


@pytest.fixture
def runtime(monkeypatch):
    task = BrushTaskConfig(
        {
            "id": "dynamic-delete",
            "name": "测试",
            "site_id": 1,
            "notify": False,
            "downloader": "qb",
            "tag": BRUSH_TAG,
            "proxy_delete": True,
            "delete_size_range": "4-5",
            "delete_except_tags": "辅种",
            "seed_time": 72,
        }
    )
    plugin = object.__new__(BrushFlow)
    plugin._task_configs = {task.id: task}
    plugin._task_context = threading.local()

    downloader = Mock()
    downloader.is_inactive.return_value = False
    downloader.delete_torrents.return_value = True
    service = SimpleNamespace(instance=downloader)
    helper = Mock()
    helper.get_service.return_value = service
    monkeypatch.setattr(brushflow, "DownloaderHelper", lambda: helper)
    monkeypatch.setattr(plugin, "_validate_task_reference", Mock(return_value=True))
    monkeypatch.setattr(plugin, "_cleanup_unused_task_tag", Mock())
    monkeypatch.setattr(plugin, "_recalculate_statistics", Mock())

    def run(torrents, *, mode="task", other=None, history=None, order=None):
        transmission = bool(torrents) and isinstance(torrents[0], Torrent)
        client = "transmission" if transmission else "qbittorrent"
        helper.is_downloader.side_effect = lambda name, **kwargs: name == client
        task.proxy_delete = mode != "normal"
        if order:
            task.seed_time = 1
        owned = (
            [dict(hash=t.hash_string, name=t.name, total_size=t.total_size) for t in torrents]
            if transmission else [t for t in torrents if order or BRUSH_TAG in t["tags"].split(",")]
        )
        records = {
            torrent["hash"]: {
                "title": torrent["name"],
                "size": torrent["total_size"],
                "hit_and_run": False,
                "deleted": False,
            }
            for torrent in owned
        }
        task_data = {"torrents": records, "unmanaged": {}}
        if other:
            plugin._task_configs[other.id] = other
        monkeypatch.setattr(plugin, "_get_task_data", lambda owner, key: (
            task_data.get(key) if owner == task.id else history if key == "torrents" else {}
        ))
        monkeypatch.setattr(plugin, "_save_task_data", Mock())
        downloader.get_torrents.return_value = (torrents, False)
        report = {}
        if mode == "global":
            plugin._task_locks = {}
            plugin._global_proxy_delete = True
            plugin._global_delete_size_range = task.delete_size_range
            plugin._send_global_dynamic_delete_summary = Mock()
        if order:
            for owner in order:
                if downloader.delete_torrents.called:
                    downloader.get_torrents.return_value = ([], False)
                with plugin._task_scope(other.id if owner == "A" else task.id):
                    plugin._run_check(other if owner == "A" else task, {})
                if mode == "global":
                    plugin._run_global_dynamic_delete()
        elif mode == "global":
            report["deleted_count"] = plugin._run_global_dynamic_delete()
        else:
            with plugin._task_scope(task.id):
                plugin._run_check(task, report)
        return records, report

    return downloader, run


def _transmission(*, hours=10, **fields):
    done = int(time.time()) - hours * 3600
    return Torrent(fields=dict(id=1, name="sample", hashString="reused", totalSize=6 * GIB,
                               percentDone=1.0, addedDate=done - 1000, doneDate=done,
                               activityDate=done, uploadRatio=1, uploadedEver=6 * GIB,
                               downloadedEver=6 * GIB, trackerList="", **fields))


@pytest.mark.parametrize("transmission", [False, True])
@pytest.mark.parametrize("mode", ["normal", "task", "global"])
@pytest.mark.parametrize("order", ["AB", "BA"])
@pytest.mark.parametrize("tags", [f"older, {BRUSH_TAG}", f"{BRUSH_TAG}, 刷流", BRUSH_TAG])
def test_readded_hash_uses_live_tags_before_other_task_refresh(runtime, mode, order, tags, transmission):
    downloader, run = runtime
    older = BrushTaskConfig(dict(id="older", tag="older", downloader="qb", notify=False, seed_time=100))
    history = {"reused": dict(size=6 * GIB, deleted=True, hit_and_run=False)}
    torrent = _torrent("reused", 6, tags)
    torrent.update(completion_on=int(time.time()) - 36000, seeding_time=36000)
    if transmission:
        torrent = _transmission(labels=tags.split(","))
    downloader.get_completed_torrents.return_value = [torrent]
    run([torrent], mode=mode, other=older, history=history, order=order)
    if tags == BRUSH_TAG:
        downloader.delete_torrents.assert_called_once_with(ids=["reused"], delete_file=True)
    else:
        downloader.delete_torrents.assert_not_called()
        downloader.qbc.torrents_reannounce.assert_not_called()
        # 只有 qB 会按标签重新接管，Transmission 只读取归属。
        assert history["reused"]["deleted"] is transmission


@pytest.mark.parametrize("mode", ["normal", "task", "global"])
@pytest.mark.parametrize("fields", [
    {}, {"labels": None}, {"labels": []}, {"labels": BRUSH_TAG}, {"labels": [BRUSH_TAG, None]},
    {"labels": [BRUSH_TAG, " "]}, {"labels": ["other"]}, {"labels": [f"older,{BRUSH_TAG}"]},
])
def test_transmission_unknown_ownership_protects_history(runtime, mode, fields):
    downloader, run = runtime
    older = BrushTaskConfig(dict(id="older", enabled=False, downloader="qb", tag="older"))
    history = {"reused": dict(size=6 * GIB, deleted=True, hit_and_run=False)}
    torrent = _transmission(**fields)
    downloader.get_completed_torrents.return_value = [torrent]
    run([torrent], mode=mode, other=older, history=history, order="B")
    downloader.delete_torrents.assert_not_called()
    assert history["reused"]["deleted"] is True


@pytest.mark.parametrize("mode", ["normal", "task", "global"])
@pytest.mark.parametrize("case", ["absent", "invalid", "ambiguous", "duplicate", "unreadable"])
def test_unconfirmed_live_ownership_does_not_drop_records(runtime, mode, case):
    downloader, run = runtime
    older = BrushTaskConfig(dict(id="older", tag="older", downloader="qb", notify=False, seed_time=100))
    history = {"reused": dict(size=6 * GIB, deleted=True, hit_and_run=False)}
    torrent = _torrent("reused", 6, old=True)
    live = [torrent]
    if case == "absent":
        torrent.pop("tags")
    elif case == "invalid":
        torrent["tags"] = [BRUSH_TAG]
    elif case == "ambiguous":
        torrent["tags"] = f"{BRUSH_TAG},, "
    elif case == "duplicate":
        live.insert(0, dict(torrent, tags="older"))
    else:
        class Unreadable(dict):
            def get(self, key, default=None):
                if key == "tags":
                    raise ValueError
                return super().get(key, default)
        live = [Unreadable(torrent)]
    records, _ = run(live, mode=mode, other=older, history=history, order="BA")
    downloader.delete_torrents.assert_not_called()
    downloader.qbc.torrents_reannounce.assert_not_called()
    assert not records["reused"]["deleted"] and history["reused"]["deleted"]


@pytest.mark.parametrize("mode", ["normal", "task", "global"])
@pytest.mark.parametrize("transmission", [False, True])
@pytest.mark.parametrize("case,allowed", [
    ("retired", True), ("different_downloader", True), ("active", False),
    ("shared", False), ("unknown", False), ("hr", False), ("whole_site", False),
    ("strict", False), ("ambiguous", False), ("extra_label", False),
])
def test_cross_task_history(runtime, mode, case, allowed, transmission):
    downloader, run = runtime
    other = BrushTaskConfig(dict(id="older", enabled=case == "shared", notify=False, tag="older",
                                 downloader="second" if case == "different_downloader" else "qb",
                                 site_hr_active=case == "whole_site", strict_admission=case == "strict",
                                 proxy_delete=True, seed_time=1))
    row = dict(size=6 * GIB, deleted=case not in {"active", "shared", "different_downloader"},
               hit_and_run=case == "hr")
    if case == "unknown":
        row.pop("hit_and_run")
    if case == "ambiguous":
        row["deleted"] = "false"
    tags = BRUSH_TAG + {"shared": ",older", "extra_label": ",other"}.get(case, "")
    torrent = _torrent("reused", 6, tags, old=True)
    if transmission:
        torrent = _transmission(hours=80, labels=tags.split(","))
    downloader.get_completed_torrents.return_value = [torrent]
    records, report = run([torrent], mode=mode, other=other, history={"reused": row})
    assert report["deleted_count"] == int(allowed)
    assert records["reused"]["deleted"] is allowed
    if allowed:
        downloader.delete_torrents.assert_called_once_with(ids=["reused"], delete_file=True)
    else:
        downloader.delete_torrents.assert_not_called()
        downloader.qbc.torrents_reannounce.assert_not_called()


def _torrent(torrent_hash, size, tags=BRUSH_TAG, *, old=False):
    return {
        "hash": torrent_hash,
        "name": torrent_hash,
        "total_size": size * GIB,
        "tags": tags,
        "progress": 1,
        "completion_on": 1 if old else int(time.time()),
    }


@pytest.mark.parametrize("has_conditional_match", [False, True])
def test_empty_fallback_keeps_only_the_existing_plan(runtime, has_conditional_match):
    downloader, run = runtime
    protected = _torrent("protected", 5, f"{BRUSH_TAG},辅种")
    outside = _torrent("outside", 2, "教程", old=True)
    torrents = [protected, outside]
    if has_conditional_match:
        torrents.append(_torrent("conditional", 1, old=True))
    downloader.get_completed_torrents.return_value = [outside]

    records, report = run(torrents)

    downloader.get_completed_torrents.assert_not_called()
    if has_conditional_match:
        downloader.delete_torrents.assert_called_once_with(ids=["conditional"], delete_file=True)
        assert records["conditional"]["deleted"] is True
    else:
        downloader.delete_torrents.assert_not_called()
    assert records["protected"]["deleted"] is False
    assert report["deleted_count"] == int(has_conditional_match)


def test_fallback_ignores_hashes_outside_the_remaining_candidates(runtime):
    downloader, run = runtime
    protected = _torrent("protected", 4, f"{BRUSH_TAG},辅种", old=True)
    outside = _torrent("outside", 2, "教程", old=True)
    eligible = _torrent("eligible", 2)
    downloader.get_completed_torrents.return_value = [outside, protected, eligible]

    records, report = run([protected, outside, eligible])

    downloader.get_completed_torrents.assert_called_once_with(ids=["eligible"])
    downloader.delete_torrents.assert_called_once_with(ids=["eligible"], delete_file=True)
    assert records["protected"]["deleted"] is False
    assert records["eligible"]["deleted"] is True
    assert report["deleted_count"] == 1


def test_failed_fallback_query_keeps_condition_matches(runtime):
    downloader, run = runtime
    conditional = _torrent("conditional", 1, old=True)
    eligible = _torrent("eligible", 5)
    downloader.get_completed_torrents.return_value = None

    records, report = run([conditional, eligible])

    downloader.get_completed_torrents.assert_called_once_with(ids=["eligible"])
    downloader.delete_torrents.assert_called_once_with(ids=["conditional"], delete_file=True)
    assert records["conditional"]["deleted"] is True
    assert records["eligible"]["deleted"] is False
    assert report["deleted_count"] == 1
