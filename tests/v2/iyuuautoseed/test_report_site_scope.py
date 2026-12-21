"""IYUUAutoSeed V2 站点上报口径与回退候选归属统计的回归测试（#1491）。"""

from types import SimpleNamespace

from app.plugins import iyuuautoseed
from app.plugins.iyuuautoseed import IYUUAutoSeed


def _indexer(site_id, name, domain, url=None):
    """构造站点助手返回的最小 indexer 记录。"""
    return {"id": site_id, "name": name, "domain": domain, "url": url or f"https://{domain}/"}


class _SiteHelper:
    """只提供 get_indexers 的站点助手桩。"""

    def __init__(self, indexers):
        self._indexers = indexers
        self.calls = 0

    def get_indexers(self):
        """返回预置的本机站点列表。"""
        self.calls += 1
        return self._indexers


def _plugin(indexers, iyuu_sites, selected=None, fallback_attempted=True):
    """构造只带站点匹配依赖的插件实例，避免走完整配置装配。"""
    plugin = object.__new__(IYUUAutoSeed)
    plugin._sites = selected
    plugin.iyuu_helper = SimpleNamespace(
        fallback_attempted=fallback_attempted,
        get_all_sites=lambda: iyuu_sites,
        get_site_info=lambda sid: iyuu_sites.get(sid) or iyuu_sites.get(str(sid)),
    )
    return plugin


class _Recorder:
    """捕获 DEBUG 日志的 logger 桩。"""

    def __init__(self):
        self.debugs = []

    def debug(self, message, *args, **kwargs):
        """记录 DEBUG 文本。"""
        self.debugs.append(str(message))

    def info(self, *args, **kwargs):
        """忽略 INFO 日志。"""

    def warning(self, *args, **kwargs):
        """忽略 WARNING 日志。"""

    def error(self, *args, **kwargs):
        """忽略 ERROR 日志。"""


def test_report_sids_recovers_site_dropped_by_forward_ambiguity(monkeypatch):
    """一个本机站点对上多个 IYUU 站点时正向匹配会整体丢弃，反向按取种口径应补回。"""
    indexers = [_indexer(6, "M-Team", "m-team.io")]
    iyuu_sites = {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
        9: {"site": "m-team", "nickname": "馒头", "base_url": "kp.m-team.cc"},
    }
    plugin = _plugin(indexers, iyuu_sites, selected=[6])
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: _SiteHelper(indexers))

    assert plugin._IYUUAutoSeed__report_sids() == [3, 9]


def test_report_sids_keeps_forward_match_when_reverse_is_ambiguous(monkeypatch):
    """同域多个本机入口时反向命中不唯一，正向唯一命中仍应上报，不得回归漏报。"""
    indexers = [_indexer(6, "MT-A", "m-team.io"), _indexer(7, "MT-B", "m-team.cc")]
    iyuu_sites = {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
    }
    plugin = _plugin(indexers, iyuu_sites, selected=[6, 7])
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: _SiteHelper(indexers))

    assert plugin._IYUUAutoSeed__report_sids() == [3]


def test_report_sids_reverse_respects_selected_sites(monkeypatch):
    """反向匹配命中但不在插件勾选范围的本机站点不上报。"""
    indexers = [_indexer(6, "M-Team", "m-team.io"), _indexer(7, "HDHome", "hdhome.org")]
    iyuu_sites = {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
        9: {"site": "hdhome", "nickname": "家园", "base_url": "hdhome.org"},
    }
    plugin = _plugin(indexers, iyuu_sites, selected=[6])
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: _SiteHelper(indexers))

    assert plugin._IYUUAutoSeed__report_sids() == [3]


def test_report_sids_reads_indexers_once(monkeypatch):
    """一轮上报只取一次本机站点列表，不在每个 IYUU 站点上重复调用。"""
    indexers = [_indexer(6, "M-Team", "m-team.io"), _indexer(7, "HDHome", "hdhome.org")]
    iyuu_sites = {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
        9: {"site": "hdhome", "nickname": "家园", "base_url": "hdhome.org"},
        11: {"site": "onlythere", "nickname": "别家", "base_url": "onlythere.net"},
    }
    plugin = _plugin(indexers, iyuu_sites, selected=[6])
    helper = _SiteHelper(indexers)
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: helper)

    assert plugin._IYUUAutoSeed__report_sids() == [3]
    assert helper.calls == 1


