"""轮内日志收敛的回归测试：站点跳过按站计数、进度心跳、慢批行与预检结束行。"""

import hashlib
import time
from types import SimpleNamespace
from unittest.mock import Mock

from app.plugins import iyuuautoseed
from app.plugins.iyuuautoseed import IYUUAutoSeed
from app.plugins.iyuuautoseed.iyuu_helper import IyuuHelper

DOWNLOAD_TORRENT = "_IYUUAutoSeed__download_torrent"
PRECHECK = "_IYUUAutoSeed__precheck_sites"
FALLBACK_STATS = "_IYUUAutoSeed__log_fallback_candidate_stats"
SITE_HEALTHY = "_IYUUAutoSeed__site_healthy"
UPDATE_CONFIG = "_IYUUAutoSeed__update_config"


class _Recorder:
    """按级别记录日志文本的 logger 桩，插件走 loguru，caplog 抓不到记录。"""

    def __init__(self):
        self.infos = []
        self.debugs = []
        self.warnings = []
        self.errors = []

    def info(self, message, *args, **kwargs):
        """记录 INFO 文本。"""
        self.infos.append(str(message))

    def debug(self, message, *args, **kwargs):
        """记录 DEBUG 文本。"""
        self.debugs.append(str(message))

    def warning(self, message, *args, **kwargs):
        """记录 WARNING 文本。"""
        self.warnings.append(str(message))

    def error(self, message, *args, **kwargs):
        """记录 ERROR 文本。"""
        self.errors.append(str(message))


class _FakeTorrent(dict):
    """宿主 TorrentInfo 的属性访问替身。"""

    def __getattr__(self, item):
        try:
            return self[item]
        except KeyError:
            raise AttributeError(item)


def _plugin():
    """构造只带运行期状态的插件实例，避免 init_plugin 的外部依赖。"""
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
    return plugin


def _qb_service():
    service = SimpleNamespace(name="QB", type="qbittorrent", instance=Mock())
    service.instance.get_torrents.return_value = ([], False)
    return service


def _completed(hash_str):
    return _FakeTorrent({
        "hash": hash_str, "name": "示例种子", "save_path": "/media/tv",
        "tags": "", "category": "", "state": "stalledUP",
        "total_size": 1000, "completed": 1000, "progress": 1, "availability": 0,
    })


def test_site_skip_only_counts_first_hit_per_site_and_reason():
    """站点跳过按站点与原因累计，只有首次命中才值得再打日志。"""
    plugin = _plugin()

    assert getattr(plugin, "_IYUUAutoSeed__skip_site")("站点流控冷却", "天空") is True
    assert getattr(plugin, "_IYUUAutoSeed__skip_site")("站点流控冷却", "天空") is False
    assert getattr(plugin, "_IYUUAutoSeed__skip_site")("站点流控触发", "天空") is True

    assert plugin.skipped == 3
    assert plugin._skip_reasons == {"站点流控冷却": 2, "站点流控触发": 1}
    assert plugin._site_skips == {"天空": {"站点流控冷却": 2, "站点流控触发": 1}}


def test_round_skip_summary_groups_site_level_skips(monkeypatch):
    """轮末一行汇总：常规原因给总数，站点跳过按站点给合计与明细。"""
    plugin = _plugin()
    plugin.skipped = 7
    plugin._skip_reasons = {"等待重试": 5, "站点流控冷却": 1, "站点流控触发": 1}
    plugin._site_skips = {"天空": {"站点流控冷却": 1, "站点流控触发": 1}}
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    getattr(plugin, "_IYUUAutoSeed__log_skip_summary")()

    assert recorder.infos == [
        "本轮跳过候选 7 条：等待重试 5；按站点：天空 2（站点流控冷却 1、站点流控触发 1）"
    ]


def test_cooldown_skip_logs_once_per_site_per_round(monkeypatch):
    """冷却中的站点后续候选只计数，同站不再逐候选打 INFO。"""
    plugin = _plugin()
    plugin._site_cooldown = {"hdsky.me": time.time() + 60}
    plugin.iyuu_helper = SimpleNamespace(
        get_torrent_url=lambda sid: ("https://hdsky.me/", "download.php?id={}"))
    sites = Mock()
    sites.get_indexer.return_value = {"id": 6, "name": "天空", "domain": "hdsky.me",
                                      "url": "https://hdsky.me/"}
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    service = _qb_service()
    seed = {"sid": 3, "torrent_id": 42, "info_hash": "a" * 40}

    for _ in range(3):
        assert getattr(plugin, DOWNLOAD_TORRENT)(seed, service, "/data", "tv") is False

    cooldown = [line for line in recorder.infos if "站点流控冷却中" in line]
    assert len(cooldown) == 1
    assert plugin.skipped == 3
    assert plugin._skip_reasons["站点流控冷却"] == 3
    assert plugin._site_skips["天空"]["站点流控冷却"] == 3


