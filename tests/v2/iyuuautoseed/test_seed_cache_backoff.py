"""IYUUAutoSeed V2 辅种缓存与站点退避测试。

缓存结构为 ``hash -> {"expire": 过期时间戳, "tries": 已重试次数}``：``expire`` 为 0 表示不再
重试，非 0 到期后放行；旧版 ``list`` 与 ``hash -> 时间戳`` 结构不再兼容，读入时丢弃条目。
404/410 先按 TTL 唤醒重试，达到次数上限后转永久。站点级退避按域名计数，连续取种失败达阈值
后整体跳过，到期自动恢复且不影响其他站点。
"""

import hashlib
import time
from types import SimpleNamespace

import pytest

from app.plugins import iyuuautoseed
from app.plugins.iyuuautoseed import IYUUAutoSeed

HASH = "a" * 40


def _plugin():
    """构造未初始化的插件实例，只使用纯内存方法。"""
    return IYUUAutoSeed()


def _entry(expire, tries=0):
    """按新结构构造一条缓存。"""
    return {"expire": expire, "tries": tries}


def _load(raw):
    return _plugin()._IYUUAutoSeed__load_seed_cache(raw)


def _hit(cache, value):
    return _plugin()._IYUUAutoSeed__cache_hit(cache, value)


def test_legacy_list_cache_is_discarded():
    """旧版 list 结构不再兼容，升级后按空缓存处理并重新尝试。"""
    assert _load([HASH]) == {}


def test_legacy_timestamp_cache_is_discarded():
    """旧版 hash→时间戳 结构整批丢弃，不能退化成永久拉黑。"""
    assert _load({HASH: time.time() + 60, "b" * 40: 0}) == {}


def test_new_dict_cache_roundtrip():
    """新结构回读后保留过期时间与重试次数。"""
    expire = time.time() + 60
    assert _load({HASH: {"expire": expire, "tries": 3}}) == {HASH: {"expire": expire, "tries": 3}}


def test_unparsable_entry_is_dropped():
    """缺 expire 或类型非法时丢弃该条目，重试次数为负时归零。"""
    cache = _load({
        HASH: {"tries": 1},
        "b" * 40: {"expire": "abc", "tries": 0},
        "c" * 40: {"expire": 0, "tries": -5},
    })
    assert HASH not in cache
    assert "b" * 40 not in cache
    assert cache["c" * 40] == _entry(0.0, 0)


def test_expired_entry_is_released():
    """过期条目不再命中缓存，下一轮会重试。"""
    assert _hit({HASH: _entry(time.time() - 1)}, HASH) is False
    assert _hit({HASH: _entry(time.time() + 60)}, HASH) is True


def test_permanent_entry_never_expires():
    """expire 为 0 表示不再重试，永久命中；缺失的 hash 不算命中。"""
    assert _hit({HASH: _entry(0)}, HASH) is True
    assert _hit({}, HASH) is False


def test_trim_keeps_expired_entry_for_retry_count():
    """未超上限时不清过期条目，否则 TTL 重试计数会被抹掉。"""
    plugin = _plugin()
    cache = {HASH: _entry(time.time() - 5, 2), "b" * 40: _entry(0)}
    plugin._IYUUAutoSeed__trim_seed_cache(cache)
    assert cache[HASH]["tries"] == 2
    assert "b" * 40 in cache


def test_trim_prefers_earliest_expiring():
    """超上限时先淘汰最早过期的暂态条目，永久条目保留。"""
    plugin = _plugin()
    plugin._seed_cache_max_items = 2
    cache = {"a" * 40: _entry(time.time() + 999),
             "b" * 40: _entry(time.time() + 111),
             "c" * 40: _entry(0)}
    plugin._IYUUAutoSeed__trim_seed_cache(cache)
    assert "b" * 40 not in cache
    assert "c" * 40 in cache


def test_gone_seed_keeps_retrying_until_limit():
    """404/410 在未达上限前每次都给新的 TTL，并累加重试次数。"""
    plugin = _plugin()
    plugin._permanent_error_caches = {}
    for attempt in range(plugin._failed_cache_max_retries):
        plugin._IYUUAutoSeed__cache_gone_seed(HASH, "site")
        entry = plugin._permanent_error_caches[HASH]
        assert entry["expire"] > time.time(), f"第 {attempt + 1} 次应仍可到期重试"
        assert entry["tries"] == attempt + 1


