"""容量预演不调用下载、删除或写入接口。"""
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.plugins import brushflow as module
from app.plugins.brushflow import BrushFlow, BrushTaskConfig
from app.plugins.brushflow.models import ReclaimEvidence, ReclaimPreview
from app.plugins.brushflow.preview import plan_reclaim


@pytest.fixture
def sample(tmp_path):
    now = int(time.time())
    task = BrushTaskConfig(dict(id="sample", tag="managed", site_id=7, downloader="qb", strict_admission=True,
                                min_free_minutes=8, non_hr_label="免考核", save_path=str(tmp_path)))
    records, live, proof = {}, {}, {}
    for key, size, uploaded in [("low", 40, 2), ("high", 12, 10), ("mid", 24, 3)]:
        path = tmp_path / key
        path.write_bytes(b"x" * size)
        records[key] = dict(task_id=task.id, site=7, strict_owned=True, size=size, hit_and_run=False,
                            uploaded=0, sample_at=now-3600)
        live[key] = dict(hash=key, tags="managed", state="stalledUP", content_path=str(path), total_size=size,
                         completion_on=now-90000, last_activity=now-5400, progress=1, uploaded=uploaded, upspeed=0)
        proof[key] = ReclaimEvidence(duty="exempt", exclusive=True, checked_at=now)
    return task, records, live, proof, now


@pytest.mark.parametrize("deficit,expected", [(0, []), (38, ["low"]), (55, ["low", "mid"]), (77, [])])
def test_minimal_plan_or_nothing(sample, deficit, expected):
    task, records, live, proof, now = sample
    result = plan_reclaim(task, records, live, proof, deficit, now)
    assert [item["hash"] for item in result["selected"]] == expected
    assert result["freed"] == sum(records[key]["size"] for key in expected)


@pytest.mark.parametrize("change", ["tag", "new", "linked", "soft", "missing", "expired", "partial", "other",
                                    "active", "duty", "unowned", "stale", "reset", "subscription", "unknown"])
def test_protected(sample, change, tmp_path):
    task, records, live, proof, now = sample
    item, record = live["low"], records["low"]
    if change == "tag":
        item["tags"] += ",extra"
    elif change == "new":
        item["completion_on"] = now - 60
    elif change == "linked":
        os.link(item["content_path"], tmp_path / "shared")
    elif change == "soft":
        (tmp_path / "alias").symlink_to(item["content_path"])
        item["content_path"] = str(tmp_path / "alias")
    elif change == "missing":
        del proof["low"]
    elif change == "expired":
        proof["low"].checked_at -= 600
    elif change == "partial":
        item["progress"] = .9
    elif change == "active":
        item["upspeed"] = 10
    elif change == "other":
        record["task_id"] = "different"
    elif change == "duty":
        record["site_hr_active"] = True
    elif change == "unowned":
        record.pop("strict_owned")
    elif change == "stale":
        record["sample_at"] = now - 90000
    elif change == "reset":
        record["uploaded"] = 20
    elif change == "subscription":
        item["category"] = "subscription"
    else:
        record["hit_and_run"] = None
    result = plan_reclaim(task, records, live, proof, 40, now)
    assert "low" in result["protected"]
    assert result["selected"] == [] and result["freed"] == 0


def test_release_only_applies_to_preview(sample):
    task, records, live, proof, now = sample
    records["low"]["hit_and_run"] = True
    proof["low"].duty = "released"
    assert plan_reclaim(task, records, live, proof, 40, now)["freed"] == 40
    assert records["low"]["hit_and_run"] is True