def test_rate_limit_trigger_logs_once_and_sets_cooldown(monkeypatch):
    """触发流控只打一条，随后同站候选落到冷却分支同样只打一条。"""
    plugin = _plugin()
    plugin.iyuu_helper = SimpleNamespace(
        get_torrent_url=lambda sid: ("https://hdsky.me/", "download.php?id={}"))
    sites = Mock()
    sites.get_indexer.return_value = {"id": 6, "name": "天空", "domain": "hdsky.me",
                                      "url": "https://hdsky.me/"}
    sites.check.return_value = (True, "访问频率过快")
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    service = _qb_service()
    seed = {"sid": 3, "torrent_id": 42, "info_hash": "a" * 40}

    for _ in range(3):
        assert getattr(plugin, DOWNLOAD_TORRENT)(seed, service, "/data", "tv") is False

    triggers = [line for line in recorder.infos if "触发站点流控" in line]
    cooldown = [line for line in recorder.infos if "站点流控冷却中" in line]
    assert len(triggers) == 1
    assert len(cooldown) == 1
    assert "hdsky.me" in plugin._site_cooldown
    assert plugin._skip_reasons == {"站点流控触发": 1, "站点流控冷却": 2}


def test_retrigger_after_cooldown_logs_throttled(monkeypatch):
    """冷却恢复后再次触发按间隔补一行，轮内触发次数照常累加。"""
    plugin = _plugin()
    plugin.iyuu_helper = SimpleNamespace(
        get_torrent_url=lambda sid: ("https://hdsky.me/", "download.php?id={}"))
    sites = Mock()
    sites.get_indexer.return_value = {"id": 6, "name": "天空", "domain": "hdsky.me",
                                      "url": "https://hdsky.me/"}
    sites.check.return_value = (True, "访问频率过快")
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    service = _qb_service()
    seed = {"sid": 3, "torrent_id": 42, "info_hash": "a" * 40}

    def hit():
        # 模拟冷却窗口已过
        plugin._site_cooldown.clear()
        return getattr(plugin, DOWNLOAD_TORRENT)(seed, service, "/data", "tv")

    assert hit() is False
    assert hit() is False
    assert hit() is False

    triggers = [line for line in recorder.infos if "触发站点流控" in line]
    assert triggers == [
        "天空 触发站点流控，本轮跳过该站剩余候选",
        "天空 再次触发站点流控（本轮第 2 次），本轮跳过该站剩余候选",
    ]
    assert plugin._site_skips["天空"]["站点流控触发"] == 3

    plugin._repeat_skip_logs["天空"] = time.time() - 61
    assert hit() is False
    triggers = [line for line in recorder.infos if "触发站点流控" in line]
    assert triggers[-1] == "天空 再次触发站点流控（本轮第 4 次），本轮跳过该站剩余候选"
    assert plugin._site_skips["天空"]["站点流控触发"] == 4


def test_seed_torrents_returns_stats_without_per_batch_logs(monkeypatch):
    """正常批次不再逐批打 INFO，返回统计供下载器汇总行使用。"""
    plugin = _plugin()
    plugin.iyuu_helper = SimpleNamespace(
        get_seed_info=lambda hashs: ({"h1": {"torrent": []}}, "", 0))
    setattr(plugin, PRECHECK, Mock())
    setattr(plugin, FALLBACK_STATS, Mock())
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    result = getattr(plugin, "_IYUUAutoSeed__seed_torrents")(
        hash_strs=[{"hash": "h1", "save_path": "/data", "category": None}],
        service=SimpleNamespace(name="QB", type="qbittorrent"),
        completed_hashes_downloader=set(),
        batch_index=1, batch_total=2)

    assert result == {"returned": 1, "empty": 0}
    assert recorder.infos == []


