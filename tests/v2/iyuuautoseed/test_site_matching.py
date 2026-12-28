"""IYUU 站点解析和辅种下载入口的回归测试。"""

import hashlib
import time
from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from requests import Response

from app.plugins import iyuuautoseed
from app.plugins.iyuuautoseed import IYUUAutoSeed
from app.plugins.iyuuautoseed.iyuu_helper import IyuuHelper


def _bstr(value: bytes) -> bytes:
    return str(len(value)).encode() + b":" + value


# 目标种子内容与其真实 info_hash，取种后要按 hash 校验通过才允许添加
_TORRENT_INFO = b"d" + _bstr(b"length") + b"i1e" + _bstr(b"name") + _bstr(b"test.iso") + b"e"
SEED_HASH = hashlib.sha1(_TORRENT_INFO).hexdigest()
TORRENT_CONTENT = b"d" + _bstr(b"info") + _TORRENT_INFO + b"e"


@pytest.fixture
def reseed(monkeypatch):
    plugin = object.__new__(IYUUAutoSeed)
    plugin.iyuu_helper = IyuuHelper("")
    plugin._sites = [6]
    plugin._labelsafterseed = "辅种"
    plugin._addhosttotag = True
    plugin._recheck_torrents = {}
    plugin._success_caches = {}
    plugin._api_bases = {}
    plugin._site_cooldown = {}
    plugin._site_healthy = {}
    plugin._site_probe_note = {}
    plugin._site_down = set()
    plugin._site_down_reason = {}
    plugin._site_ok = set()
    plugin._site_fail_streak = {}
    plugin._site_fail_rounds = {}
    plugin._site_hold_until = {}
    plugin._site_round_counts = {}
    plugin._site_round_limit = 100
    plugin._credential_sites = set()
    plugin._error_caches = {}
    plugin._permanent_error_caches = {}
    plugin._failure_reasons = {}
    plugin._site_fail_counts = {}
    seed = {"sid": 3, "torrent_id": 42, "info_hash": SEED_HASH}
    service = SimpleNamespace(name="TR", type="transmission", instance=Mock())
    service.instance.get_torrents.return_value = ([], None)
    service.instance.add_torrent.return_value = SimpleNamespace(hashString="added-hash")
    sites = Mock()
    request = Mock()
    torrent = Mock()
    sites.check.return_value = (False, "")
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    monkeypatch.setattr(iyuuautoseed, "RequestUtils", request)
    monkeypatch.setattr(iyuuautoseed, "TorrentHelper", lambda: torrent)
    return SimpleNamespace(plugin=plugin, seed=seed, service=service, sites=sites,
                           request=request, torrent=torrent)


def _download(reseed, source, template="api/torrent/genDlToken", **meta):
    """按指定 IYUU 站点信息执行一次辅种下载。"""
    site_meta = {"base_url": source, "download_page": template}
    site_meta.update(meta)
    reseed.plugin.iyuu_helper._sites = {3: site_meta}
    return reseed.plugin._IYUUAutoSeed__download_torrent(reseed.seed, reseed.service, "/data", "tv")


def test_api_uses_mp_site_url_first(reseed):
    """API 端点优先用 MP 站点地址，用户配镜像域名时自然走镜像。"""
    site = {"id": 6, "name": "M-Team", "domain": "m-team.io", "url": "https://kp.m-team.io/",
            "apikey": "test-key", "proxy": True}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    reseed.request.return_value.post_res.return_value.json.return_value = {
        "data": "https://download.example/torrent"
    }
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is True

    reseed.sites.check.assert_called_once_with("m-team.io")
    assert reseed.request.call_args.kwargs["headers"]["x-api-key"] == "test-key"
    # UA 必须走请求库参数，写进 headers 会被站点判为浏览器访问
    assert "User-Agent" not in reseed.request.call_args.kwargs["headers"]
    reseed.request.return_value.post_res.assert_called_once_with(
        "https://kp.m-team.io/api/torrent/genDlToken", params={"id": 42}
    )
    assert reseed.torrent.download_torrent.call_args.kwargs["proxy"] is True
    reseed.service.instance.add_torrent.assert_called_once_with(
        content=TORRENT_CONTENT, download_dir="/data", is_paused=True, labels=["辅种", "M-Team"]
    )


def test_skyeysnow_matched_by_site_name(reseed):
    """IYUU 与 MoviePilot 使用不同天雪域名时按站点名命中，并用本地站点的 Cookie 下载。"""
    site = {"id": 6, "name": "天雪", "domain": "skyeysnow.com", "url": "https://skyeysnow.com/",
            "cookie": "test-cookie", "ua": "test-ua"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "skyey2.com", "download.php?id={}&passkey={passkey}",
                     nickname="天雪", site="skyey") is True

    reseed.sites.check.assert_called_once_with("skyeysnow.com")
    reseed.torrent.download_torrent.assert_called_once_with(
        url="https://skyeysnow.com/download.php?id=42",
        cookie="test-cookie", ua="test-ua", proxy=None
    )
    reseed.service.instance.add_torrent.assert_called_once()


def test_exact_match_takes_priority_and_respects_site_selection(reseed):
    reseed.sites.get_indexer.side_effect = {
        "m-team.cc": {"id": 7, "url": "https://kp.m-team.cc/"},
        "m-team.io": {"id": 6, "url": "https://zp.m-team.io/"},
    }.get

    assert _download(reseed, "api.m-team.cc") is False

    reseed.sites.get_indexer.assert_called_once_with("m-team.cc")
    reseed.sites.check.assert_not_called()
    reseed.request.assert_not_called()


