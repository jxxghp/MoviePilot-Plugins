"""NexusPHP 表单式签到（躺平 / PlayLet）的解析、提交与回执回归。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.plugins.autosignin import AutoSignIn
from app.plugins.autosignin.sites.nexusattendance import PlayLet, TangPT
from ruamel.yaml import CommentedMap


_LOGIN = '<a href="logout.php">退出</a>'
_SEARCH_FORM = ('<form action="search.php" method="get">'
                '<input type="text" name="search">'
                '<input type="submit" value="全站搜索"></form>')
_FORM_PLAIN = _SEARCH_FORM + (
    '<h2>签到</h2><form method="post" action="attendance.php">'
    '<table><tr><td class="toolbox">'
    '<input type="submit" value="签到" class="btn" /></td></tr></table></form>')
_FORM_CAPTCHA = _SEARCH_FORM + (
    '<h2>签到</h2><form method="post" action="attendance.php">'
    '<tr><td><img src="image.php?action=regimage&amp;imagehash=H1&amp;secret=" alt="CAPTCHA" /></td></tr>'
    '<tr><td><input type="text" name="imagestring" value="" />'
    '<input type="hidden" name="imagehash" value="H1" /></td></tr>'
    '<tr><td><input type="submit" value="签到" class="btn" /></td></tr></form>')
_SUCCESS_PAGE = _LOGIN + ('<h2 align="left">签到成功</h2>'
                         '<p>这是您的第 264 次签到，已连续签到 264 天，本次签到获得 10000 个魔力值。</p>')
_REPEAT_PAGE = _LOGIN + '<h2>Error</h2><p>抱歉 您今天已经签到过了，请勿重复刷新。</p>'
_CAPTCHA_REJECT_PAGE = _LOGIN + '<h2>Error</h2><p>图片代码无效！</p>'


class _FakeResponse:
    """最小响应对象，只需状态码与正文。"""

    def __init__(self, text: str, status_code: int = 200):
        self.text = text
        self.status_code = status_code
        self.content = text.encode()


@pytest.fixture
def http_client(monkeypatch):
    """隔离真实站点请求，记录提交内容供断言。"""
    client = SimpleNamespace(get_res=Mock(), post_res=Mock())
    factory = Mock(return_value=client)
    monkeypatch.setattr("app.plugins.autosignin.sites.nexusattendance.RequestUtils", factory)
    monkeypatch.setattr("app.plugins.autosignin.sites.nexusattendance.settings",
                        SimpleNamespace(PROXY={"https": "http://proxy.example"}))
    return factory, client


@pytest.fixture
def captcha_ocr(monkeypatch):
    """隔离 OCR 服务，按需返回识别结果。"""
    helper = SimpleNamespace(get_captcha_text=Mock(return_value="HHCFE2"))
    monkeypatch.setattr("app.plugins.autosignin.sites.nexusattendance.OcrHelper",
                        Mock(return_value=helper))
    return helper


def site_info(**kwargs):
    """生成不包含真实凭据的站点配置。"""
    data = dict(name="躺平", url="https://www.tangpt.top/", cookie="c_secure_pass=test",
                ua="MoviePilot-Test", timeout=15)
    data.update(kwargs)
    return CommentedMap(data)


@pytest.mark.parametrize("url", ["https://www.tangpt.top/", "https://tangpt.top/attendance.php",
                                 "https://playlet.cc/", "https://playlet.cc/attendance.php"])
def test_dispatches_form_sites_to_dedicated_handler(url):
    """两个站点无论配置首页还是签到页，都必须命中专用处理器。"""
    plugin = object.__new__(AutoSignIn)
    plugin._site_schema = [TangPT, PlayLet]
    assert plugin._AutoSignIn__build_class(url) in (TangPT, PlayLet)


@pytest.mark.parametrize("site_cls, url", [
    (TangPT, "https://other.example/"),
    (TangPT, "https://tangpt.top.example/"),
    (TangPT, "https://fakeplaylet.cc/"),
    (PlayLet, "https://www.tangpt.top/"),
    (PlayLet, "https://fakeplaylet.cc/"),
])
def test_does_not_match_other_sites(site_cls, url):
    """只处理各自域名，其他站点继续遵循原有签到方式。"""
    assert not site_cls.match(url)


def test_submits_plain_form_and_confirms(http_client):
    """未签到时应提交签到表单（而非页面搜索框），并以成功回执确认。"""
    factory, client = http_client
    client.get_res.return_value = _FakeResponse(_LOGIN + _FORM_PLAIN)
    client.post_res.return_value = _FakeResponse(_SUCCESS_PAGE)
    assert TangPT().signin(site_info()) == (True, "签到成功")
    attendance_url = "https://www.tangpt.top/attendance.php"
    assert factory.call_args.kwargs["cookies"] == "c_secure_pass=test"
    client.get_res.assert_called_once_with(url=attendance_url)
    client.post_res.assert_called_once_with(url=attendance_url, data={})


def test_already_signed_does_not_post(http_client):
    """签到页已展示成功状态时直接返回今日已签到，不重复提交。"""
    _, client = http_client
    client.get_res.return_value = _FakeResponse(_SUCCESS_PAGE)
    assert TangPT().signin(site_info()) == (True, "今日已签到")
    client.post_res.assert_not_called()


def test_playlet_solves_captcha_before_posting(http_client, captcha_ocr):
    """验证码表单需带 imagehash 与识别结果提交。"""
    _, client = http_client
    client.get_res.side_effect = [_FakeResponse(_LOGIN + _FORM_CAPTCHA),
                                  _FakeResponse("image-bytes"),
                                  _FakeResponse(_SUCCESS_PAGE)]
    client.post_res.return_value = _FakeResponse(_SUCCESS_PAGE)
    assert PlayLet().signin(site_info(name="PlayLet", url="https://playlet.cc/")) == (True, "签到成功")
    captcha_ocr.get_captcha_text.assert_called_once()
    assert client.post_res.call_args.kwargs["data"] == {"imagehash": "H1", "imagestring": "HHCFE2"}


def test_captcha_rejected_refreshes_and_retries(http_client, captcha_ocr):
    """验证码被拒后应重新取页换图重试，第二次提交成功。"""
    _, client = http_client
    refreshed = _FORM_CAPTCHA.replace("H1", "H2")
    client.get_res.side_effect = [
        _FakeResponse(_LOGIN + _FORM_CAPTCHA),
        _FakeResponse("image-1"),
        _FakeResponse(_LOGIN + refreshed),
        _FakeResponse("image-2"),
        _FakeResponse(_SUCCESS_PAGE),
        _FakeResponse(_SUCCESS_PAGE),
    ]
    client.post_res.side_effect = [_FakeResponse(_CAPTCHA_REJECT_PAGE), _FakeResponse(_SUCCESS_PAGE)]
    captcha_ocr.get_captcha_text.side_effect = ["FIRST1", "SECOND"]
    assert PlayLet().signin(site_info(name="PlayLet", url="https://playlet.cc/")) == (True, "签到成功")
    assert client.post_res.call_args_list[1].kwargs["data"] == {"imagehash": "H2", "imagestring": "SECOND"}


def test_captcha_ocr_unavailable_reports_failure(http_client, captcha_ocr):
    """OCR 无结果时明确失败，不能伪装成已签到。"""
    _, client = http_client
    client.get_res.side_effect = [_FakeResponse(_LOGIN + _FORM_CAPTCHA), _FakeResponse("image-bytes")]
    captcha_ocr.get_captcha_text.return_value = ""
    assert PlayLet().signin(site_info(name="PlayLet", url="https://playlet.cc/")) == (False, "签到失败，验证码识别失败")
    client.post_res.assert_not_called()


def test_repeat_receipt_counts_as_signed(http_client):
    """提交后站点提示已签到过，视为今天已完成。"""
    _, client = http_client
    client.get_res.return_value = _FakeResponse(_LOGIN + _FORM_PLAIN)
    client.post_res.return_value = _FakeResponse(_REPEAT_PAGE)
    assert TangPT().signin(site_info()) == (True, "今日已签到")


def test_rechecks_page_when_receipt_missing(http_client):
    """提交响应缺少成功文案时，以签到页状态复核兜底。"""
    _, client = http_client
    client.get_res.side_effect = [_FakeResponse(_LOGIN + _FORM_PLAIN), _FakeResponse(_SUCCESS_PAGE)]
    client.post_res.return_value = _FakeResponse(_LOGIN + "<p>处理中</p>")
    assert TangPT().signin(site_info()) == (True, "签到成功")


@pytest.mark.parametrize("page, message", [
    ("", "空页面"),
    ('<html><title>Just a moment...</title><p>Checking your browser</p></html>', "Cloudflare"),
    ('<input type="password" /><p>签到成功</p>', "Cookie已失效"),
    ('<p>签到成功</p>', "未识别到登录状态"),
])
def test_rejects_unusable_pages(http_client, page, message):
    """空页面、挑战页、登录失效和无登录证据时直接失败。"""
    _, client = http_client
    client.get_res.return_value = _FakeResponse(page)
    success, result = TangPT().signin(site_info())
    assert not success and message in result
    client.post_res.assert_not_called()


@pytest.mark.parametrize("status", [302, 403, 404, 500])
def test_rejects_http_errors(http_client, status):
    """非 200 响应不能用于判断签到结果。"""
    _, client = http_client
    client.get_res.return_value = _FakeResponse(_SUCCESS_PAGE, status_code=status)
    assert TangPT().signin(site_info()) == (False, f"签到失败，状态码：{status}！")


def test_missing_config_does_not_send_request(http_client):
    """缺少地址或凭据时不提交匿名签到请求。"""
    factory, _ = http_client
    assert TangPT().signin(site_info(cookie="")) == (False, "签到失败，未配置站点地址或Cookie")
    assert TangPT().signin(site_info(url="")) == (False, "签到失败，未配置站点地址或Cookie")
    factory.assert_not_called()
