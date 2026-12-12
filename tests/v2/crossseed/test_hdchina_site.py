"""CrossSeed 插件的 HDChina 站点适配测试。"""

import json

import pytest
import requests

from app.plugins.crossseed import (
    CSSiteConfig,
    CrossSeed,
    CrossSeedHelper,
    HDCHINA_API_URL,
    HDCHINA_MIN_QUERY_GAP,
)

PIECES = "8026fd820f6e0691516ae826c6b8b14a44088788"
DOWNLOAD_URL = "https://hdwing.org/download.php?hash=abc.def&uid=42"


class _Response:
    """requests 响应的最小替身。"""

    def __init__(self, payload=None, status_code=200, headers=None, content=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        if content is None:
            content = json.dumps(payload).encode() if payload is not None else b""
        self.content = content

    def json(self):
        """返回模拟 JSON。"""
        return self._payload

    def raise_for_status(self):
        """非 2xx 时抛出与 requests 一致的异常。"""
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}")


def _site(name="HDChina", url="https://hdwing.org/", query_gap=1):
    """构造 HDChina 站点配置。"""
    return CSSiteConfig(name=name, url=url, passkey="pk_test", query_gap=query_gap)


@pytest.fixture
def sleeps(monkeypatch):
    """记录查询间隔而不真正等待。"""
    recorded = []
    monkeypatch.setattr("app.plugins.crossseed.time.sleep", recorded.append)
    return recorded


def _capture_post(monkeypatch, response):
    """替换 requests.post 并记录请求。"""
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None, proxies=None):
        captured.update(url=url, headers=headers, body=json)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr("app.plugins.crossseed.requests.post", fake_post)
    return captured


@pytest.mark.parametrize("name,url", [
    ("HDChina", "https://example.invalid/"),
    ("瓷器", "https://hdwing.org/"),
    ("瓷器", "https://www.hdwing.org/"),
])
def test_hdchina_detection(name, url):
    """站点名 HDChina 或 hdwing.org 域名均识别为 HDChina。"""
    site = _site(name=name, url=url)
    assert site.is_hdchina
    assert site.get_api_url() == HDCHINA_API_URL


@pytest.mark.parametrize("name,url", [
    ("青蛙", "https://www.qingwapt.com/"),
    ("瓷器", "https://hdchina.org/"),
    ("hdchina", "https://pt.example.org/"),
])
def test_other_sites_not_hdchina(name, url):
    """其它站点保持原有方言。"""
    site = _site(name=name, url=url)
    assert not site.is_hdchina
    assert site.get_api_url() == f"{url}api/pieces-hash"


def test_lookup_uses_bearer_header_and_requests_download_url(monkeypatch, sleeps):
    """passkey 只走 Bearer 头，并请求返回直链。"""
    captured = _capture_post(monkeypatch, _Response({"ret": 0, "msg": "ok", "data": {}}))

    infos, err = CrossSeedHelper.get_target_torrent(_site(), [PIECES])

    assert err is None
    assert infos == []
    assert captured["url"] == HDCHINA_API_URL
    assert captured["headers"]["Authorization"] == "Bearer pk_test"
    assert captured["body"] == {"pieces_hash": [PIECES], "return_download_url": True}
    assert "passkey" not in captured["body"]


def test_lookup_parses_download_url_mapping(monkeypatch, sleeps):
    """命中项带种子 ID 与直链。"""
    payload = {"ret": 0, "data": {PIECES: {"torrent_id": 12345, "download_url": DOWNLOAD_URL}}}
    _capture_post(monkeypatch, _Response(payload))

    infos, err = CrossSeedHelper.get_target_torrent(_site(), [PIECES])

    assert err is None
    assert len(infos) == 1
    assert infos[0].pieces_hash == PIECES
    assert infos[0].torrent_id == "12345"
    assert infos[0].download_url == DOWNLOAD_URL
    assert infos[0].site_name == "HDChina"


