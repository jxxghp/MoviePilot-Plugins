"""严格准入场景只使用合成数据和下载器替身。"""
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.plugins import brushflow as module
from app.plugins.brushflow import BrushFlow, BrushTaskConfig, TorrentInfo


@pytest.fixture
def strict(monkeypatch):
    plugin = BrushFlow()
    task = BrushTaskConfig(dict(id="guard", tag="managed", site_id=7, downloader="qb", strict_admission=True,
                                min_free_minutes=12, site_hr_active=True, hr="no", maxdlcount=4, disksize=8))
    plugin._task_configs = {task.id: task}
    plugin._task_context = threading.local()
    plugin._global_maxdlcount = 6
    plugin._global_disksize = 9
    data = {}
    plugin._get_task_data = lambda key, field: data.get((key, field))
    plugin._save_task_data = lambda key, field, value: data.update({(key, field): value})
    qb = MagicMock()
    qb.get_torrents.return_value = ([], False)
    qb.is_inactive.return_value = False
    helper = MagicMock()
    helper.is_downloader.return_value = True
    helper.get_service.return_value = SimpleNamespace(instance=qb, name="qb")
    monkeypatch.setattr(module, "DownloaderHelper", lambda: helper)
    candidate = TorrentInfo(site=7, site_name="示例", title="样本", size=2**20, downloadvolumefactor=0,
                            freedate=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
                            enclosure="sample")
    chain = MagicMock()
    chain.download_torrent.return_value = (b"sample", None, None)
    monkeypatch.setattr(module, "DownloadChain", lambda: chain)
    meta = SimpleNamespace(info_hash="pending", files=["sample"], total_size=candidate.size)
    monkeypatch.setattr(module.Torrent, "from_string", lambda _: meta)
    with plugin._task_scope(task.id):
        yield plugin, task, candidate, qb, chain, meta


