"""验证北洋园 v2 API 登录检测与签到：状态读取、出题、海报匹配、承诺与缓存。"""

import base64
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

import pytest
from requests import Response
from ruamel.yaml import CommentedMap

import app.plugins.autosignin.sites.tjupt as tjupt
from app.plugins.autosignin.sites.tjupt import Tjupt

_SUMMARY = "https://www.tjupt.org/api/v2/me/summary"
_ATTENDANCE = "https://www.tjupt.org/api/v2/attendance"
_CHALLENGES = "https://www.tjupt.org/api/v2/attendance/challenges"
_CHALLENGE_IMAGE = "https://www.tjupt.org/api/v2/attendance/challenges/cid/image"
_DOUBAN_IMAGE = "https://img3.doubanio.com/poster.jpg"
_PLEDGE = "不使用任何自动化脚本/程序进行签到"
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_CHOICES = ["星辰变", "尚公主"]
_CHALLENGE_DATA = {"challenge_id": "cid", "image_url": "/api/v2/attendance/challenges/cid/image", "choices": _CHOICES}
_HEADERS = {"Accept": "application/json", "X-TJUPT-Request": "1", "User-Agent": "TJUPT-Test"}


def _site(**changes) -> CommentedMap:
    """提供不对应真实账号的 Cookie 与网络配置。"""
    site = CommentedMap({"name": "北洋园", "url": "https://www.tjupt.org/", "cookie": "c_secure=test",
                         "ua": "TJUPT-Test", "timeout": 30, "proxy": True})
    site.update(changes)
    return site


def _response(payload, status=200) -> Response:
    """构造 JSON 响应。"""
    response = Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    response.encoding = "utf-8"
    return response


def _image_response() -> Response:
    """构造图片响应。"""
    response = Response()
    response.status_code = 200
    response._content = _PNG
    return response


def _suggest(choice: str) -> str:
    """拼接豆瓣搜索地址。"""
    return f"https://movie.douban.com/j/subject_suggest?q={quote(choice)}"


@pytest.fixture
def api(monkeypatch, tmp_path):
    """站点接口与豆瓣查询全部使用替身，不访问真实服务。"""
    monkeypatch.setattr(tjupt, "settings", SimpleNamespace(PROXY={"https": "proxy"}, NORMAL_USER_AGENT="Douban-Test"))
    monkeypatch.setattr(Tjupt, "_answer_file", tmp_path / "tjupt.json")
    sleep = Mock()
    monkeypatch.setattr(tjupt.time, "sleep", sleep)
    responses = {
        ("get", _SUMMARY): _response({"data": {"id": 141318, "username": "test"}}),
        ("get", _ATTENDANCE): _response({"data": {"state": "continue", "rules": {"pledge": _PLEDGE}}}),
        ("post", _CHALLENGES): _response({"data": _CHALLENGE_DATA}, status=201),
        ("get", _CHALLENGE_IMAGE): _image_response(),
        ("post", _ATTENDANCE): _response({"data": {"correct": True, "record": {"continuous_days": 57}}}),
        ("get", _suggest("星辰变")): _response([]),
        ("get", _suggest("尚公主")): _response([{"img": _DOUBAN_IMAGE}]),
        ("get", _DOUBAN_IMAGE): _image_response(),
    }
    client = Mock()
    calls = []

    def dispatch(method, url, **kwargs):
        calls.append((method, url, kwargs))
        value = responses[(method, url)]
        if isinstance(value, list):
            value = value.pop(0)
        return value

    client.get_res.side_effect = lambda url, **kwargs: dispatch("get", url, **kwargs)
    client.post_res.side_effect = lambda url, **kwargs: dispatch("post", url, **kwargs)
    factory = Mock(return_value=client)
    monkeypatch.setattr(tjupt, "RequestUtils", factory)
    return SimpleNamespace(responses=responses, calls=calls, client=client, factory=factory, sleep=sleep)


def test_login_reads_v2_summary(api):
    """登录检测走 /me/summary，携带站点 UA 与接口标记。"""
    assert Tjupt().login(_site()) == (True, "模拟登录成功")
    assert api.factory.call_args.kwargs == {"cookies": "c_secure=test", "headers": _HEADERS,
                                            "timeout": 30, "proxies": {"https": "proxy"}}
    assert api.calls == [("get", _SUMMARY, {})]


def test_login_unauthenticated_marks_cookie_invalid(api):
    """401 unauthenticated 明确报告 Cookie 失效。"""
    api.responses[("get", _SUMMARY)] = _response(
        {"error": {"code": "unauthenticated", "message": "未登录或登录已失效"}}, status=401)
    assert Tjupt().login(_site()) == (False, "模拟登录失败，Cookie已失效")


def test_login_http_error_reports_status(api):
    """意外状态码保留状态码，不伪装成 Cookie 失效。"""
    api.responses[("get", _SUMMARY)] = _response({"error": "boom"}, status=502)
    assert Tjupt().login(_site()) == (False, "模拟登录失败，状态码：502")