def test_lookup_accepts_plain_id_mapping():
    """兼容只返回种子 ID 的响应。"""
    infos, err = CrossSeedHelper._parse_hdchina_results({"ret": 0, "data": {PIECES: 7}}, "HDChina")
    assert err is None
    assert infos[0].torrent_id == "7"
    assert infos[0].download_url is None


def test_lookup_validation_failure_is_error(monkeypatch, sleeps):
    """ret 非 0 视为查询失败。"""
    payload = {"ret": -1, "msg": "The pieces hash field is required.", "data": {}}
    _capture_post(monkeypatch, _Response(payload))

    infos, err = CrossSeedHelper.get_target_torrent(_site(), [PIECES])

    assert infos is None
    assert "The pieces hash field is required." in err


@pytest.mark.parametrize("body", [None, [], {"ret": 0, "data": []}, {"ret": 0, "data": {PIECES: None}}])
def test_parser_tolerates_broken_payload(body):
    """畸形响应不产生假命中。"""
    infos, _ = CrossSeedHelper._parse_hdchina_results(body, "HDChina")
    assert infos == []


def test_lookup_respects_rate_limit_gap(monkeypatch, sleeps):
    """查询间隔不低于站点限流要求，失败时也等待。"""
    _capture_post(monkeypatch, _Response({"ret": 0, "data": {}}))
    CrossSeedHelper.get_target_torrent(_site(query_gap=1), [PIECES])
    _capture_post(monkeypatch, _Response(None, status_code=429))
    infos, err = CrossSeedHelper.get_target_torrent(_site(query_gap=10), [PIECES])

    assert infos is None and err
    assert sleeps == [HDCHINA_MIN_QUERY_GAP, 10]


def test_upstream_site_unchanged(monkeypatch, sleeps):
    """非 HDChina 站点仍把 passkey 放在 body。"""
    captured = _capture_post(monkeypatch, _Response({"data": {PIECES: 1}}))
    site = CSSiteConfig(name="青蛙", url="https://pt.example.org/", passkey="up", query_gap=0)

    infos, err = CrossSeedHelper.get_target_torrent(site, [PIECES])

    assert err is None and infos[0].torrent_id == 1
    assert "Authorization" not in captured["headers"]
    assert captured["body"] == {"passkey": "up", "pieces_hash": [PIECES]}
    assert sleeps == [0]


def _patch_get_res(monkeypatch, response):
    """替换 RequestUtils.get_res 并记录调用。"""
    calls = []

    def fake_get_res(self, url, **kwargs):
        calls.append((url, kwargs))
        return response

    monkeypatch.setattr("app.plugins.crossseed.RequestUtils.get_res", fake_get_res)
    return calls


def test_download_returns_torrent_content(monkeypatch):
    """直链返回种子时成功，不跟随跳转。"""
    body = b"d8:announce20:http://tracker/announcee"
    calls = _patch_get_res(monkeypatch, _Response(
        status_code=200, headers={"Content-Type": "application/x-bittorrent"}, content=body))
    download = getattr(CrossSeed, "_CrossSeed__download_hdchina_torrent")

    content, err = download(DOWNLOAD_URL, _site())

    assert (content, err) == (body, "")
    assert calls[0][0] == DOWNLOAD_URL
    assert calls[0][1].get("allow_redirects") is False


@pytest.mark.parametrize("response", [
    _Response(status_code=302, headers={"Location": "/download_verify.php"}, content=b""),
    _Response(status_code=200, headers={"Content-Type": "text/html"}, content=b"<html></html>"),
])
def test_download_non_torrent_is_transient(monkeypatch, response):
    """非种子响应按站点流控处理，进入可清除的失败缓存。"""
    _patch_get_res(monkeypatch, response)
    download = getattr(CrossSeed, "_CrossSeed__download_hdchina_torrent")

    content, err = download(DOWNLOAD_URL, _site())

    assert content is None
    assert "触发站点流控" in err