def test_matched_site_respects_rate_limit(reseed, monkeypatch):
    """域名主体命中后仍按本地站点域名走流控；流控只记冷却窗口，不封站也不原地等待。"""
    site = {"id": 6, "name": "M-Team", "domain": "m-team.io", "url": "https://kp.m-team.io/",
            "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    reseed.sites.check.return_value = (True, "触发站点流控")
    waits = []
    monkeypatch.setattr(iyuuautoseed.time, "sleep", lambda seconds: waits.append(seconds))

    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is False

    reseed.sites.check.assert_called_with("m-team.io")
    reseed.request.assert_not_called()
    # 不原地等待：只记窗口，本轮剩余候选跳过，站点本身不判不可用
    assert waits == []
    assert reseed.plugin._site_cooldown["m-team.io"] > time.time()
    assert reseed.plugin._site_down == set()


def test_rate_limit_window_ends_then_seed_downloads(reseed, monkeypatch):
    """一次流控只影响当轮，窗口过去后该站照常取种并添加。"""
    site = {"id": 6, "name": "示例站", "domain": "pt.example.cn", "url": "https://pt.example.cn/",
            "cookie": "uid=1", "ua": "test-ua"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    reseed.sites.check.return_value = (True, "站点限流：Request frequency limit, please try in 5 seconds.")
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "https://pt.example.cn/", "download.php?id={}",
                     nickname="示例站", site="example") is False
    assert list(reseed.plugin._site_cooldown.values())[0] > time.time()
    assert reseed.plugin._site_down == set()

    # 窗口过期后放行
    reseed.plugin._site_cooldown = {}
    reseed.sites.check.return_value = (False, "")

    assert _download(reseed, "https://pt.example.cn/", "download.php?id={}",
                     nickname="示例站", site="example") is True
    assert reseed.plugin.success == 1


def test_rate_limit_long_window_is_kept_whole(reseed):
    """长窗口原样保留，不被截成短窗口反复重试，冷却期内该站直接跳过。"""
    plugin = reseed.plugin
    plugin._site_cooldown = {"m-team.io": time.time() + 3600}

    assert plugin._IYUUAutoSeed__site_cooldown_ready("m-team.io") is False
    assert plugin._site_cooldown["m-team.io"] > time.time() + 3000
    assert plugin._site_down == set()


def test_rate_limit_cooldown_skips_following_seeds(reseed):
    """冷却窗口内该站后续候选直接跳过，不再打站点。"""
    plugin = reseed.plugin
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [
        {"id": 6, "name": "M-Team", "domain": "m-team.io", "url": "https://kp.m-team.io/",
         "apikey": "test-key"},
    ]
    plugin._site_cooldown = {"m-team.io": time.time() + 60}

    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is False

    reseed.sites.check.assert_not_called()
    reseed.request.assert_not_called()
    assert plugin.skipped == 1


def test_quota_wording_without_status_skips_round(reseed):
    """配额文案没有状态码时只本轮跳过，不写站点窗口，也不判种子失效。"""
    site = {"id": 6, "name": "示例站", "domain": "pt.example.cn", "url": "https://pt.example.cn/",
            "cookie": "uid=1"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    reseed.torrent.download_torrent.return_value = (
        None, None, None, None, "站点限流：本站每小时下载数已达上限")

    assert _download(reseed, "https://pt.example.cn/", "download.php?id={}",
                     nickname="示例站", site="example") is False

    assert reseed.plugin._site_cooldown == {}
    assert reseed.plugin._permanent_error_caches == {}


@pytest.mark.parametrize("template, method", [
    ("download.php?hash={hash}", "get_res"),
    ("torrents/download/{id}.{rsskey}", "get_res"),
    ("api/torrent/genDlToken", "post_res"),
    ("v1/api/torrents/{}/download-link", "post_res"),
    ("download.php?id={id}&hash={hash}", "post_res"),
])
def test_enclosure_429_stops_fallback_without_penalizing_seed(reseed, template, method):
    """取链接遇 429 即停，不换端点、不回退详情页、不记种子或凭据失败。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    plugin._hash_names = {SEED_HASH: "Example title"}
    plugin._rss_keys = {}
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org", "url": "https://www.example.org/",
        "apikey": "test-key", "cookie": "test-cookie",
    }
    # requests 的 429 响应布尔值为假，仍需区分限流与无响应。
    response = Response()
    response.status_code = 429
    response.headers["Retry-After"] = "90"
    request = reseed.request.return_value
    request.get_res.return_value = request.post_res.return_value = response

    assert not _download(reseed, "example.org", template)
    assert not _download(reseed, "example.org", template)
    assert getattr(request, method).call_count == 1
    assert request.get_res.call_count + request.post_res.call_count == 1
    reseed.torrent.download_torrent.assert_not_called()
    reseed.service.instance.add_torrent.assert_not_called()
    assert not plugin._api_bases
    assert not plugin._site_down and not plugin._credential_sites and not plugin._site_fail_streak
    assert not plugin._permanent_error_caches and not plugin._error_caches
    assert plugin._site_cooldown["example.org"] > time.time()
    assert plugin._site_skips["示例站"] == {"站点流控触发": 1, "站点流控冷却": 1}


@pytest.mark.parametrize("header, delay", [
    ("90", 90), (formatdate(1700007200, usegmt=True), 7200), (None, 30), ("bad", 30),
])
def test_enclosure_429_cooldown_expires_per_site(reseed, monkeypatch, header, delay):
    """按秒数或 HTTP 日期冷却，缺失或无效时使用默认窗口，其他站仍可取种。"""
    now = 1700000000
    monkeypatch.setattr(iyuuautoseed, "time", SimpleNamespace(time=lambda: now))
    plugin = reseed.plugin
    plugin._sites = [6, 7]
    reseed.sites.get_indexer.side_effect = lambda domain: {
        "id": 6 if domain == "example.org" else 7, "name": domain,
        "domain": domain, "url": f"https://{domain}/", "apikey": "test-key",
    }
    plugin._site_healthy["example.org"] = True
    response = Response()
    response.status_code = 429
    if header is not None:
        response.headers["Retry-After"] = header
    ok = Mock(status_code=200)
    ok.json.return_value = {"data": "https://download.example/torrent"}
    request = reseed.request.return_value
    request.post_res.side_effect = [response, ok, ok]
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert not _download(reseed, "example.org")
    assert plugin._site_cooldown == {"example.org": now + delay}
    assert _download(reseed, "example.net")
    now += delay - 1
    assert not _download(reseed, "example.org")
    now += 1
    assert _download(reseed, "example.org")
    assert not plugin._site_cooldown
    assert request.post_res.call_count == 3


def test_unexpired_cooldown_survives_new_round_and_skips_precheck(reseed, monkeypatch):
    """下一轮早于冷却到期时，连通性预检也不能提前请求该站。"""
    plugin = reseed.plugin
    plugin._notify = False
    until = time.time() + 3600
    plugin._site_cooldown = {"example.org": until, "expired.example": time.time() - 1}
    plugin.iyuu_helper._sites = {3: {"base_url": "example.org", "download_page": "download.php?id={}"}}
    reseed.sites.get_indexer.return_value = {"id": 6, "url": "https://example.org/"}
    reseed.service.instance.get_completed_torrents.return_value = []
    monkeypatch.setattr(type(plugin), "service_infos", property(lambda self: {"TR": reseed.service}))
    monkeypatch.setattr(plugin.iyuu_helper, "reset_sites", lambda: None)
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__report_sids", lambda: [3])
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__update_config", lambda: None)
    probe = Mock(return_value=True)
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__site_healthy", probe)

    plugin.auto_seed()
    plugin._IYUUAutoSeed__precheck_sites({"hash": {"torrent": [reseed.seed]}})
    probe.assert_not_called()
    assert plugin._site_cooldown == {"example.org": until}


def test_api_falls_back_to_iyuu_host(reseed):
    """MP 站点地址取不到时退回 IYUU 清单给的主机（m-team 这类 API 在独立子域）。"""
    site = {"id": 6, "name": "M-Team", "domain": "m-team.io", "url": "https://kp.m-team.io/",
            "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": "https://download.example/torrent"}
    reseed.request.return_value.post_res.side_effect = [None, response]
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is True

    urls = [call.args[0] for call in reseed.request.return_value.post_res.call_args_list]
    assert urls == ["https://kp.m-team.io/api/torrent/genDlToken",
                    "https://api.m-team.cc/api/torrent/genDlToken"]


def test_api_base_without_guessed_api_prefix(reseed):
    """站点地址是多级域名时 api. 前缀只加在注册域名上，不会拼成 api.test.test-m-team.test 这类主机。"""
    site = {"id": 6, "name": "馒头", "domain": "test.test-m-team.test",
            "url": "https://test.test-m-team.test/", "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": "https://download.example/torrent"}
    reseed.request.return_value.post_res.side_effect = [None, None, response]
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is True

    urls = [call.args[0] for call in reseed.request.return_value.post_res.call_args_list]
    assert urls == ["https://test.test-m-team.test/api/torrent/genDlToken",
                    "https://api.m-team.cc/api/torrent/genDlToken",
                    "https://test-m-team.test/api/torrent/genDlToken"]
    assert not any("api.test" in url for url in urls)


def test_api_path_template_falls_back_to_iyuu_api_host(reseed):
    """API 挂在独立子域时（piggo），MP 站点地址失败后退回 IYUU 的 api 主机。"""
    site = {"id": 6, "name": "馒头", "domain": "piggo.me", "url": "https://piggo.me/",
            "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": "https://download.example/torrent"}
    reseed.request.return_value.post_res.side_effect = [None, response]
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.piggo.me", "v1/api/torrents/genDlToken",
                     nickname="馒头", site="m-team") is True

    urls = [call.args[0] for call in reseed.request.return_value.post_res.call_args_list]
    assert urls == ["https://piggo.me/v1/api/torrents/genDlToken",
                    "https://api.piggo.me/v1/api/torrents/genDlToken"]


def test_api_endpoint_falls_back_to_registered_domain(reseed):
    """未收录的多级后缀会把注册域名切错，最后一级仍用注册域名兜住。"""
    site = {"id": 6, "name": "馒头", "domain": "foo.web.id", "url": "https://foo.web.id/",
            "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": "https://download.example/torrent"}
    reseed.request.return_value.post_res.side_effect = [None, None, response]
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.old-host.id", "v1/api/torrents/genDlToken",
                     nickname="馒头", site="m-team") is True

    urls = [call.args[0] for call in reseed.request.return_value.post_res.call_args_list]
    assert urls == ["https://foo.web.id/v1/api/torrents/genDlToken",
                    "https://api.old-host.id/v1/api/torrents/genDlToken",
                    "https://web.id/v1/api/torrents/genDlToken"]


def test_site_matched_by_compact_name(reseed):
    """站点名写成 M-Team 时，与 IYUU 站点标识去分隔符后比对命中。"""
    site = {"id": 6, "name": "M-Team", "domain": "m-team.io", "url": "https://kp.m-team.io/",
            "cookie": "test-cookie", "ua": "test-ua"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "mteam.example", "download.php?id={id}",
                     nickname="馒头", site="m-team") is True

    reseed.sites.check.assert_called_once_with("m-team.io")
    reseed.torrent.download_torrent.assert_called_once_with(
        url="https://kp.m-team.io/download.php?id=42",
        cookie="test-cookie", ua="test-ua", proxy=None
    )


def test_template_with_torrent_key_placeholder(reseed):
    """带 {torrent_key} 的模板只保留 id，保持旧版整段丢弃的行为。"""
    site = {"id": 6, "name": "朱雀", "domain": "zhuque.in", "url": "https://zhuque.in/",
            "cookie": "test-cookie", "ua": "test-ua"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "zhuque.in", "api/torrent/download/{}/{torrent_key}",
                     nickname="朱雀", site="zhuque") is True

    reseed.torrent.download_torrent.assert_called_once_with(
        url="https://zhuque.in/api/torrent/download/42",
        cookie="test-cookie", ua="test-ua", proxy=None
    )


def test_hash_template_without_id_stays_on_detail_page(reseed):
    """没有 id 的 hash 模板，hash 只能来自详情页，不能拿 API 凭证顶替。"""
    site = {"id": 6, "name": "瓷器", "domain": "hdwing.org", "url": "https://hdwing.org/",
            "cookie": "test-cookie", "ua": "test-ua", "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]

    assert _download(reseed, "hdwing.org", "download.php?hash={hash}",
                     nickname="瓷器", site="hdchina") is False
    reseed.request.return_value.post_res.assert_not_called()


def test_api_base_follows_iyuu_http_declaration(reseed):
    """IYUU 声明 is_https=0 的站点，退回其主机时要用 http，不能写死 https。"""
    site = {"id": 6, "name": "路", "domain": "hdroute.org", "url": "https://hdroute.org/",
            "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": "https://download.example/torrent"}
    attempts = []

    def fake_post(url, **kwargs):
        attempts.append(url)
        return None if url.startswith("https://hdroute.org") else response

    reseed.request.return_value.post_res.side_effect = fake_post
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "www.hdroute.org", "v1/api/torrents/genDlToken",
                     nickname="路", site="hdroute", is_https=0) is True
    assert attempts == ["https://hdroute.org/v1/api/torrents/genDlToken",
                        "http://www.hdroute.org/v1/api/torrents/genDlToken"]

def test_api_base_probed_once_per_site(reseed):
    """同一站点命中端点后记下，后续种子不再逐个候选重试。"""
    site = {"id": 6, "name": "馒头", "domain": "m-team.io", "url": "https://kp.m-team.io/",
            "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": "https://download.example/torrent"}
    attempts = []

    def fake_post(url, **kwargs):
        attempts.append(url)
        return None if ("invalid" in url or url.startswith("https://kp.")) else response

    reseed.request.return_value.post_res.side_effect = fake_post
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    for _ in range(2):
        assert _download(reseed, "api.m-team.invalid", nickname="馒头", site="m-team") is True

    assert attempts == ["https://kp.m-team.io/api/torrent/genDlToken",
                        "https://api.m-team.invalid/api/torrent/genDlToken",
                        "https://m-team.io/api/torrent/genDlToken",
                        "https://m-team.io/api/torrent/genDlToken"]


def test_api_endpoint_skipped_after_all_bases_failed(reseed):
    """端点全部不可用的站点，同一次任务内不再为后续种子重试。"""
    site = {"id": 6, "name": "馒头", "domain": "m-team.io", "url": "https://kp.m-team.io/",
            "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    attempts = []

    def fake_post(url, **kwargs):
        attempts.append(url)
        return None

    reseed.request.return_value.post_res.side_effect = fake_post

    _download(reseed, "api.m-team.invalid", nickname="馒头", site="m-team")
    # 候选已包含注册域名与 api 子域，共四次：站点地址、IYUU 主机、注册域名、api 子域
    assert len(attempts) == 4
    assert attempts[-1] == "https://api.m-team.io/api/torrent/genDlToken"
    _download(reseed, "api.m-team.invalid", nickname="馒头", site="m-team")
    assert len(attempts) == 4


def test_stale_cached_api_base_falls_through(reseed):
    """缓存的端点失效时仍会继续试其它候选，不会把站点钉死。"""
    site = {"id": 6, "name": "馒头", "domain": "m-team.io", "url": "https://kp.m-team.io/",
            "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": "https://download.example/torrent"}
    attempts = []
    dead = {"https://kp.m-team.io"}

    def fake_post(url, **kwargs):
        attempts.append(url)
        return None if any(url.startswith(item) for item in dead) else response

    reseed.request.return_value.post_res.side_effect = fake_post
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is True
    dead.add("https://api.m-team.cc")
    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is True

    assert attempts == ["https://kp.m-team.io/api/torrent/genDlToken",
                        "https://api.m-team.cc/api/torrent/genDlToken",
                        "https://api.m-team.cc/api/torrent/genDlToken",
                        "https://kp.m-team.io/api/torrent/genDlToken",
                        "https://m-team.io/api/torrent/genDlToken"]


def test_api_endpoint_follows_iyuu_subdomain_after_migration(reseed):
    """站点换域名而 IYUU 清单滞后时，跟随清单主机的子域前缀在新域名上换取下载链接。"""
    site = {"id": 6, "name": "馒头", "domain": "m-team.test", "url": "https://m-team.test/",
             "apikey": "test-key"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": "https://download.example/torrent"}
    attempts = []

    def fake_post(url, **kwargs):
        attempts.append(url)
        return response if url == "https://api.m-team.test/api/torrent/genDlToken" else None

    reseed.request.return_value.post_res.side_effect = fake_post
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is True

    assert attempts == ["https://m-team.test/api/torrent/genDlToken",
                        "https://api.m-team.cc/api/torrent/genDlToken",
                        "https://api.m-team.test/api/torrent/genDlToken"]


def test_token_endpoint_tries_site_url_then_follows_prefix(reseed):
    """带 download-link 的模板同样走候选遍历：站点地址 → IYUU 主机 → 跟随前缀的新域名。"""
    site = {"id": 6, "name": "猪猪", "domain": "pig.test", "url": "https://pig.test/",
            "token": "test-token"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": {"url": "https://download.example/torrent"}}
    attempts = []

    def fake_post(url, **kwargs):
        attempts.append(url)
        return response if url == "https://api.pig.test/v1/api/torrents/42/download-link" else None

    reseed.request.return_value.post_res.side_effect = fake_post
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.piggo.me", "/v1/api/torrents/{}/download-link",
                     nickname="猪猪", site="piggo") is True

    assert attempts == ["https://pig.test/v1/api/torrents/42/download-link",
                        "https://api.piggo.me/v1/api/torrents/42/download-link",
                        "https://api.pig.test/v1/api/torrents/42/download-link"]
    assert reseed.request.call_args.kwargs["headers"]["Authorization"] == "Bearer test-token"


def test_token_endpoint_keeps_mirror_subdomain(reseed):
    """站点地址填的是镜像子域时以用户配置为准，不再拼 api 前缀主机。"""
    site = {"id": 6, "name": "猪猪", "domain": "mirror.pig.test", "url": "https://mirror.pig.test/",
            "token": "test-token"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": {"url": "https://download.example/torrent"}}
    attempts = []

    def fake_post(url, **kwargs):
        attempts.append(url)
        return response if url == "https://api.piggo.me/v1/api/torrents/42/download-link" else None

    reseed.request.return_value.post_res.side_effect = fake_post
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.piggo.me", "/v1/api/torrents/{}/download-link",
                     nickname="猪猪", site="piggo") is True

    assert attempts == ["https://mirror.pig.test/v1/api/torrents/42/download-link",
                        "https://api.piggo.me/v1/api/torrents/42/download-link"]
    assert not any(url.startswith("https://api.pig.test") for url in attempts)


def test_token_endpoint_probed_once_per_site(reseed):
    """download-link 模板命中端点后记下，同站后续种子不再逐个候选重试。"""
    site = {"id": 6, "name": "猪猪", "domain": "pig.test", "url": "https://pig.test/",
            "token": "test-token"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    response = Mock()
    response.json.return_value = {"data": {"url": "https://download.example/torrent"}}
    attempts = []

    def fake_post(url, **kwargs):
        attempts.append(url)
        return response if url == "https://api.pig.test/v1/api/torrents/42/download-link" else None

    reseed.request.return_value.post_res.side_effect = fake_post
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "api.piggo.me", "/v1/api/torrents/{}/download-link",
                     nickname="猪猪", site="piggo") is True
    first = len(attempts)
    assert _download(reseed, "api.piggo.me", "/v1/api/torrents/{}/download-link",
                     nickname="猪猪", site="piggo") is True

    assert len(attempts) == first + 1
    assert attempts[first] == "https://api.pig.test/v1/api/torrents/42/download-link"

@pytest.mark.parametrize("host, expected", [
    ("www.m-team-test.test", "m-team-test.test"),
    ("api.m-team-test.test", "m-team-test.test"),
    ("www.api.m-team-test.test", "m-team-test.test"),
    ("test.m-team-test.test", "m-team-test.test"),
    ("www.m-team.cc", "m-team.cc"),
    ("a.b.m-team.cc", "m-team.cc"),
    ("www.x.com.cn", "x.com.cn"),
    ("hudbt.hust.edu.cn", "hust.edu.cn"),
    ("x.edu.cn", "x.edu.cn"),
    ("test.m-team.com.au", "m-team.com.au"),
    ("site.co.nz", "site.co.nz"),
    ("pt.www.abc.com", "abc.com"),
])
def test_registered_domain_strips_entry_prefixes(host, expected):
    """注册域名忽略入口前缀与普通子域，多级公共后缀保留两段。"""
    assert IYUUAutoSeed._IYUUAutoSeed__registered_domain(host) == expected


def test_ambiguous_domain_body_is_skipped(reseed):
    """多个站点域名主体相同时不猜，直接跳过。"""
    reseed.plugin._sites = [6, 7]
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [
        {"id": 6, "name": "A", "domain": "m-team.io", "url": "https://kp.m-team.io/"},
        {"id": 7, "name": "B", "domain": "m-team.net", "url": "https://zp.m-team.net/"},
    ]

    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is False

    reseed.sites.check.assert_not_called()
    reseed.request.assert_not_called()


def test_unrelated_site_is_not_matched(reseed):
    """域名与站点名都对不上时不下载。"""
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [
        {"id": 6, "name": "家园", "domain": "hdhome.org", "url": "https://hdhome.org/"},
    ]

    assert _download(reseed, "hdsky.me", "download.php?id={id}", nickname="天空", site="hdsky") is False

    reseed.sites.check.assert_not_called()
    reseed.request.assert_not_called()


def test_candidate_hash_mismatch_falls_back_to_site_seed(reseed):
    """目标 hash 对不上但种子内容可用时按站点种子兜底添加，交给下载器去重。"""
    other_info = b"d" + _bstr(b"name") + _bstr(b"other.iso") + b"e"
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [
        {"id": 6, "name": "M-Team", "domain": "m-team.io", "url": "https://kp.m-team.io/",
         "apikey": "test-key"},
    ]
    reseed.request.return_value.post_res.return_value.json.return_value = {
        "data": "https://download.example/torrent"
    }
    reseed.torrent.download_torrent.return_value = (
        None, b"d" + _bstr(b"info") + other_info + b"e", None, None, None)

    assert _download(reseed, "api.m-team.cc", nickname="馒头", site="m-team") is True

    reseed.service.instance.add_torrent.assert_called_once()
    assert reseed.plugin._permanent_error_caches == {}


def test_fallback_site_key_uses_registered_domain(reseed):
    """兜底匹配时 domain 键为站点地址，流控只认注册域。"""
    site = {"id": 48, "name": "示例站", "domain": "https://pt.example.cn/",
            "url": "https://pt.example.cn/", "apikey": "test-key"}
    reseed.plugin._sites = [48]
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    reseed.request.return_value.post_res.return_value.json.return_value = {
        "data": "https://download.example/torrent"
    }
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "https://pt.example.net/", nickname="示例站", site="example") is True
    reseed.sites.check.assert_called_once_with("example.cn")


def test_site_failure_holds_site_after_three_rounds(reseed):
    """站点连续三轮整站失败后进入熔断：熔断区间内不再请求，同一段失败只提醒一次。"""
    plugin = reseed.plugin
    plugin._round_seq = 3

    for _ in range(2):
        plugin._site_down = {"pt.example.cn"}
        plugin._site_down_reason = {"pt.example.cn": "credential"}
        plugin._IYUUAutoSeed__escalate_site_failures()

    assert plugin._site_hold_until == {}

    plugin._site_down = {"pt.example.cn"}
    plugin._site_down_reason = {"pt.example.cn": "credential"}
    plugin._hold_notices = []
    plugin._IYUUAutoSeed__escalate_site_failures()

    # 第三轮失败后跳过后续 1 轮：本轮序号 3，第 4 轮跳过、第 5 轮放行
    assert plugin._site_hold_until["pt.example.cn"] == 5
    assert plugin._hold_notices and "连续 3 轮" in plugin._hold_notices[0]

    # 第四轮不再重复提醒，跳过轮数翻倍
    plugin._round_seq = 4
    plugin._site_down = {"pt.example.cn"}
    plugin._site_down_reason = {"pt.example.cn": "credential"}
    plugin._hold_notices = []
    plugin._IYUUAutoSeed__escalate_site_failures()
    assert plugin._hold_notices == []
    assert plugin._site_fail_rounds["pt.example.cn"] == 4
    assert plugin._site_hold_until["pt.example.cn"] == 7


def test_site_hold_skips_requests_and_success_clears(reseed):
    """熔断区间内不请求站点；取种成功后区间与计数一起清零。"""
    site = {"id": 6, "name": "示例站", "domain": "pt.example.cn", "url": "https://pt.example.cn/",
            "cookie": "uid=1"}
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [site]
    plugin = reseed.plugin
    plugin._round_seq = 1
    plugin._site_hold_until = {"example.cn": 99}

    assert _download(reseed, "https://pt.example.cn/", "download.php?id={}",
                     nickname="示例站", site="example") is False
    reseed.torrent.download_torrent.assert_not_called()

    plugin._site_fail_rounds = {"example.cn": 4}
    plugin._site_alerted = {"example.cn"}
    plugin._IYUUAutoSeed__clear_site_failure("example.cn")

    assert "example.cn" not in plugin._site_hold_until
    assert "example.cn" not in plugin._site_fail_rounds
    assert plugin._site_alerted == set()


def test_rate_limit_category_does_not_hold_site(reseed):
    """流控与配额自带窗口，不参与跨轮熔断，避免一次短限流变成整轮停站。"""
    plugin = reseed.plugin
    plugin._site_down = {"m-team.io"}
    plugin._site_down_reason = {"m-team.io": "rate"}

    plugin._IYUUAutoSeed__escalate_site_failures()

    assert plugin._site_fail_rounds == {}
    assert plugin._site_hold_until == {}


def test_expired_hold_allows_probe_next_round(reseed):
    """熔断区间结束的当轮放行，失败再按更长区间重新熔断。"""
    plugin = reseed.plugin
    plugin._round_seq = 6
    plugin._site_hold_until = {"pt.example.cn": 5}

    assert plugin._IYUUAutoSeed__site_held("pt.example.cn") is False
    assert plugin._site_hold_until == {}


def test_hold_skips_rounds_regardless_of_schedule_gap(reseed):
    """任务间隔再长熔断也按轮生效：第 4 轮跳过、第 5 轮放行、第 6/7 轮再跳过。"""
    plugin = reseed.plugin
    domain = "pt.example.cn"

    def fail_round(seq):
        plugin._round_seq = seq
        plugin._site_down = {domain}
        plugin._site_down_reason = {domain: "credential"}
        plugin._IYUUAutoSeed__escalate_site_failures()

    for seq in (1, 2, 3):
        fail_round(seq)

    plugin._round_seq = 4
    assert plugin._IYUUAutoSeed__site_held(domain) is True

    plugin._round_seq = 5
    assert plugin._IYUUAutoSeed__site_held(domain) is False
    fail_round(5)

    plugin._round_seq = 6
    assert plugin._IYUUAutoSeed__site_held(domain) is True

    plugin._round_seq = 7
    assert plugin._IYUUAutoSeed__site_held(domain) is True

    plugin._round_seq = 8
    assert plugin._IYUUAutoSeed__site_held(domain) is False


def test_dead_samples_keep_first_three(reseed):
    """通知里的判定失效示例最多三条，避免消息被刷屏。"""
    plugin = reseed.plugin
    plugin._dead_samples = []

    for index in range(5):
        plugin._IYUUAutoSeed__mark_seed_dead(f"hash-{index}", f"示例站 取种失败：原因 {index}")

    assert len(plugin._dead_samples) == 3
    assert plugin._dead_samples[0].endswith("原因 0")


def test_compact_keeps_chinese_characters():
    """压缩分隔符时保留中文：「PT时间」不能变成 "pt" 去和 IYUU 的 pt 站点撞车。"""
    compact = IYUUAutoSeed._IYUUAutoSeed__compact

    assert compact("PT时间") == "pt时间"
    assert compact("M-Team") == "mteam"
    assert compact("  HDSky ") == "hdsky"
    assert compact("pt") == "pt"


def test_chinese_site_name_does_not_match_short_slug(reseed):
    """IYUU 站点标识是 pt 时，中文站名去掉中文后的字母不能当成命中依据。"""
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [
        {"id": 6, "name": "PT时间", "domain": "pttime.org", "url": "https://www.pttime.org/"},
        {"id": 7, "name": "躺平PT", "domain": "tangpt.top", "url": "https://www.tangpt.top/"},
    ]

    assert _download(reseed, "pt.sjtu.edu.cn", "download.php?id={id}",
                     nickname="葡萄", site="pt") is False

    reseed.sites.check.assert_not_called()
    reseed.torrent.download_torrent.assert_not_called()


def test_name_match_across_domains_logs_debug(reseed, monkeypatch):
    """按名称命中的站点域名与 IYUU 记录不同（换域名/备用域名）时留一条 debug。"""

    class _Recorder:
        def __init__(self):
            self.debugs = []

        def debug(self, message, *args, **kwargs):
            self.debugs.append(str(message))

        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

        def error(self, *args, **kwargs):
            pass

    recorder = _Recorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    reseed.sites.get_indexer.side_effect = {}.get
    reseed.sites.get_indexers.return_value = [
        {"id": 6, "name": "蝴蝶", "domain": "hamsters.space", "url": "https://hamsters.space/",
         "cookie": "test-cookie", "ua": "test-ua"},
    ]
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "hudbt.hust.edu.cn", "download.php?id={id}",
                     nickname="蝴蝶", site="hudbt") is True

    matched_logs = [message for message in recorder.debugs if "辅种站点匹配" in message]
    assert len(matched_logs) == 1
    assert "按名称匹配到不同域名" in matched_logs[0]


@pytest.fixture
def outgoing(reseed, monkeypatch, tmp_path):
    """
    保留宿主取种的重试、跳转与解析逻辑，只替换网络、时钟和外部配置。
    """
    from app.application.torrent import download
    from app.plugins.iyuuautoseed import site_limit

    site = {"id": 6, "name": "A", "domain": "a.example", "url": "https://a.example/",
            "cookie": "test-cookie"}
    reseed.sites.get_indexer.return_value = site
    reseed.plugin._site_healthy["a.example"] = True
    monkeypatch.setattr(reseed.plugin, "get_data_path", lambda: tmp_path)
    monkeypatch.setattr(iyuuautoseed, "TorrentHelper", download.TorrentHelper)
    monkeypatch.setattr(download, "site_request_config", lambda url, site_id: {"id": site_id})
    monkeypatch.setattr(download, "get_chain_runtime_config_snapshot", Mock())
    monkeypatch.setattr(download, "FileCache", Mock(return_value=Mock(get=Mock(return_value=None))))
    monkeypatch.setattr(download.TorrentHelper, "add_invalid", Mock())
    monkeypatch.setattr(download, "is_expiring_download_url", lambda url: "ticket" in url)
    protocol = Mock()
    protocol.is_torrent_download_confirmation.return_value = False
    monkeypatch.setattr(download, "get_site_protocol_port", lambda: protocol)
    clock = SimpleNamespace(now=0)
    clock.time = lambda: clock.now
    clock.sleep = lambda delay: setattr(clock, "now", clock.now + delay)
    monkeypatch.setattr(download, "time", clock)
    monkeypatch.setattr(site_limit, "time", clock)
    monkeypatch.setattr(iyuuautoseed, "time", clock)
    monkeypatch.setattr(download, "wait_for_site_request", Mock())
    monkeypatch.setattr(download, "defer_site_request", Mock())
    calls = []
    responses = []

    def send(**kwargs):
        """
        记录每次真正到达 HTTP 端口的请求，首跳模拟六秒耗时。
        """
        calls.append(clock.now)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if response.status_code == 302:
            clock.sleep(6)
        return response

    monkeypatch.setattr(download, "_torrent_http_port", Mock(request=send))
    reseed.request.return_value.get_res.side_effect = lambda *args, **kw: send()
    reseed.request.return_value.get_stream = None
    return SimpleNamespace(clock=clock, calls=calls, responses=responses, site=site, protocol=protocol)


def _response(status, content=b"<html>error</html>", **headers):
    """
    构造可被宿主解析、关闭的站点响应。
    """
    response = Response()
    response.status_code = status
    response._content = content
    response._content_consumed = True
    response.headers.update(headers)
    return response


def test_unlimited_download_requests(reseed, outgoing):
    """
    未配置时保留旧行为，单个候选经历跳转、短时地址取种、内容复核和错误探测。
    """
    outgoing.responses.extend([_response(302, Location="/ticket"), *[_response(200) for _ in range(3)]])
    assert not _download(reseed, "a.example", "download.php?id={id}")
    assert outgoing.calls == [0, 6, 6, 6]


@pytest.mark.parametrize("limits,expected", [
    ("6 6 3 8", [0, 6]),
    ("6 7 3 8", [0]),
    ("6 0 1 8", [0]),
])
def test_limited_redirect_and_no_direct_probes(reseed, outgoing, limits, expected):
    """
    跨主机跳转仍使用目标站的间隔和轮次，遇到错误页也不绕过预算重取或探测。
    """
    reseed.plugin._request_rules = iyuuautoseed.parse_limits(limits)
    outgoing.responses.extend([_response(302, Location="https://cdn.example/ticket"), _response(200)])
    assert not _download(reseed, "a.example", "download.php?id={id}")
    assert outgoing.calls == expected
    reseed.request.assert_not_called()
    if len(expected) == 1:
        assert not reseed.plugin._permanent_error_caches
        assert not reseed.plugin._error_caches
        assert not reseed.plugin.fail


def test_retry_exception_and_independent_site(reseed, outgoing):
    """
    超时和重试各占一次，耗尽后另一站仍可立即取种。精确规则优先于通配规则。
    """
    from app.application.torrent.download import TorrentRequestError

    reseed.plugin._request_rules = iyuuautoseed.parse_limits("* 0 1 4\n6 0 2 4")
    outgoing.responses.extend([TorrentRequestError("超时"), _response(503), _response(200, TORRENT_CONTENT)])
    assert not _download(reseed, "a.example", "download.php?id={id}")
    assert outgoing.calls == [0, 1]
    assert not _download(reseed, "a.example", "download.php?id={id}")
    assert not reseed.plugin._permanent_error_caches
    assert not reseed.plugin._error_caches
    assert not reseed.plugin._site_down
    assert not reseed.plugin.fail
    reseed.plugin._sites.append(7)
    outgoing.site.update(id=7, name="B", domain="b.example", url="https://b.example/")
    assert _download(reseed, "b.example", "download.php?id={id}")
    assert outgoing.calls == [0, 1, 3]


def test_candidate_fallback_and_confirmation_share_budget(reseed, outgoing, monkeypatch):
    """
    详情页候选回退及首次确认 POST 也须得到许可，不能越过每轮上限。
    """
    reseed.plugin._request_rules = iyuuautoseed.parse_limits("* 0 2 4")
    urls = ["https://a.example/first", "https://a.example/second"]
    monkeypatch.setattr(reseed.plugin, "_IYUUAutoSeed__get_download_url", lambda **kwargs: (urls, True))
    outgoing.protocol.is_torrent_download_confirmation.return_value = True
    outgoing.protocol.parse_torrent_download_confirmation.return_value = (urls[1], {})
    outgoing.responses.extend([_response(404), _response(200)])
    assert not _download(reseed, "a.example")
    assert outgoing.calls == [0, 0]
    outgoing.protocol.parse_torrent_download_confirmation.assert_called_once()
    assert reseed.plugin._skip_reasons == {"单站本轮取种上限": 1}
    assert not reseed.plugin.fail
    assert not reseed.plugin._permanent_error_caches


def test_site_throttle_precedes_budget_and_response_cools_down(reseed, outgoing):
    """
    原站点流控命中不扣额，取种返回 429 遵守 Retry-After，不换下一条链接。
    """
    reseed.plugin._request_rules = iyuuautoseed.parse_limits("* 0 1 4")
    reseed.sites.check.return_value = (True, "等待 8 秒")
    assert not _download(reseed, "a.example", "download.php?id={id}")
    assert outgoing.calls == []
    reseed.sites.check.return_value = (False, "")
    outgoing.clock.now = 8
    outgoing.responses.append(_response(429, **{"Retry-After": "90"}))
    assert not _download(reseed, "a.example", "download.php?id={id}")
    assert reseed.plugin._site_cooldown["a.example"] == 98
    assert outgoing.calls == [8]
    assert not reseed.plugin.fail
    assert not reseed.plugin._permanent_error_caches


def test_host_cache_hit_does_not_consume_budget(reseed, outgoing):
    """
    宿主命中缓存不预扣额度，后续真正出站的请求仍有一次可用。
    """
    from app.application.torrent import download

    reseed.plugin._request_rules = iyuuautoseed.parse_limits("* 0 1 4")
    download.FileCache.return_value.get.side_effect = [TORRENT_CONTENT, None]
    assert _download(reseed, "a.example", "download.php?id={id}")
    assert outgoing.calls == []
    outgoing.responses.append(_response(200, TORRENT_CONTENT))
    assert _download(reseed, "a.example", "download.php?id={id}")
    assert outgoing.calls == [0]


@pytest.mark.parametrize("rule,case", [
    ("* 0 1 8", "round"),
    ("* 5 3 8", "interval"),
    ("* 0 3 1", "daily"),
    ("* 0 1 8", "duplicate"),
    ("* 0 1 8", "mismatch"),
    ("* 0 2 8", "429"),
    ("* 0 3 8", "exact"),
])
def test_limited_next_link_keeps_repacked_candidate(reseed, outgoing, monkeypatch, rule, case):
    """
    下一链接达限时复用已取到的重打包种子，仍须查重并匹配原文件；有额度时优先精确匹配。
    """
    plugin, client = reseed.plugin, reseed.service.instance
    plugin._request_rules = iyuuautoseed.parse_limits(rule)
    plugin.iyuu_helper._sites = {3: {"base_url": "a.example", "download_page": "download.php?id={id}"}}
    urls = ["https://a.example/first", "https://a.example/second", "https://a.example/third"]
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__get_download_url", lambda **kwargs: (urls, True))
    info = _TORRENT_INFO[:-1] + b"7:privatei1ee"
    repacked = b"d4:info" + info + b"e"
    second = _response(429, **{"Retry-After": "90"}) if case == "429" else _response(200, TORRENT_CONTENT)
    outgoing.responses.extend([_response(200, repacked), second])
    if case == "duplicate":
        client.get_torrents.side_effect = [([], False), ([object()], False)]

    added = plugin._IYUUAutoSeed__download_torrent(
        reseed.seed, reseed.service, "/data", "tv", source_files={"test.iso": 2 if case == "mismatch" else 1}
    )

    assert outgoing.calls == ([0, 0] if case in ("exact", "429") else [0])
    if case == "429":
        assert plugin._site_cooldown["a.example"] == 90
    assert not plugin.fail and not plugin._error_caches and not plugin._permanent_error_caches
    if case != "exact":
        client.get_torrents.assert_called_with(ids=[hashlib.sha1(info).hexdigest()])
        with pytest.raises(iyuuautoseed.SiteLimitReached):
            plugin._site_budget.check("6", plugin._request_rules["*"])
    if case in ("duplicate", "mismatch"):
        assert not added
        client.add_torrent.assert_not_called()
        if case == "duplicate":
            assert plugin.exist == 1 and SEED_HASH in plugin._success_caches
        else:
            assert plugin._skip_reasons == {"辅种文件清单不匹配": 1}
    else:
        assert added and not plugin.skipped
        client.add_torrent.assert_called_once()
        assert client.add_torrent.call_args.kwargs["content"] == (TORRENT_CONTENT if case == "exact" else repacked)


@pytest.mark.parametrize("rule", ["* 0 1 8", "* 0 3 1", "* 6 3 8"])
def test_direct_template_uses_file_cache_after_limit(reseed, outgoing, tmp_path, rule):
    """
    首次出站用掉额度后，另一个直连候选仍可从宿主文件缓存取种，不再次申请站点流控。
    """
    from app.adapters.cache.backends import FileBackend
    from app.application.torrent import download

    plugin = reseed.plugin
    plugin._request_rules = iyuuautoseed.parse_limits(rule)
    cache = FileBackend(tmp_path / "cache")
    download.FileCache.return_value = cache
    url = "https://a.example/download.php?id=43"
    cache.set(download.HashUtils.md5(url) + ".torrent", TORRENT_CONTENT, region="torrents")
    first_info = _TORRENT_INFO.replace(b"test.iso", b"demo.iso")
    reseed.seed["info_hash"] = hashlib.sha1(first_info).hexdigest()
    outgoing.responses.append(_response(200, b"d4:info" + first_info + b"e"))
    assert _download(reseed, "a.example", "download.php?id={id}")
    reseed.seed.update(torrent_id=43, info_hash=SEED_HASH)
    assert _download(reseed, "a.example", "download.php?id={id}")
    assert reseed.service.instance.add_torrent.call_args.kwargs["content"] == TORRENT_CONTENT
    assert outgoing.calls == [0]
    assert plugin._site_budget._counts == {"6": 1}
    download.wait_for_site_request.assert_called_once()
    reseed.request.assert_not_called()


@pytest.mark.parametrize("cached", [None, b"broken", OSError("cache unavailable"), "no-directory"])
def test_cache_only_miss_skips_without_network(reseed, outgoing, monkeypatch, cached):
    """
    已达限的站点不做连通性探测，直连缓存缺失、损坏或读取异常均只记跳过。
    """
    from app.application.torrent import download

    plugin = reseed.plugin
    plugin._request_rules = iyuuautoseed.parse_limits("* 0 1 8")
    outgoing.responses.append(_response(200, TORRENT_CONTENT))
    assert _download(reseed, "a.example", "download.php?id={id}")
    reseed.seed["torrent_id"] = 43
    plugin._site_healthy.clear()
    probe = Mock(return_value=True)
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__site_healthy", probe)
    plugin._IYUUAutoSeed__precheck_sites({"source": {"torrent": [reseed.seed]}})
    if cached == "no-directory":
        download.FileCache.side_effect = PermissionError()
    else:
        download.FileCache.return_value.get.side_effect = [cached]
    assert not _download(reseed, "a.example", "download.php?id={id}")
    probe.assert_not_called()
    assert download.FileCache.call_count == 2
    assert outgoing.calls == [0]
    assert not plugin.fail and not plugin._error_caches and not plugin._permanent_error_caches
    assert plugin._skip_reasons == {"单站本轮取种上限": 1}
    reseed.request.assert_not_called()


def test_limit_allows_later_cached_exact_match(reseed, outgoing, monkeypatch):
    """
    首条重打包种子耗尽额度，中间链接未命中，仍优先使用最后一条已缓存的精确匹配。
    """
    from app.application.torrent import download

    plugin = reseed.plugin
    plugin._request_rules = iyuuautoseed.parse_limits("* 0 1 8")
    urls = [f"https://a.example/{n}" for n in range(3)]
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__get_download_url", lambda **kwargs: (urls, True))
    download.FileCache.return_value.get.side_effect = [None, None, TORRENT_CONTENT]
    outgoing.responses.append(_response(200, TORRENT_CONTENT.replace(b"test.iso", b"demo.iso")))
    assert _download(reseed, "a.example")
    assert reseed.service.instance.add_torrent.call_args.kwargs["content"] == TORRENT_CONTENT
    assert outgoing.calls == [0]
    assert not plugin.skipped and not plugin.fail


@pytest.mark.parametrize("template", [
    "api/torrent/token", "api/download-link/{}", "download/{id}/{rsskey}",
    "download.php?id={id}&hash={hash}", "download.php?id={id}&sign={sign}",
    "download.php?id={unknown}", "https://[bad/download/{id}",
])
def test_cache_only_never_resolves_remote_templates(reseed, outgoing, template):
    """
    查缓存不能发起换票、首页、搜索或详情页请求，模板解析异常也不得回退到网络。
    """
    plugin = reseed.plugin
    plugin._request_rules = iyuuautoseed.parse_limits("* 0 1 8")
    outgoing.site["apikey"] = "dummy"
    reseed.seed["name"] = "sample"
    outgoing.responses.append(_response(200, TORRENT_CONTENT))
    assert _download(reseed, "a.example", "download.php?id={id}")
    assert not _download(reseed, "a.example", template)
    reseed.request.assert_not_called()
    assert outgoing.calls == [0]
    assert not plugin.fail and not plugin._site_down and not plugin._permanent_error_caches


def test_cache_only_reuses_local_rss_key(reseed, outgoing):
    """
    本地已有 RSS 凭据时可直接拼出地址，无需访问首页。
    """
    from app.application.torrent import download

    reseed.plugin._request_rules = iyuuautoseed.parse_limits("* 0 1 8")
    outgoing.site["rss"] = "https://a.example/rss/1.examplekey"
    outgoing.responses.append(_response(200, TORRENT_CONTENT))
    assert _download(reseed, "a.example", "download.php?id={id}")
    download.FileCache.return_value.get.return_value = TORRENT_CONTENT
    assert _download(reseed, "a.example", "download/{id}/{rsskey}")
    assert outgoing.calls == [0]
    reseed.request.assert_not_called()


def _search_response(*items):
    """构造站点 API 的下载凭证兑换响应。"""
    response = Mock(status_code=200)
    response.json.return_value = {"data": list(items)}
    return response


class _LogRecorder:
    """收集插件日志，用于断言回退原因有没有写给用户。"""

    def __init__(self):
        self.infos = []
        self.errors = []

    def info(self, message, *args, **kwargs):
        self.infos.append(str(message))

    def error(self, message, *args, **kwargs):
        self.errors.append(str(message))

    def warning(self, message, *args, **kwargs):
        pass

    def warn(self, message, *args, **kwargs):
        pass

    def debug(self, message, *args, **kwargs):
        pass


def test_downhash_falls_back_to_site_torrent_id(reseed):
    """站点重封装后 info_hash 与 IYUU 记录不一致，按 IYUU 给的站点种子ID仍能换到下载凭证。"""
    plugin = reseed.plugin
    plugin._hash_names = {SEED_HASH: "Example title"}
    site = {"id": 6, "name": "示例站", "domain": "example.org",
            "url": "https://www.example.org/", "apikey": "test-key"}
    reseed.request.return_value.post_res.return_value = _search_response(
        {"id": 77, "info_hash": "a" * 40, "downhash": "OTHERHASH"},
        {"id": 42, "info_hash": "b" * 40, "downhash": "SITEHASH"},
    )

    url = plugin._IYUUAutoSeed__get_downhash_torrent_url(
        seed={"torrent_id": 42, "info_hash": SEED_HASH},
        site=site, base_url="download.php?id={}&uid={uid}&hash={hash}")

    assert url == "https://www.example.org/download.php?id=42&downhash=SITEHASH"
    assert plugin._downhash_note == ""


def test_downhash_still_prefers_info_hash_match(reseed):
    """同一页里 info_hash 一致的候选优先，站点种子ID命中的只作兜底。"""
    plugin = reseed.plugin
    plugin._hash_names = {SEED_HASH: "Example title"}
    site = {"id": 6, "name": "示例站", "domain": "example.org",
            "url": "https://www.example.org/", "apikey": "test-key"}
    reseed.request.return_value.post_res.return_value = _search_response(
        {"id": 42, "info_hash": "b" * 40, "downhash": "BYID"},
        {"id": 99, "info_hash": SEED_HASH, "downhash": "BYHASH"},
    )

    url = plugin._IYUUAutoSeed__get_downhash_torrent_url(
        seed={"torrent_id": 42, "info_hash": SEED_HASH},
        site=site, base_url="download.php?id={}&hash={hash}")

    assert url.endswith("download.php?id=99&downhash=BYHASH")


def test_downhash_miss_reason_is_recorded(reseed):
    """换不到凭证要留下原因，否则回退日志只剩“未取得下载凭证”一句猜不动。"""
    plugin = reseed.plugin
    site = {"id": 6, "name": "示例站", "domain": "example.org",
            "url": "https://www.example.org/", "apikey": "test-key"}
    plugin._hash_names = {}

    assert plugin._IYUUAutoSeed__get_downhash_torrent_url(
        seed={"torrent_id": 42, "info_hash": SEED_HASH}, site=site,
        base_url="download.php?id={}&hash={hash}") is None

    assert plugin._downhash_note == "无可用种子名称"
    reseed.request.return_value.post_res.assert_not_called()

    plugin._hash_names = {SEED_HASH: "Example title"}
    reseed.request.return_value.post_res.return_value = _search_response(
        {"id": 77, "info_hash": "c" * 40, "downhash": "OTHERHASH"})

    assert plugin._IYUUAutoSeed__get_downhash_torrent_url(
        seed={"torrent_id": 42, "info_hash": SEED_HASH}, site=site,
        base_url="download.php?id={}&hash={hash}") is None

    assert plugin._downhash_note == "站点上未搜到该种子"


def test_repacked_seed_resedes_by_site_torrent_id_without_cookie(reseed):
    """站点重封装且用户只配 apikey：按站点种子ID换凭证取种，不再退回登录页判种子失效。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    plugin._hash_names = {SEED_HASH: "Example title"}
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "高清杜比", "domain": "example.org",
        "url": "https://www.example.org/", "apikey": "test-key"}
    reseed.request.return_value.post_res.return_value = _search_response(
        {"id": 42, "info_hash": "f" * 40, "downhash": "SITEHASH"})
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", "download.php?id={}&uid={uid}&hash={hash}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["cookie"] is None
    assert plugin._credential_sites == set()
    assert plugin.success == 1


def test_login_only_template_without_cookie_skips_as_credential(reseed):
    """模板靠登录态取种而站点没配 Cookie：按凭据缺失跳过，不拿登录页凑成种子失效。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org", "url": "https://www.example.org/"}

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is False

    reseed.torrent.download_torrent.assert_not_called()
    assert plugin._enclosure_error == "站点Cookie未配置"
    assert plugin._credential_sites == {"示例站"}
    assert plugin._skip_reasons["凭据或取种链接"] == 1
    assert plugin.fail == 0
    assert not plugin._permanent_error_caches and not plugin._error_caches
    assert not plugin._site_down, "只缺 Cookie 时同站免凭证取种档仍要能试"


def test_login_only_template_with_cookie_still_reseeds(reseed):
    """补上站点 Cookie 后，同一模板照常取种。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/", "cookie": "test-cookie"}
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["cookie"] == "test-cookie"


def test_download_template_fills_passkey_from_rss_url(reseed):
    """站点配置不保存 passkey 时，从 RSS 链接提取 passkey 拼出带凭证的下载链接。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/",
        "rss": "https://www.example.org/torrentrss.php?rows=50&passkey=abc12345def"}
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["url"] == (
        "https://www.example.org/download.php?id=42&passkey=abc12345def")
    assert reseed.torrent.download_torrent.call_args.kwargs["cookie"] is None
    assert plugin._credential_sites == set()
    assert plugin._enclosure_error == ""
    assert plugin.success == 1


def test_download_template_extracts_passkey_from_encoded_rss_target(reseed):
    """RSS 链接的外层 target 参数带编码 passkey 时也能解码后提取。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/",
        "rss": ("https://www.example.org/link.php?sign=deadbeef&target="
                "https%3A%2F%2Fwww.example.org%2Frss%3Fpasskey%3Dencoded999")}
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["url"] == (
        "https://www.example.org/download.php?id=42&passkey=encoded999")