@pytest.mark.parametrize("expiry", [None, "", "unknown", "2001-05-01T00:00:00Z", "soon"])
def test_expiry_blocks_before_fetch(strict, expiry):
    plugin, task, candidate, qb, chain, _ = strict
    candidate.freedate = ((datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
                          if expiry == "soon" else expiry)
    assert not plugin._BrushFlow__evaluate_conditions_for_brush(candidate, {})[0]
    assert not plugin._BrushFlow__download(candidate, {})
    chain.download_torrent.assert_not_called()
    qb.add_torrent.assert_not_called()


def test_deadline_rechecked_after_wait(strict, monkeypatch):
    plugin, task, candidate, qb, chain, _ = strict
    now = module.time.time()
    def fetch(_):
        monkeypatch.setattr(module.time, "time", lambda: now + 7000)
        return b"sample", None, None
    chain.download_torrent.side_effect = fetch
    assert not plugin._BrushFlow__download(candidate, {})
    chain.download_torrent.assert_called_once()
    qb.add_torrent.assert_not_called()


def test_rate_floor_and_global_limit_first(strict):
    plugin, task, candidate, qb, chain, meta = strict
    task.dl_speed = 1
    candidate.size = 2**26
    assert plugin._strict_candidate(task, candidate)
    task.dl_speed = None
    meta.total_size = 11 * 2**30
    assert "全局" in plugin._BrushFlow__evaluate_size_condition_for_brush(0, meta.total_size)[1]
    assert not plugin._BrushFlow__download(candidate, {})
    qb.add_torrent.assert_not_called()


@pytest.mark.parametrize("flag,labels,accept", [(False, [], False), (False, ["免考核"], True),
                                                 (None, ["免考核"], False), (True, ["免考核"], False)])
def test_require_positive_exemption(strict, flag, labels, accept):
    plugin, task, candidate, *_ = strict
    task.site_hr_active, task.hr, task.non_hr_label = False, "yes", "免考核"
    candidate.hit_and_run, candidate.labels = flag, labels
    assert plugin._BrushFlow__evaluate_conditions_for_brush(candidate, {})[0] is accept


@pytest.mark.parametrize("live", [([], True), (None, False), ([dict(hash="new", tags="managed")], False)])
def test_bad_inventory(strict, live):
    plugin, task, _, qb, *_ = strict
    qb.get_torrents.return_value = live
    assert not plugin._BrushFlow__evaluate_pre_conditions_for_brush(False)[0]


@pytest.mark.parametrize("response", [(False, []), (True, []), True])
def test_delayed_add_reserves_capacity_and_concurrency(strict, response):
    plugin, task, candidate, qb, _, meta = strict
    qb.add_torrent.return_value = response
    qb.get_torrent_id_by_tag.return_value = None
    assert not plugin._BrushFlow__download(candidate, {})
    records = plugin._current_task_data("torrents")
    plugin._BrushFlow__update_undeleted_torrents_missing_in_downloader(records, ["pending"], [])
    assert plugin._calculate_global_seeding_size() == meta.total_size
    assert plugin._strict_inventory(task)
    if response == (False, []):
        qb.get_torrent_id_by_tag.assert_not_called()
    qb.get_torrents.return_value = ([dict(hash="pending", tags="managed", total_size=meta.total_size,
                                          state="stalledUP", progress=1)], False)
    assert "考核" in plugin._strict_inventory(task)
    task.site_hr_active = False
    assert plugin._strict_inventory(task) is None
    qb.get_torrents.return_value[0][0]["progress"] = .1
    task.maxdlcount = 1
    assert "任务" in plugin._strict_inventory(task)
    plugin._global_maxdlcount = 1
    assert "全局" in plugin._strict_inventory(task)


def test_legacy_default_and_subscription_filter(strict):
    plugin, task, candidate, *_ = strict
    assert BrushTaskConfig({}).strict_admission is False
    assert BrushTaskConfig(task.to_dict()).min_free_minutes == 12
    candidate.description = "Example"
    assert not plugin._BrushFlow__filter_torrents_contains_subscribe([candidate], {"example"})


def test_two_candidates_one_delayed_response(strict, monkeypatch):
    plugin, task, candidate, qb, chain, meta = strict
    browse = MagicMock()
    other = TorrentInfo(**{**vars(candidate), "title": "另一项"})
    browse.browse.return_value = [candidate, other]
    monkeypatch.setattr(module, "TorrentsChain", lambda: browse)
    monkeypatch.setattr(plugin, "_BrushFlow__send_add_message", MagicMock())
    monkeypatch.setattr(plugin, "eventmanager", MagicMock())
    qb.add_torrent.return_value = True, []
    qb.get_torrent_id_by_tag.return_value = meta.info_hash
    report = plugin._new_run_report("brush")
    plugin._BrushFlow__brush_site_torrents(SimpleNamespace(name="示例", id=7, domain=None), {}, {}, set(), report, 0)
    assert report["added_count"] == 1 and report["result"] == "precondition_blocked"
    assert chain.download_torrent.call_count == qb.add_torrent.call_count == 1
    assert plugin._calculate_global_seeding_size() == meta.total_size


def test_last_check_rejection_releases_only_new_reservation(strict, monkeypatch):
    plugin, task, candidate, qb, _, meta = strict
    now = module.time.time()
    saved = []
    previous = {"kept": {"site": 8, "size": 123, "deleted": True}}
    records = dict(previous)

    def save(key, field, rows):
        saved.append(json.loads(json.dumps(rows)))
        # 写入预占后，剩余免费时间跌破门槛。
        monkeypatch.setattr(module.time, "time", lambda: now + 7000)

    plugin._save_task_data = save
    plugin._get_task_data = lambda key, field: dict(saved[-1]) if saved and field == "torrents" else {}
    assert not plugin._BrushFlow__download(candidate, records)
    qb.add_torrent.assert_not_called()
    assert meta.info_hash in saved[0]
    assert records == plugin._current_task_data("torrents") == previous
    assert plugin._strict_inventory(task) is None
    candidate.freedate = datetime.fromtimestamp(now + 15000, timezone.utc).isoformat()
    qb.add_torrent.return_value = True
    qb.get_torrent_id_by_tag.return_value = meta.info_hash
    assert plugin._BrushFlow__download(candidate, plugin._current_task_data("torrents")) == meta.info_hash
    qb.add_torrent.assert_called_once()


def test_request_timeout_keeps_reservation(strict):
    plugin, task, candidate, qb, _, meta = strict
    qb.add_torrent.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        plugin._BrushFlow__download(candidate, {})
    qb.add_torrent.assert_called_once()
    assert meta.info_hash in plugin._current_task_data("torrents")
    assert plugin._strict_inventory(task)


@pytest.mark.parametrize("bucket", ["torrents", "archived", "unmanaged"])
@pytest.mark.parametrize("target", [7, 8])
def test_assessment_follows_original_site_after_rebind(strict, bucket, target):
    plugin, owner, _, qb, *_ = strict
    original = owner.site_id
    plugin._save_task_data(owner.id, bucket, {"old": {"site": str(original), "size": 123}})
    if bucket == "torrents":
        qb.get_torrents.return_value = ([dict(hash="old", tags=owner.brush_tag, total_size=123,
                                              state="stalledUP", progress=1)], False)
    owner.site_id = 8
    fresh = BrushTaskConfig(dict(id="fresh", site_id=original, tag="fresh", downloader="qb",
                                 strict_admission=True, site_hr_active=True))
    plugin._task_configs[fresh.id] = fresh
    reason = plugin._strict_inventory(fresh if target == original else owner)
    if target == original:
        assert reason and "考核" in reason
    else:
        assert reason is None


@pytest.mark.parametrize("row", [{}, {"site": None}, {"site": True}, {"site": 0}, {"site": "invalid"},
                                 {"site": 8, "site_id": 7}])
def test_unknown_assessment_site_blocks_only_whole_site_mode(strict, row):
    plugin, task, *_ = strict
    plugin._task_configs["other"] = BrushTaskConfig(dict(id="other", site_id=8, downloader="qb"))
    plugin._save_task_data("other", "archived", {"old": row})
    assert plugin._strict_inventory(task)
    task.site_hr_active = False
    assert plugin._strict_inventory(task) is None


@pytest.mark.parametrize("replacement", [None, {"site": 8, "size": 456}])
def test_readback_disagreement_does_not_send_or_overwrite(strict, replacement):
    plugin, _, candidate, qb, _, meta = strict
    records = {}
    saved = []
    other = {"other": {"site": 8, "size": 123}}
    if replacement:
        other[meta.info_hash] = replacement

    def save(key, field, rows):
        saved.append(dict(rows) if saved else dict(other))

    plugin._save_task_data = save
    plugin._get_task_data = lambda key, field: dict(saved[-1]) if saved and field == "torrents" else {}
    assert not plugin._BrushFlow__download(candidate, records)
    qb.add_torrent.assert_not_called()
    assert saved[-1] == records == other


@pytest.fixture
def aliases(strict, monkeypatch):
    plugin, task, *_ = strict
    subscription = SimpleNamespace(id=1, name="示例中文名", year="2020", season=None,
                                   type=module.MediaType.MOVIE.value, media_source="fixture", media_id="one")
    monkeypatch.setattr(module, "SubscribeOper", lambda: SimpleNamespace(list=lambda: [subscription]))
    monkeypatch.setattr(module, "MetaInfo", lambda name: SimpleNamespace())
    plugin._subscribe_infos = {}
    recognize = MagicMock()
    monkeypatch.setattr(plugin, "chain", SimpleNamespace(recognize_media=recognize), raising=False)
    return plugin, task, subscription, recognize


@pytest.mark.parametrize("failure", [None, LookupError(), SimpleNamespace(names=[]),
                                     SimpleNamespace(names=[" "]), SimpleNamespace(names="invalid")])
@pytest.mark.parametrize("legacy_first", [False, True])
def test_subscription_alias_recovery(aliases, failure, legacy_first):
    plugin, task, subscription, recognize = aliases
    resolved = SimpleNamespace(names=["示例译名"], original_title="Sample Original")
    recognize.side_effect = [failure] * (2 if legacy_first else 1) + [resolved]
    if legacy_first:
        task.strict_admission = False
        assert plugin._BrushFlow__get_subscribe_titles() == {subscription.name}
        task.strict_admission = True
    with pytest.raises(RuntimeError, match="订阅别名"):
        plugin._BrushFlow__get_subscribe_titles()
    titles = plugin._BrushFlow__get_subscribe_titles()
    assert titles == {subscription.name, "示例译名", "Sample Original"}
    rows = [TorrentInfo(title=subscription.name), TorrentInfo(title="示例译名"),
            TorrentInfo(title="样本", description="sample original"), TorrentInfo(title="无关")]
    assert plugin._BrushFlow__filter_torrents_contains_subscribe(rows, titles) == rows[-1:]
    assert plugin._BrushFlow__get_subscribe_titles() == titles
    assert recognize.call_count == (3 if legacy_first else 2)


def test_subscription_identity_changes_invalidate_aliases(aliases):
    plugin, task, subscription, recognize = aliases
    recognize.side_effect = [SimpleNamespace(names=["旧别名"]), None]
    assert "旧别名" in plugin._BrushFlow__get_subscribe_titles()
    subscription.media_id = "two"
    with pytest.raises(RuntimeError, match="订阅别名"):
        plugin._BrushFlow__get_subscribe_titles()
    task.except_subscribe = False
    assert plugin._BrushFlow__get_subscribe_titles() == set()
    assert recognize.call_count == 2


def test_strict_unresolved_subscription_stops_before_browsing(aliases, monkeypatch):
    plugin, task, _, recognize = aliases
    recognize.return_value = None
    monkeypatch.setattr(module, "SiteOper", MagicMock())
    monkeypatch.setattr(plugin, "_validate_task_reference", lambda _: True)
    monkeypatch.setattr(plugin, "_BrushFlow__evaluate_pre_conditions_for_brush", lambda: (True, None))
    browse = MagicMock()
    monkeypatch.setattr(plugin, "_BrushFlow__brush_site_torrents", browse)
    with pytest.raises(RuntimeError, match="订阅别名"):
        plugin._run_brush(task, plugin._new_run_report("brush"))
    browse.assert_not_called()