def test_empty_batch_counts_without_per_batch_info(monkeypatch):
    """空批次（业务 404）只计数进汇总，不逐批写 INFO。"""
    plugin = _plugin()
    plugin.iyuu_helper = SimpleNamespace(
        get_seed_info=lambda hashs: (None, "未查询到可辅种数据", 404))
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    result = getattr(plugin, "_IYUUAutoSeed__seed_torrents")(
        hash_strs=[{"hash": "h1", "save_path": "/data", "category": None}],
        service=SimpleNamespace(name="QB", type="qbittorrent"),
        completed_hashes_downloader=set(),
        batch_index=1, batch_total=2)

    assert result == {"returned": 0, "empty": 1}
    assert recorder.infos == []


def test_slow_batch_gets_one_line_with_elapsed(monkeypatch):
    """只有超过阈值的批次才输出一行批号与耗时。"""
    plugin = _plugin()
    plugin.iyuu_helper = SimpleNamespace(
        get_seed_info=lambda hashs: ({"h1": {"torrent": []}}, "", 0))
    setattr(plugin, PRECHECK, Mock())
    setattr(plugin, FALLBACK_STATS, Mock())
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    clock = iter([100.0, 112.0])
    monkeypatch.setattr(iyuuautoseed.time, "time", lambda: next(clock, 112.0))

    getattr(plugin, "_IYUUAutoSeed__seed_torrents")(
        hash_strs=[{"hash": "h1", "save_path": "/data", "category": None}],
        service=SimpleNamespace(name="QB", type="qbittorrent"),
        completed_hashes_downloader=set(),
        batch_index=4, batch_total=128)

    assert recorder.infos == ["批次 4/128 处理耗时 12.0 秒"]


def test_fast_batch_stays_silent(monkeypatch):
    """正常速度的批次不输出慢批行。"""
    plugin = _plugin()
    plugin.iyuu_helper = SimpleNamespace(
        get_seed_info=lambda hashs: ({"h1": {"torrent": []}}, "", 0))
    setattr(plugin, PRECHECK, Mock())
    setattr(plugin, FALLBACK_STATS, Mock())
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    clock = iter([100.0, 100.8])
    monkeypatch.setattr(iyuuautoseed.time, "time", lambda: next(clock, 100.8))

    getattr(plugin, "_IYUUAutoSeed__seed_torrents")(
        hash_strs=[{"hash": "h1", "save_path": "/data", "category": None}],
        service=SimpleNamespace(name="QB", type="qbittorrent"),
        completed_hashes_downloader=set(),
        batch_index=4, batch_total=128)

    assert recorder.infos == []


def test_precheck_logs_completion_even_when_all_reachable(monkeypatch):
    """预检全部可达也要有结束行，别让整段探测只剩开头一句。"""
    plugin = _plugin()
    plugin.iyuu_helper = SimpleNamespace(
        get_torrent_url=lambda sid: ("https://hdsky.me/", "download.php?id={}"))
    sites = Mock()
    sites.get_indexer.return_value = {"id": 6, "name": "天空", "domain": "hdsky.me",
                                      "url": "https://hdsky.me/"}
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    setattr(plugin, SITE_HEALTHY, lambda *args, **kwargs: True)
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    getattr(plugin, PRECHECK)({"h": {"torrent": [{"sid": 3, "info_hash": "a" * 40}]}})

    assert recorder.infos[0].startswith("站点连通性预检：1 个站点")
    assert recorder.infos[-1].startswith("预检完成：1 站均可达（耗时 ")
    assert plugin._precheck_down == set()


def test_precheck_caches_canonical_domain_for_iyuu_alias(monkeypatch):
    """IYUU 入口域名与本机站点域名不一致时，兜底后的规范域名命中本轮缓存。"""
    plugin = _plugin()
    # IYUU 末日入口 www.agsvpt.com 与本机 AGSVPT 规范域名 agsvpt.cn 不同
    plugin.iyuu_helper = SimpleNamespace(
        get_torrent_url=lambda sid: ("www.agsvpt.com", "api/torrent/genDlToken"))
    sites = Mock()
    sites.get_indexer.return_value = None
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    fallback = Mock(return_value={"id": 48, "name": "AGSVPT", "domain": "agsvpt.cn",
                                  "url": "https://pt.agsvpt.cn/"})
    setattr(plugin, "_IYUUAutoSeed__get_site_by_iyuu", fallback)

    def fake_healthy(site_info, domain):
        plugin._site_healthy[domain] = True
        return True

    healthy = Mock(side_effect=fake_healthy)
    setattr(plugin, SITE_HEALTHY, healthy)
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    for _ in range(2):
        getattr(plugin, PRECHECK)({"h": {"torrent": [{"sid": 93, "info_hash": "a" * 40}]}})

    assert healthy.call_count == 1
    assert fallback.call_count == 1
    assert list(plugin._site_healthy) == ["agsvpt.cn"]
    assert [line for line in recorder.infos if line.startswith("预检完成")] == [
        "预检完成：1 站均可达（耗时 0.0 秒）"]