def test_rss_passkey_from_foreign_host_is_ignored(reseed):
    """RSS 链接属于第三方域名时，不把其中的 passkey 当作本站凭证。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/", "cookie": "test-cookie",
        "rss": "https://mirror.other.net/torrentrss.php?passkey=foreign1234"}
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["url"] == (
        "https://www.example.org/download.php?id=42")
    assert reseed.torrent.download_torrent.call_args.kwargs["cookie"] == "test-cookie"


def test_encoded_rss_passkey_from_foreign_target_is_ignored(reseed):
    """target 解码后是第三方域名时，同样不采用其中的 passkey。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/",
        "rss": ("https://www.example.org/link.php?target="
                "https%3A%2F%2Fmirror.other.net%2Frss%3Fpasskey%3Dforeign1234")}

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is False

    reseed.torrent.download_torrent.assert_not_called()
    assert plugin._enclosure_error == "站点Cookie未配置"
    assert plugin._credential_sites == {"示例站"}


def test_encoded_rss_passkey_from_site_subdomain_is_accepted(reseed):
    """编码 target 的域名是站点子域时，按同一站点域名接受 passkey。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/",
        "rss": ("https://www.example.org/link.php?target="
                "https%3A%2F%2Frss.example.org%2Frss%3Fpasskey%3Dsubdomain999")}
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["url"] == (
        "https://www.example.org/download.php?id=42&passkey=subdomain999")


def test_outer_rss_passkey_is_accepted_with_foreign_target(reseed):
    """passkey 是站点链接自身的参数时，即使 target 指向第三方域名也应采用。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/",
        "rss": "https://www.example.org/link.php?target=https://mirror.other.net/rss&passkey=outerkey999"}
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["url"] == (
        "https://www.example.org/download.php?id=42&passkey=outerkey999")