@pytest.fixture
def api(sample, monkeypatch):
    task, records, live, proof, now = sample
    plugin = BrushFlow()
    plugin._task_configs = {task.id: task}
    plugin._task_context = threading.local()
    plugin._get_task_data = lambda key, field: records if field == "torrents" else {}
    plugin._save_task_data = MagicMock()
    plugin._global_maxdlcount = None
    plugin._global_disksize = 96 / 2**30
    plugin._get_site_name = lambda _: "示例"
    qb = MagicMock()
    qb.is_inactive.return_value = False
    qb.get_torrents.return_value = list(live.values()), False
    helper = MagicMock()
    helper.get_service.return_value = SimpleNamespace(instance=qb)
    helper.is_downloader.return_value = True
    monkeypatch.setattr(module, "DownloaderHelper", lambda: helper)
    monkeypatch.setattr(module, "SubscribeOper", lambda: SimpleNamespace(list=lambda: []))
    monkeypatch.setattr(module, "TorrentsChain", MagicMock(side_effect=AssertionError))
    payload = ReclaimPreview(title="样本", size=60, subscription_excluded=True, hit_and_run=False,
                             downloadvolumefactor=0, labels=["免考核"], evidence=proof,
                             freedate=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    return plugin, qb, payload


def test_read_only_api(sample, api):
    task, records, live, proof, now = sample
    plugin, qb, payload = api
    older = BrushTaskConfig(dict(id="older", tag="older", downloader="qb"))
    plugin._task_configs[older.id] = older
    history = {"low": dict(deleted=True, hit_and_run=False)}
    plugin._get_task_data = lambda key, field: (
        (records if key == task.id else history) if field == "torrents" else {}
    )
    shared = dict(live["low"], tags="older, managed")
    for snapshot in ([shared, live["mid"], live["high"]], [shared, *live.values()]):
        qb.get_torrents.return_value = snapshot, False
        blocked = plugin.preview_reclaim(task.id, payload)
        assert blocked.success and not blocked.data["selected"]
        assert history["low"]["deleted"] is True
    qb.get_torrents.return_value = list(live.values()), False
    response = plugin.preview_reclaim(task.id, payload)
    assert response.success and response.data["freed"] == response.data["deficit"] == 40
    for duty in (True, None):
        history["low"]["hit_and_run"] = duty
        protected = plugin.preview_reclaim(task.id, payload)
        assert protected.success and "low" in protected.data["protected"] and not protected.data["freed"]
    history["low"].update(hit_and_run=False, site_hr_active=True)
    assert not plugin.preview_reclaim(task.id, payload).data["freed"]
    history["low"]["site_hr_active"] = False
    assert plugin.preview_reclaim(task.id, payload).data["freed"] == 40
    # 改绑后原站点的新任务仍须受原记录保护，预演不能绕开严格准入。
    fresh = BrushTaskConfig(dict(id="fresh", tag="fresh", site_id=task.site_id, downloader="qb",
                                 strict_admission=True, min_free_minutes=8, site_hr_active=True, hr="no"))
    task.site_id = 8
    plugin._task_configs[fresh.id] = fresh
    plugin._get_task_data = lambda key, field: records if key == task.id and field == "torrents" else {}
    blocked = plugin.preview_reclaim(fresh.id, payload)
    assert blocked.success and "考核" in blocked.data["reason"] and not blocked.data["selected"]
    payload.freedate = None
    assert not plugin.preview_reclaim(task.id, payload).data["selected"]
    payload.subscription_excluded = False
    assert not plugin.preview_reclaim(task.id, payload).data["selected"]
    plugin._save_task_data.assert_not_called()
    qb.add_torrent.assert_not_called()
    qb.delete_torrents.assert_not_called()


def test_shared_path_and_unknown_statistics(sample):
    task, records, live, proof, now = sample
    live["another"] = dict(content_path=live["low"]["content_path"])
    assert not plan_reclaim(task, records, live, proof, 40, now)["selected"]
    plugin = BrushFlow()
    plugin._build_site_ratio_status = MagicMock(return_value=dict(enabled=True, available=True, reached=False,
                                                                  updated_at="2001-01-01 00:00:00"))
    assert not plugin._evaluate_site_ratio_control(task)[0]


@pytest.mark.parametrize("other", ["alias", "unresolved", "unrelated"])
def test_other_parent_alias(sample, tmp_path, other):
    task, records, live, proof, now = sample
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    target = {"alias": "low", "unresolved": "missing", "unrelated": "high"}[other]
    live["peer"] = dict(content_path=str(alias / target))
    result = plan_reclaim(task, records, live, proof, 40, now)
    assert result["freed"] == (40 if other == "unrelated" else 0)
    if other == "alias":
        assert [r["hash"] for r in plan_reclaim(task, records, live, proof, 20, now)["selected"]] == ["mid"]


def test_scheduled_upload_window(sample, monkeypatch):
    task, records, live, proof, now = sample
    plugin = BrushFlow()
    plugin._task_context = threading.local()
    plugin._task_configs = {task.id: task}
    helper = MagicMock()
    helper.is_downloader.return_value = True
    helper.get_service.return_value.instance.is_inactive.return_value = False
    monkeypatch.setattr(module, "DownloaderHelper", lambda: helper)
    row = records["low"]
    row.pop("sample_at")
    with plugin._task_scope(task.id):
        for tick in range(12):
            at = now + tick * 300
            monkeypatch.setattr(time, "time", lambda: at)
            proof["low"].checked_at = at
            count = tick if tick < 7 else tick - 7
            live["low"]["uploaded"] = count
            plugin._BrushFlow__update_torrent_tasks_state([live["low"]], records)
            assert row["uploaded"] == count
            result = plan_reclaim(task, records, live, proof, 40, at)
            if 3 <= tick < 7 or tick >= 10:
                assert result["freed"] == 40
                assert result["selected"][0]["rate"] == pytest.approx(1 / 300 / 40)
            else:
                assert result["freed"] == 0


@pytest.mark.parametrize("age,allowed", [(899, False), (900, True), (86400, True), (86401, False)])
def test_sample_age_boundaries(sample, age, allowed):
    task, records, live, proof, now = sample
    records["low"]["sample_at"] = now - age
    assert bool(plan_reclaim(task, records, live, proof, 40, now)["freed"]) is allowed


@pytest.mark.parametrize("case", [
    "leaf", "parent", "hard", "broken", "empty", "partial", "duplicate", "error", "unrelated",
])
def test_peer_file_manifest(sample, api, tmp_path, case):
    from qbittorrentapi import TorrentFilesList

    plugin, qb, payload = api
    task, _, live, _, _ = sample
    peer = tmp_path / "peer"
    peer.mkdir()
    (peer / "other").write_bytes(b"x")
    target = tmp_path / "low"
    if case == "parent":
        (peer / "alias").symlink_to(tmp_path, target_is_directory=True)
        leaf = peer / "alias" / "low"
    else:
        leaf = peer / "leaf"
        if case == "hard":
            os.link(target, leaf)
        elif case == "unrelated":
            leaf.write_bytes(b"x" * 40)
        else:
            leaf.symlink_to(tmp_path / "missing" if case == "broken" else target)
    if case == "leaf":
        assert target.stat().st_nlink == 1
    files = [dict(index=0, name="peer/other", size=1),
             dict(index=1, name=leaf.relative_to(tmp_path).as_posix(), size=40)]
    if case == "duplicate":
        files[1]["index"] = 0
    if case == "error":
        qb.get_files.side_effect = OSError
    qb.get_files.return_value = TorrentFilesList(files[:{"empty": 0, "partial": 1}.get(case, 2)])
    row = dict(hash="peer", save_path=str(tmp_path), content_path=str(peer), total_size=41, tags="")
    qb.get_torrents.return_value = [row, *live.values()], False
    result = plugin.preview_reclaim(task.id, payload)
    assert result.success and result.data["freed"] == (40 if case == "unrelated" else 0)
    assert [r["hash"] for r in result.data["selected"]] == (["low"] if case == "unrelated" else [])
    qb.get_files.assert_called_once_with("peer")
    plugin._save_task_data.assert_not_called()
    qb.add_torrent.assert_not_called()
    qb.delete_torrents.assert_not_called()


@pytest.mark.parametrize("case", ["independent", "linked", "extra", "truncated", "no-deficit"])
def test_directory_candidate(sample, api, tmp_path, case):
    task, _, live, _, _ = sample
    plugin, qb, payload = api
    folder = tmp_path / "managed"
    folder.mkdir()
    (tmp_path / "low").rename(folder / "file")
    live["low"].update(content_path=str(folder), save_path=str(tmp_path))
    files = {"low": [dict(index=0, name="managed/file", size=40)]}
    if case == "linked":
        peer = tmp_path / "peer"
        peer.mkdir()
        (peer / "file").symlink_to(folder / "file")
        live["peer"] = dict(hash="peer", tags="", content_path=str(peer), save_path=str(tmp_path), total_size=40)
        files["peer"] = [dict(index=0, name="peer/file", size=40)]
    if case == "extra":
        (folder / "attachment").write_bytes(b"")
    if case == "truncated":
        (folder / "file").write_bytes(b"x")
    if case == "no-deficit":
        plugin._global_disksize = 1
    qb.get_torrents.return_value = list(live.values()), False
    qb.get_files.side_effect = files.__getitem__
    result = plugin.preview_reclaim(task.id, payload)
    assert result.success and result.data["freed"] == (40 if case == "independent" else 0)
    assert qb.get_files.call_count == (0 if case == "no-deficit" else len(files))
    qb.delete_torrents.assert_not_called()