def test_precheck_cooldown_skip_not_reported_as_reachable(monkeypatch):
    """冷却中的站点不探测，结束行只统计真正探测过的站点。"""
    plugin = _plugin()
    plugin._site_cooldown = {"hdsky.me": time.time() + 60}
    plugin.iyuu_helper = SimpleNamespace(
        get_torrent_url=lambda sid: ("https://hdsky.me/", "download.php?id={}")
        if sid == 3 else ("https://pttime.org/", "download.php?id={}"))
    sites = Mock()
    sites.get_indexer.side_effect = lambda domain: {
        "hdsky.me": {"id": 6, "name": "天空", "domain": "hdsky.me", "url": "https://hdsky.me/"},
        "pttime.org": {"id": 7, "name": "铂金家", "domain": "pttime.org", "url": "https://pttime.org/"},
    }.get(domain)
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    healthy = Mock(return_value=True)
    setattr(plugin, SITE_HEALTHY, healthy)
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    getattr(plugin, PRECHECK)({"h": {"torrent": [
        {"sid": 3, "info_hash": "a" * 40}, {"sid": 9, "info_hash": "b" * 40}]}})

    healthy.assert_called_once_with(
        {"id": 7, "name": "铂金家", "domain": "pttime.org", "url": "https://pttime.org/"},
        "pttime.org")
    assert recorder.infos[-1].startswith("预检完成：1 站均可达，1 站冷却中跳过（耗时 ")


def test_precheck_all_cooldown_skipped_stays_debug(monkeypatch):
    """整批站点都在冷却时不再输出均可达 INFO。"""
    plugin = _plugin()
    plugin._site_cooldown = {"hdsky.me": time.time() + 60}
    plugin.iyuu_helper = SimpleNamespace(
        get_torrent_url=lambda sid: ("https://hdsky.me/", "download.php?id={}"))
    sites = Mock()
    sites.get_indexer.return_value = {"id": 6, "name": "天空", "domain": "hdsky.me",
                                      "url": "https://hdsky.me/"}
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    healthy = Mock(return_value=True)
    setattr(plugin, SITE_HEALTHY, healthy)
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    getattr(plugin, PRECHECK)({"h": {"torrent": [{"sid": 3, "info_hash": "a" * 40}]}})

    healthy.assert_not_called()
    assert not any("均可达" in line for line in recorder.infos)
    assert any("未探测" in line for line in recorder.debugs)


def test_progress_heartbeat_and_downloader_summary(monkeypatch):
    """逐批日志收敛成心跳 + 下载器汇总：3 批里只在跨过心跳间隔时打一条进度。"""
    plugin = _plugin()
    plugin._hash_names = {}
    plugin._notify = False
    service = _qb_service()
    torrents = [_completed(hashlib.sha1(f"seed-{i}".encode()).hexdigest()) for i in range(120)]
    service.instance.get_completed_torrents.return_value = torrents

    def fake_seed_torrents(hash_strs, service, completed_hashes_downloader, **kwargs):
        clock["now"] += 30.0
        return {"returned": len(hash_strs), "empty": 0}

    monkeypatch.setattr(plugin, "_IYUUAutoSeed__seed_torrents", fake_seed_torrents)
    monkeypatch.setattr(plugin.iyuu_helper, "reset_sites", lambda: None)
    monkeypatch.setattr(plugin.iyuu_helper, "get_all_sites", lambda: {})
    setattr(plugin, UPDATE_CONFIG, lambda: None)
    monkeypatch.setattr(type(plugin), "service_infos",
                        property(lambda self: {"QB": service}), raising=True)
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    clock = {"now": 100.0}
    monkeypatch.setattr(iyuuautoseed.time, "time", lambda: clock["now"])

    plugin.auto_seed()

    assert "辅种进度：第 2/3 批" in recorder.infos
    assert [line for line in recorder.infos if "辅种进度" in line] == ["辅种进度：第 2/3 批"]
    assert ("下载器 QB 辅种完成：3 批 / 120 个种子，IYUU 返回 120 条，"
            "空批 0，成功 0，跳过 0") in recorder.infos
    assert not [line for line in recorder.infos if "开始查询辅种" in line]