def test_gone_seed_turns_permanent_after_limit():
    """用尽重试次数后转永久，不再被 TTL 唤醒。"""
    plugin = _plugin()
    plugin._permanent_error_caches = {HASH: _entry(time.time() - 1, plugin._failed_cache_max_retries)}
    plugin._IYUUAutoSeed__cache_gone_seed(HASH, "site")
    assert plugin._permanent_error_caches[HASH] == _entry(0.0, 0)
    assert _hit(plugin._permanent_error_caches, HASH) is True


def test_gone_seed_counts_survive_expiry():
    """计数跟着已过期的条目继续累加，不会每轮从头计。"""
    plugin = _plugin()
    plugin._permanent_error_caches = {HASH: _entry(time.time() - 1, 2)}
    assert _hit(plugin._permanent_error_caches, HASH) is False
    plugin._IYUUAutoSeed__cache_gone_seed(HASH, "site")
    assert plugin._permanent_error_caches[HASH]["tries"] == 3


def test_site_backoff_isolated_per_domain():
    """一个站点退避不影响其他站点。"""
    plugin = _plugin()
    plugin._site_backoff = {}
    for _ in range(plugin._site_backoff_threshold):
        plugin._IYUUAutoSeed__mark_site_backoff("a.example")
    assert plugin._IYUUAutoSeed__site_available("a.example") is False
    assert plugin._IYUUAutoSeed__site_available("b.example") is True


def test_site_backoff_expires():
    """退避窗口到期后站点恢复，并清掉记录。"""
    plugin = _plugin()
    plugin._site_backoff = {"a.example": {"fails": 3, "until": time.time() - 1}}
    assert plugin._IYUUAutoSeed__site_available("a.example") is True
    assert "a.example" not in plugin._site_backoff


def test_site_backoff_cleared_after_success():
    """取种成功后清除站点失败计数。"""
    plugin = _plugin()
    plugin._site_backoff = {"a.example": {"fails": 2, "until": 0}}
    plugin._IYUUAutoSeed__clear_site_backoff("a.example")
    assert "a.example" not in plugin._site_backoff


def _bstr(value: bytes) -> bytes:
    return str(len(value)).encode() + b":" + value


def _torrent(info: bytes) -> bytes:
    """把 info 字典包成最小种子文件。"""
    return b"d" + _bstr(b"announce") + _bstr(b"http://tracker.local") + _bstr(b"info") + info + b"e"


def test_info_hash_matches_target():
    """详情页候选种子按 info_hash 与 IYUU 目标比对。"""
    plugin = _plugin()
    info = (b"d" + _bstr(b"length") + b"i1024e" + _bstr(b"name") + _bstr(b"test.iso")
            + _bstr(b"piece length") + b"i16384e" + _bstr(b"pieces") + _bstr(b"a" * 20) + b"e")
    assert plugin._IYUUAutoSeed__torrent_info_hash(_torrent(info)) == hashlib.sha1(info).hexdigest()


def test_info_hash_rejects_other_torrent():
    """同页其他种子（合集/多版本）不能被当成目标。"""
    plugin = _plugin()
    info_a = b"d" + _bstr(b"name") + _bstr(b"a.iso") + b"e"
    info_b = b"d" + _bstr(b"name") + _bstr(b"b.iso") + b"e"
    assert plugin._IYUUAutoSeed__torrent_info_hash(_torrent(info_a)) \
        != hashlib.sha1(info_b).hexdigest()


def test_info_hash_invalid_content():
    """无法解析的内容返回空串，调用方按失败处理。"""
    plugin = _plugin()
    assert plugin._IYUUAutoSeed__torrent_info_hash(b"not-a-torrent") == ""
    assert plugin._IYUUAutoSeed__torrent_info_hash(b"d" + _bstr(b"info") + b"e") == ""