def test_report_and_reseed_match_by_site_url(monkeypatch):
    """本机 domain 与 url 不一致时，上报与取种回退仍按同一口径经 url 命中。"""
    indexers = [_indexer(6, "LocalIndexer", "old-mteam.invalid", url="https://kp.m-team.cc/")]
    iyuu_sites = {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
    }
    plugin = _plugin(indexers, iyuu_sites, selected=[6])
    helper = _SiteHelper(indexers)
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: helper)

    assert plugin._IYUUAutoSeed__report_sids() == [3]
    site = plugin._IYUUAutoSeed__get_site_by_iyuu(3, helper)
    assert site and site["id"] == 6


def test_unselected_duplicate_does_not_block_selected_site(monkeypatch):
    """未勾选的同域重复站点不参与唯一性判断，已勾选站点仍可上报并被取种反查。"""
    indexers = [_indexer(6, "MT-A", "m-team.io"), _indexer(8, "MT-B", "m-team.cc")]
    iyuu_sites = {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
    }
    plugin = _plugin(indexers, iyuu_sites, selected=[6])
    helper = _SiteHelper(indexers)
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: helper)

    assert plugin._IYUUAutoSeed__report_sids() == [3]
    site = plugin._IYUUAutoSeed__get_site_by_iyuu(3, helper)
    assert site and site["id"] == 6


def test_report_sids_names_unmatched_local_sites(monkeypatch):
    """本机站点没映射上 IYUU 时，DEBUG 汇总要点出站名。"""
    indexers = [_indexer(6, "OnlyLocal", "onlylocal.org")]
    iyuu_sites = {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
    }
    plugin = _plugin(indexers, iyuu_sites)
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: _SiteHelper(indexers))
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    assert plugin._IYUUAutoSeed__report_sids() == []
    assert any("未匹配 IYUU 站点：OnlyLocal" in message for message in recorder.debugs)


def test_fallback_candidate_stats_split_unmatched_and_unselected(monkeypatch):
    """回退全量后的候选统计能区分本机缺站与未勾选站点。"""
    indexers = [_indexer(6, "M-Team", "m-team.io"), _indexer(7, "HDHome", "hdhome.org")]
    iyuu_sites = {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
        9: {"site": "hdhome", "nickname": "家园", "base_url": "hdhome.org"},
        11: {"site": "onlythere", "nickname": "别家", "base_url": "onlythere.net"},
    }
    plugin = _plugin(indexers, iyuu_sites, selected=[6])
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: _SiteHelper(indexers))
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    plugin._IYUUAutoSeed__log_fallback_candidate_stats({
        "hash-a": {"torrent": [{"sid": 3}, {"sid": 11}]},
        "hash-b": {"torrent": {"sid": 9}},
    })

    assert len(recorder.debugs) == 1
    message = recorder.debugs[0]
    assert "来自 3 个站点、3 条" in message
    assert "无法匹配本机站点 1 个/1 条" in message
    assert "不在已勾选辅种站点 1 个/1 条" in message


def test_fallback_candidate_stats_only_logs_once_per_round(monkeypatch):
    """同一轮多个批次只统计一次，没走回退的轮次不输出该统计。"""
    indexers = [_indexer(6, "M-Team", "m-team.io")]
    iyuu_sites = {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
    }
    seed_list = {"hash-a": {"torrent": [{"sid": 3}]}}
    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: _SiteHelper(indexers))
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)

    plugin = _plugin(indexers, iyuu_sites, fallback_attempted=True)
    plugin._IYUUAutoSeed__log_fallback_candidate_stats(seed_list)
    plugin._IYUUAutoSeed__log_fallback_candidate_stats(seed_list)
    assert len(recorder.debugs) == 1

    plugin = _plugin(indexers, iyuu_sites, fallback_attempted=False)
    plugin._IYUUAutoSeed__log_fallback_candidate_stats(seed_list)
    assert len(recorder.debugs) == 1