def test_site_config_passkey_takes_priority_over_rss(reseed):
    """站点配置里已有 passkey 时优先使用配置值。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/", "passkey": "configured123",
        "rss": "https://www.example.org/torrentrss.php?passkey=rssvalue999"}
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["url"] == (
        "https://www.example.org/download.php?id=42&passkey=configured123")


def test_filled_passkey_is_kept_when_stripping_empty_params(reseed):
    """清理空 uid 时不能误删后接的 passkey 值。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/",
        "rss": "https://www.example.org/torrentrss.php?passkey=abc12345def"}
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org",
                     "download.php?id={}&passkey={passkey}&uid={uid}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["url"] == (
        "https://www.example.org/download.php?id=42&passkey=abc12345def")


def test_passkey_template_without_download_uses_rss_passkey(reseed):
    """dl/{}/{passkey} 这类非 download 模板提取到 passkey 后直接拼链接，不走详情页。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/",
        "rss": "https://www.example.org/torrentrss.php?passkey=dlpass1234"}
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", "dl/{}/{passkey}") is True

    assert reseed.torrent.download_torrent.call_args.kwargs["url"] == (
        "https://www.example.org/dl/42/dlpass1234")
    reseed.request.return_value.get_res.assert_not_called()


def test_rss_passkey_is_masked_in_failure_log(reseed, monkeypatch):
    """含 passkey 的取种失败日志不能泄露原始 passkey。"""
    plugin = reseed.plugin
    recorder = _LogRecorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/",
        "rss": "https://www.example.org/torrentrss.php?passkey=abc12345def"}
    reseed.torrent.download_torrent.return_value = (
        None, None, None, None, "下载种子出错，状态码：404")

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is False

    logs = "\n".join(recorder.errors + recorder.infos)
    assert "passkey=<masked>" in logs
    assert "abc12345def" not in logs


def test_path_passkey_is_masked_in_failure_log(reseed, monkeypatch):
    """路径段携带的 passkey 在取种失败日志里同样要抹掉。"""
    plugin = reseed.plugin
    recorder = _LogRecorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/",
        "rss": "https://www.example.org/torrentrss.php?passkey=dlpass1234"}
    reseed.torrent.download_torrent.return_value = (
        None, None, None, None, "下载种子出错，状态码：404")

    assert _download(reseed, "example.org", "dl/{}/{passkey}") is False

    logs = "\n".join(recorder.errors + recorder.infos)
    assert "/dl/42/<masked>" in logs
    assert "dlpass1234" not in logs


def test_page_fallback_without_cookie_makes_no_request(reseed):
    """签名模板要详情页兜底，站点没配 Cookie 时连详情页都不必打。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org", "url": "https://www.example.org/"}

    assert _download(reseed, "example.org", "download.php?id={}&sign={sign}") is False

    reseed.request.return_value.get_res.assert_not_called()
    reseed.torrent.download_torrent.assert_not_called()
    assert plugin._enclosure_error == "站点Cookie未配置"
    assert plugin._credential_sites == {"示例站"}