def test_info_hash_ignores_lookalike_keys():
    """announce/comment 里出现 4:info 时不得误当作 info 字典。"""
    plugin = _plugin()
    info = b"d" + _bstr(b"name") + _bstr(b"a.iso") + b"e"
    content = (b"d" + _bstr(b"announce") + _bstr(b"http://tracker.local/?4:info")
               + _bstr(b"comment") + _bstr(b"4:info") + _bstr(b"info") + info + b"e")
    assert plugin._IYUUAutoSeed__torrent_info_hash(content) == hashlib.sha1(info).hexdigest()


@pytest.mark.parametrize("code,msg,aborted,reason", [
    (0, "无数据", False, None),                     # 接口正常但没有可辅种数据
    (401, "unauthorized", True, "auth"),            # 英文 msg 也要认出是鉴权问题
    (403, "forbidden", True, "auth"),
    (429, "too many", True, "api"),
    (500, "server error", True, "api"),
    (502, "bad gateway", True, "api"),
    (None, "网络错误", True, "api"),
    (-1, "未知业务码", True, "api"),                # 未知码按接口失败处理，不静默跳过
    (404, "未查询到可辅种数据", True, "empty"),     # 官方 SDK 只认 code==0，业务 404 同样是错误
])
def test_iyuu_failure_aborts_round(code, msg, aborted, reason):
    """code==0 不算故障；鉴权、限流、5xx 与业务 404 都要中止本轮。"""
    plugin = _plugin()
    plugin._token = "token"
    plugin._auto_downloader = None
    plugin._iyuu_aborted = False
    plugin._abort_reason = None
    plugin._error_caches = {}
    plugin.iyuu_helper = SimpleNamespace(
        get_seed_info=lambda hashs: (None, msg, code))
    plugin._IYUUAutoSeed__seed_torrents(
        hash_strs=[{"hash": HASH, "save_path": "/data", "category": None}],
        service=SimpleNamespace(name="QB"),
        completed_hashes_downloader=set())
    assert plugin._iyuu_aborted is aborted
    assert plugin._abort_reason == reason


def test_missing_token_is_reported_as_auth_reason():
    """令牌缺失单独归类，通知不能笼统写成接口异常。"""
    plugin = _plugin()
    plugin._token = "token"
    plugin._auto_downloader = None
    plugin._iyuu_aborted = False
    plugin._abort_reason = None
    plugin._error_caches = {}
    plugin.iyuu_helper = SimpleNamespace(
        get_seed_info=lambda hashs: (None, "请求缺少token", 0))
    plugin._IYUUAutoSeed__seed_torrents(
        hash_strs=[{"hash": HASH, "save_path": "/data", "category": None}],
        service=SimpleNamespace(name="QB"),
        completed_hashes_downloader=set())
    assert plugin._abort_reason == "auth"


def test_auth_reason_does_not_depend_on_chinese_message():
    """鉴权原因不能只靠中文子串判定，英文响应同样要归到 auth。"""
    plugin = _plugin()
    plugin._token = "token"
    plugin._auto_downloader = None
    plugin._iyuu_aborted = False
    plugin._abort_reason = None
    plugin._error_caches = {}
    plugin.iyuu_helper = SimpleNamespace(
        get_seed_info=lambda hashs: (None, "Unauthorized", 401))
    plugin._IYUUAutoSeed__seed_torrents(
        hash_strs=[{"hash": HASH, "save_path": "/data", "category": None}],
        service=SimpleNamespace(name="QB"),
        completed_hashes_downloader=set())
    assert plugin._abort_reason == "auth"


def test_report_sids_keeps_only_configured_sites(monkeypatch):
    """只上报本机已配置并能匹配到的 IYUU 站点。"""
    plugin = _plugin()
    plugin._sites = [6]
    plugin.iyuu_helper = SimpleNamespace(get_all_sites=lambda: {
        3: {"site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc"},
        9: {"site": "hdhome", "nickname": "家园", "base_url": "hdhome.org"},
    })
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: SimpleNamespace(get_indexers=lambda: [
        {"id": 6, "name": "M-Team", "domain": "m-team.io", "url": "https://kp.m-team.io/"},
    ]))
    assert plugin._IYUUAutoSeed__report_sids() == [3]