def test_signin_already_attended_skips_challenge(api):
    """今日已签到时不再出题或提交。"""
    api.responses[("get", _ATTENDANCE)] = _response({"data": {"state": "attended", "rules": {"pledge": _PLEDGE}}})
    assert Tjupt().signin(_site()) == (True, "今日已签到")
    api.client.post_res.assert_not_called()


def test_signin_unauthenticated(api):
    """状态接口 401 时提示 Cookie 失效。"""
    api.responses[("get", _ATTENDANCE)] = _response({"error": {"code": "unauthenticated", "message": "x"}}, status=401)
    assert Tjupt().signin(_site()) == (False, "签到失败，Cookie已失效")


def test_signin_matches_poster_and_submits(api):
    """按豆瓣海报相似度选出答案，提交对应下标并写入缓存。"""
    assert Tjupt().signin(_site()) == (True, "签到成功，连续签到 57 天")
    submit = next(kwargs["json"] for method, url, kwargs in api.calls
                  if method == "post" and url == _ATTENDANCE)
    assert submit == {"challenge_id": "cid", "choice": 1, "mode": "continue"}
    cache = json.loads(Tjupt._answer_file.read_text(encoding="utf-8"))
    assert "尚公主" in cache.values()
    factory_calls = [item.kwargs for item in api.factory.call_args_list]
    assert sum(1 for item in factory_calls if item.get("ua") == "Douban-Test"
               and "referer" not in item) == 2
    assert {"ua": "Douban-Test", "referer": "https://movie.douban.com", "timeout": 20} in factory_calls
    api.sleep.assert_called_once_with(1)


def test_cached_answer_skips_douban(api):
    """缓存命中时直接使用答案，不再查询豆瓣。"""
    Tjupt._answer_file.write_text(json.dumps({"hash": "尚公主"}), encoding="utf-8")
    assert Tjupt()._known_choice("hash", _CHOICES) == (1, "尚公主")
    api.factory.assert_not_called()


def test_first_signin_sends_pledge(api):
    """首次签到按站点要求提交承诺文本。"""
    api.responses[("get", _ATTENDANCE)] = _response({"data": {"state": "first", "rules": {"pledge": _PLEDGE}}})
    assert Tjupt().signin(_site()) == (True, "签到成功，连续签到 57 天")
    submit = next(kwargs["json"] for method, url, kwargs in api.calls
                  if method == "post" and url == _ATTENDANCE)
    assert submit == {"challenge_id": "cid", "choice": 1, "mode": "continue", "pledge": _PLEDGE}


def test_complement_state_uses_complement_mode(api):
    """断签可补签时按站点主按钮使用补签模式，不附加承诺。"""
    api.responses[("get", _ATTENDANCE)] = _response({"data": {"state": "can_complement", "rules": {"pledge": _PLEDGE}}})
    assert Tjupt().signin(_site()) == (True, "签到成功，连续签到 57 天")
    submit = next(kwargs["json"] for method, url, kwargs in api.calls
                  if method == "post" and url == _ATTENDANCE)
    assert submit == {"challenge_id": "cid", "choice": 1, "mode": "complement"}


def test_no_match_does_not_submit(api):
    """海报匹配不到答案时不得盲选提交。"""
    api.responses[("get", _suggest("尚公主"))] = _response([])
    assert Tjupt().signin(_site()) == (False, "签到失败，未获取到匹配答案")
    api.client.post_res.assert_called_once_with(url=_CHALLENGES, json={})


def test_submit_timeout_rechecks_attendance(api):
    """提交无响应时回查签到状态，已签到则按成功处理。"""
    api.responses[("post", _ATTENDANCE)] = None
    api.responses[("get", _ATTENDANCE)] = [
        _response({"data": {"state": "continue", "rules": {"pledge": _PLEDGE}}}),
        _response({"data": {"state": "attended", "rules": {"pledge": _PLEDGE}}}),
    ]
    assert Tjupt().signin(_site()) == (True, "签到成功")


def test_challenge_already_done_is_success(api):
    """出题接口返回已签到业务码时按今日已签到处理。"""
    api.responses[("post", _CHALLENGES)] = _response(
        {"error": {"code": "attendance_already_done", "message": "今日已签到"}}, status=409)
    assert Tjupt().signin(_site()) == (True, "今日已签到")


def test_incorrect_answer_reports_failure(api):
    """提交后站点判定答案有误时按失败上报。"""
    api.responses[("post", _ATTENDANCE)] = _response({"data": {"correct": False, "record": {}}})
    assert Tjupt().signin(_site()) == (False, "签到失败，答案有误")


@pytest.mark.parametrize("url, matched", [("https://www.tjupt.org/", True), ("https://tjupt.org/", True),
                                          ("https://tjupt.org.example.com/", False)])
def test_match_site_url(url, matched):
    """只匹配北洋园主域。"""
    assert Tjupt.match(url) is matched