def test_uid_fallback_reports_credential_reason(reseed, monkeypatch):
    """hash 档换不到凭证时回退日志要写清原因；站点没 Cookie 则按凭据缺失跳过。"""
    plugin = reseed.plugin
    recorder = _LogRecorder()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    plugin._site_healthy["example.org"] = True
    plugin._hash_names = {}
    site = {"id": 6, "name": "示例站", "domain": "example.org",
            "url": "https://www.example.org/", "apikey": "test-key", "uid": "12345"}
    reseed.sites.get_indexer.return_value = site
    template = "download.php?id={}&uid={uid}&hash={hash}"

    assert _download(reseed, "example.org", template) is False

    assert plugin._enclosure_error == "站点Cookie未配置"
    reseed.torrent.download_torrent.assert_not_called()
    assert not plugin._permanent_error_caches

    site["cookie"] = "test-cookie"
    reseed.torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)

    assert _download(reseed, "example.org", template) is True

    assert any("未取得下载凭证（无可用种子名称）" in line for line in recorder.infos)


_LOGIN_PAGE = (
    b'<html><body><form action="login.php">'
    b'<input type="text" name="username">'
    b'<input type="password" name="password"></form></body></html>'
)


def test_expired_cookie_login_page_stops_site_as_credential(reseed, monkeypatch):
    """Cookie 已配但过期：复核到登录页按整站凭据停手，不把活种判失效。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/", "cookie": "expired-cookie"}
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "种子数据有误，请确认链接是否正确")
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__refetch_torrent",
                        Mock(return_value=_LOGIN_PAGE))

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is False

    assert plugin._site_down_reason["example.org"] == "credential"
    assert plugin._credential_sites == {"示例站"}
    assert plugin.fail == 1
    assert plugin.dead == 0
    assert SEED_HASH not in plugin._permanent_error_caches


def test_content_error_page_without_login_form_still_defers(reseed, monkeypatch):
    """复核到的普通错误页没有登录框，不按凭据处理，仍走按次数复验。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/", "cookie": "test-cookie"}
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "种子数据有误，请确认链接是否正确")
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__refetch_torrent",
                        Mock(return_value=b"<html><body><h1>404 \xe7\xa7\x8d\xe5\xad\x90\xe4\xb8\x8d\xe5\xad\x98\xe5\x9c\xa8</h1></body></html>"))

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is False

    assert plugin._site_down == set()
    assert plugin._credential_sites == set()
    assert plugin._permanent_error_caches[SEED_HASH]["tries"] == 1
    assert plugin.dead == 0


def test_logged_in_error_page_with_password_box_is_not_login_page(reseed, monkeypatch):
    """带已登录标记的页面即使内嵌密码框也不算登录页，不因此停站。"""
    plugin = reseed.plugin
    plugin._site_healthy["example.org"] = True
    reseed.sites.get_indexer.return_value = {
        "id": 6, "name": "示例站", "domain": "example.org",
        "url": "https://www.example.org/", "cookie": "test-cookie"}
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "种子数据有误，请确认链接是否正确")
    page = (b'<html><body><a href="logout.php">\xe9\x80\x80\xe5\x87\xba</a>'
            b'<form><input type="password" name="password"></form>'
            b'<h1>404 \xe7\xa7\x8d\xe5\xad\x90\xe4\xb8\x8d\xe5\xad\x98\xe5\x9c\xa8</h1></body></html>')
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__refetch_torrent", Mock(return_value=page))

    assert _download(reseed, "example.org", "download.php?id={}&passkey={passkey}") is False

    assert plugin._site_down == set()
    assert plugin._credential_sites == set()
    assert plugin._permanent_error_caches[SEED_HASH]["tries"] == 1
    assert plugin.dead == 0
