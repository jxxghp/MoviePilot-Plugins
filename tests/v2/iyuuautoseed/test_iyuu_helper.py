"""IYUUAutoSeed V2 的上游响应异常回归测试。"""

import json
from unittest.mock import patch

from app.plugins.iyuuautoseed import IYUUAutoSeed
from app.plugins.iyuuautoseed.iyuu_helper import IyuuHelper

_SITES = {
    1: {"site": "hdchina", "base_url": "hdchina.org"},
    2: {"site": "m-team", "base_url": "kp.m-team.cc"},
    3: {"site": "pter", "base_url": "pterclub.com"},
}


class _Response:
    """构造 IYUU helper 所需的最小 HTTP 响应对象。"""

    def __init__(self, payload=None, text="", status_code=200):
        self.status_code = status_code
        self.text = text
        self._payload = payload

    def json(self):
        """返回模拟 JSON 结果，或抛出指定的 JSON 解析异常。"""
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _NonOkResponse(_Response):
    """模拟 requests.Response 的布尔语义：非 2xx 响应为假值。"""

    reason = "Bad Request"

    def __bool__(self):
        return False


def _helper(**overrides) -> IyuuHelper:
    """构造一个已带站点清单的 helper，避免用例重复铺缓存。"""
    helper = IyuuHelper("test-token")
    helper._sites = dict(_SITES)
    for key, value in overrides.items():
        setattr(helper, key, value)
    return helper


def test_get_seed_info_downgrades_malformed_json_response():
    """IYUU 返回损坏 JSON 时应返回可读错误，而不是向定时任务抛异常。"""
    response_text = "{\"code\":0,\"data\":\"truncated"
    response = _Response(
        json.JSONDecodeError("Unterminated string", response_text, len(response_text)),
        response_text,
    )
    helper = IyuuHelper("test-token")
    helper._sid_sha1 = "sid-sha1"

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = response

        result, message, code = helper.get_seed_info(["hash-b"])

    assert result is None
    assert "响应解析失败：JSONDecodeError" in message
    assert "状态码：200" in message
    assert "响应前缀：{\"code\":0,\"data\":\"truncated" in message
    # HTTP 200 但内容不是 JSON 时按未知错误处理，不能当成“没有可辅种”
    assert code == -1


def test_get_seed_info_preserves_valid_json_response():
    """IYUU 返回合法 JSON 时应继续透传种子数据和空错误信息。"""
    response = _Response({"code": 0, "data": {"hash-b": {"torrent": []}}})
    helper = IyuuHelper("test-token")
    helper._sid_sha1 = "sid-sha1"

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = response

        result, message, code = helper.get_seed_info(["hash-b"])

    assert result == {"hash-b": {"torrent": []}}
    assert message == ""
    assert code == 0


def test_reset_sites_refetches_site_list():
    """重拉站点清单：标记待重拉后再取用会重新请求 IYUU 并覆盖旧清单。"""
    response = _Response({"code": 0, "data": {"sites": [
        {"id": 3, "site": "m-team", "nickname": "馒头", "base_url": "api.m-team.cc",
         "download_page": "api/torrent/genDlToken", "is_https": 2},
    ]}})
    helper = IyuuHelper("test-token")
    helper._sites = {3: {"base_url": "old.example", "download_page": "old"}}
    helper._sid_sha1 = "sid-sha1"

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.get_res.return_value = response

        helper.reset_sites()
        # 清单只标记待重拉，真正取用时才请求，避免本轮开头就打空
        assert helper._sites_stale is True

        base_url, download_page = helper.get_torrent_url(3)

    request_utils.return_value.get_res.assert_called_once()
    assert helper._sites_stale is False
    assert base_url == "api.m-team.cc" and download_page == "api/torrent/genDlToken"


def test_request_uses_explicit_timeout_and_retries_once_when_no_response():
    """整点拥塞时宿主默认 20 秒不够：请求要带显式超时，且完全无响应只补打一次。"""
    response = _Response({"code": 0, "data": {"sites": [{"id": 1, "site": "hdchina"}]}})
    calls = []

    def _get(url, **kwargs):
        calls.append(kwargs)
        return response if len(calls) > 1 else None

    helper = IyuuHelper("test-token")
    helper._sites = {}

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.sleep") as sleep:
        request_utils.return_value.get_res.side_effect = _get

        sites = helper.get_all_sites()

    assert request_utils.call_args.kwargs["timeout"] == helper._iyuu_timeout
    assert len(calls) == 2
    sleep.assert_called_once_with(helper._iyuu_retry_backoff)
    assert 1 in sites


def test_request_does_not_retry_when_response_received():
    """拿到带状态码的响应不能重试，否则鉴权与业务错误会被重复请求放大。"""
    helper = _helper()
    helper._sites = {}

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.get_res.return_value = _Response(
            {"code": 404, "msg": "not found"}, status_code=404)

        helper.get_all_sites()

    assert request_utils.return_value.get_res.call_count == 1


def test_sites_list_failure_reuses_last_good_list():
    """站点清单拉取失败时沿用上一次成功的清单，本轮仍能继续匹配与上报。"""
    helper = _helper()

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.sleep"):
        request_utils.return_value.get_res.return_value = None

        helper.reset_sites()
        sites = helper.get_all_sites()

    assert sites == helper._sites == dict(_SITES)
    assert helper._sites_error == "请求IYUU失败，未获取到返回信息"


def test_empty_subset_reports_full_list():
    """本机站点一个都没映射上时不再发必然 404 的子集，直接按全量清单上报。"""
    helper = _helper(_report_sids=[])
    reported = []

    def _post(url, **kwargs):
        if "reportExisting" in url:
            reported.append(list(kwargs["json"]["sid_list"]))
            return _Response({"code": 0, "data": {"sid_sha1": "sha-full"}})
        return _Response({"code": 0, "data": {"hash-a": {"torrent": []}}})

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.post_res.side_effect = _post

        result, _, _ = helper.get_seed_info(["hash-a"])

    assert result == {"hash-a": {"torrent": []}}
    assert reported == [[1, 2, 3]]
    assert helper._report_sids is None


def test_subset_report_404_falls_back_to_full_list():
    """只上报本机站点导致业务 404 时，回退全量清单重报并查回数据（#1455）。"""
    helper = _helper(_report_sids=[1])
    reported = []
    responses = [
        _Response({"code": 0, "data": {"sid_sha1": "sha-subset"}}),
        _Response({"code": 404, "msg": "未查询到可辅种数据"}),
        _Response({"code": 0, "data": {"sid_sha1": "sha-full"}}),
        _Response({"code": 0, "data": {"hash-a": {"torrent": []}}}),
    ]

    def _post(url, **kwargs):
        if "reportExisting" in url:
            reported.append(list(kwargs["json"]["sid_list"]))
        return responses.pop(0)

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.post_res.side_effect = _post

        result, message, code = helper.get_seed_info(["hash-a"])

    assert result == {"hash-a": {"torrent": []}}
    assert code == 0
    assert reported == [[1], [1, 2, 3]]
    assert helper._report_full_only is True


def test_failed_fallback_keeps_full_session():
    """回退全量仍未命中时同轮保持全量会话，不粘住全量，下一轮由 auto_seed 重设子集。"""
    helper = _helper(_report_sids=[1])
    responses = [
        _Response({"code": 0, "data": {"sid_sha1": "sha-subset"}}),
        _Response({"code": 404, "msg": "未查询到可辅种数据"}),
        _Response({"code": 0, "data": {"sid_sha1": "sha-full"}}),
        _Response({"code": 404, "msg": "未查询到可辅种数据"}),
    ]

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.post_res.side_effect = responses

        result, message, code = helper.get_seed_info(["hash-a"])

    assert result is None
    assert code == 404
    assert helper._report_sids is None
    assert helper._report_full_only is False
    assert helper._fallback_attempted is True


def test_full_only_report_is_sticky():
    """回退全量后应记住结论，后续轮次不再重复撞一次子集 404。"""
    helper = _helper(_report_sids=[1], _report_full_only=True, _sid_sha1=None)
    reported = []

    def _post(url, **kwargs):
        if "reportExisting" in url:
            reported.append(list(kwargs["json"]["sid_list"]))
        return (_Response({"code": 0, "data": {"sid_sha1": "sha-full"}})
                if "reportExisting" in url
                else _Response({"code": 0, "data": {"hash-a": {"torrent": []}}}))

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.post_res.side_effect = _post

        result, _, _ = helper.get_seed_info(["hash-a"])

    assert result == {"hash-a": {"torrent": []}}
    assert reported == [[1, 2, 3]]


def test_failure_text_never_carries_the_seed_url():
    """取种链接带 passkey，失败原因里出现链接时必须先脱敏再进日志。"""
    clean = IYUUAutoSeed._IYUUAutoSeed__clean_reason

    text = clean("下载出错 https://kp.m-team.cc/download.php?id=1&passkey=SECRET-TOKEN")

    assert "SECRET-TOKEN" not in text
    assert "passkey=<redacted>" in text


class _DownloadUrlStub:
    """只提供 __get_download_url 需要的依赖，避免实例化整个插件。"""

    _IYUUAutoSeed__api_base = lambda self, host, sid=None: host
    _IYUUAutoSeed__api_base_candidates = lambda self, site, iyuu_api_base: ["https://kp.m-team.cc"]
    _IYUUAutoSeed__site_ua = staticmethod(lambda site: "UA")
    _credential_status_codes = (401, 403)
    iyuu_helper = type("H", (), {"get_torrent_url": lambda self, sid: ("https://kp.m-team.cc", "x")})()

    def __init__(self):
        # 每个用例独立端点缓存，避免任务内熔断状态在用例间串味
        self._api_bases = {}
        self._enclosure_error = ""
        self._enclosure_credential = None


def _download_url(stub, site=None):
    """按 API 取种模板调用 __get_download_url，返回 (链接, 是否带 Cookie)。"""
    return IYUUAutoSeed._IYUUAutoSeed__get_download_url(
        stub,
        seed={"torrent_id": "123", "sid": 3},
        site=site or {"name": "馒头", "domain": "kp.m-team.cc",
                      "url": "https://kp.m-team.cc", "apikey": "test-key"},
        base_url="https://kp.m-team.cc/api/torrent/genDlToken",
    )


def test_enclosure_reason_when_site_api_key_missing():
    """站点没配 apikey 时要给出明确原因，而不是让上层显示“未返回原因”。"""
    stub = _DownloadUrlStub()

    result = _download_url(stub, site={"name": "馒头", "url": "https://kp.m-team.cc"})

    assert result == (None, True)
    assert stub._enclosure_error == "站点的apikey未配置"
    assert stub._enclosure_credential is True


def test_enclosure_reason_surfaces_api_code():
    """站点 API 返回业务错误体时，要把 code 与 msg 带出来供用户判断 apikey/权限。"""
    stub = _DownloadUrlStub()

    with patch("app.plugins.iyuuautoseed.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = _Response(
            {"code": 403, "msg": "apikey invalid"})

        result = _download_url(stub)

    assert result == (None, True)
    assert "code=403" in stub._enclosure_error
    assert "apikey invalid" in stub._enclosure_error
    assert stub._enclosure_credential is True


def test_enclosure_reason_when_response_is_not_json():
    """返回 HTML 等非 JSON 内容时按响应格式问题记录，区别于“没有可辅种数据”。"""
    stub = _DownloadUrlStub()

    with patch("app.plugins.iyuuautoseed.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = _Response(
            ValueError("Expecting value"), "<html>blocked</html>", status_code=403)

        result = _download_url(stub)

    assert result == (None, True)
    assert "响应非 JSON" in stub._enclosure_error
    assert "403" in stub._enclosure_error
    assert stub._enclosure_credential is True


def test_enclosure_reason_when_endpoint_marked_dead_in_task():
    """任务内已判定端点不可用时也要说明原因，否则该站后续种子全是“未返回原因”。"""
    stub = _DownloadUrlStub()

    with patch("app.plugins.iyuuautoseed.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = _Response({"code": 500, "msg": "boom"})
        _download_url(stub)

        # 第二次进入时 known_base 已记为空，走任务内熔断分支
        result = _download_url(stub)

    assert result == (None, True)
    assert stub._enclosure_error == "本次任务内该站点 API 端点已确认不可用"
    assert stub._enclosure_credential is False
    assert "kp.m-team.cc" in stub._api_bases


def test_api_candidates_fall_back_to_api_subdomain():
    """M-Team 这类站点的取种接口在独立子域，网页域名对 /api 一律 403。"""
    plugin = object.__new__(IYUUAutoSeed)

    candidates = plugin._IYUUAutoSeed__api_base_candidates(
        {"url": "https://kp.m-team.cc", "domain": "kp.m-team.cc"},
        "https://kp.m-team.cc",
    )

    assert candidates[-1] == "https://api.m-team.cc"
    assert candidates.index("https://m-team.cc") < candidates.index("https://api.m-team.cc")


def test_api_candidates_keep_dedup_for_plain_domains():
    """站点地址本来就是注册域名时，候选不重复且 api 子域仍在最后。"""
    plugin = object.__new__(IYUUAutoSeed)

    candidates = plugin._IYUUAutoSeed__api_base_candidates(
        {"url": "https://hdchina.org", "domain": "hdchina.org"},
        "https://hdchina.org",
    )

    assert candidates[0] == "https://hdchina.org"
    assert candidates[-1] == "https://api.hdchina.org"


def test_retry_resends_with_fresh_timestamp():
    """读超时重发要重取时间戳，不能把上一个窗口的旧值再发一遍。"""
    seen = []

    def _post(url, **kwargs):
        seen.append(dict(kwargs.get("json") or {}))
        if len(seen) == 1:
            return None
        return _Response({"code": 0, "data": {"hash-b": {"torrent": []}}})

    helper = IyuuHelper("test-token")
    helper._sid_sha1 = "sid-sha1"
    ticks = iter([1000.0, 1001.0, 1002.0])

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.sleep"), \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.time", side_effect=lambda: next(ticks)):
        request_utils.return_value.post_res.side_effect = _post

        result, message, code = helper.get_seed_info(["hash-b"])

    assert result == {"hash-b": {"torrent": []}}
    assert code == 0
    # 构造参数用 1000，两次发送分别刷新成 1001 与 1002
    assert [item["timestamp"] for item in seen] == [1001, 1002]


def test_stale_timestamp_response_retries_with_new_timestamp():
    """服务端回「时间戳已过期」时换新时间戳重打一次，而不是直接判失败。"""
    seen = []

    def _post(url, **kwargs):
        seen.append(dict(kwargs.get("json") or {}))
        if len(seen) == 1:
            return _Response({"code": 400, "msg": "时间戳已过期"})
        return _Response({"code": 0, "data": {"hash-b": {"torrent": []}}})

    helper = IyuuHelper("test-token")
    helper._sid_sha1 = "sid-sha1"
    ticks = iter([2000.0, 2001.0, 2002.0])

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.time", side_effect=lambda: next(ticks)):
        request_utils.return_value.post_res.side_effect = _post

        result, message, code = helper.get_seed_info(["hash-b"])

    assert code == 0 and result == {"hash-b": {"torrent": []}}
    assert len(seen) == 2
    assert seen[0]["timestamp"] != seen[1]["timestamp"]


def test_stale_timestamp_gives_up_after_one_retry():
    """重试一次仍判过期就返回错误，不无限重试。"""
    calls = []

    def _post(url, **kwargs):
        calls.append(dict(kwargs.get("json") or {}))
        return _Response({"code": 400, "msg": "时间戳已过期"})

    helper = IyuuHelper("test-token")
    helper._sid_sha1 = "sid-sha1"

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.post_res.side_effect = _post

        result, message, code = helper.get_seed_info(["hash-b"])

    assert result is None
    assert code == 400
    assert "时间戳已过期" in message
    assert len(calls) == 2


def test_http_400_stale_timestamp_retries_with_new_timestamp():
    """服务端改用 HTTP 400 回时间戳过期时同样换新时间戳重试一次。"""
    seen = []

    def _post(url, **kwargs):
        seen.append(dict(kwargs.get("json") or {}))
        if len(seen) == 1:
            return _NonOkResponse({"code": 400, "msg": "时间戳已过期"},
                                  text='{"code":400,"msg":"时间戳已过期"}', status_code=400)
        return _Response({"code": 0, "data": {"hash-b": {"torrent": []}}})

    helper = IyuuHelper("test-token")
    helper._sid_sha1 = "sid-sha1"
    ticks = iter([3000.0, 3001.0, 3002.0])

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.time", side_effect=lambda: next(ticks)):
        request_utils.return_value.post_res.side_effect = _post

        result, message, code = helper.get_seed_info(["hash-b"])

    assert code == 0 and result == {"hash-b": {"torrent": []}}
    assert len(seen) == 2
    assert seen[0]["timestamp"] != seen[1]["timestamp"]


def test_empty_batch_404_after_data_does_not_fallback():
    """本轮已查到数据后，单批业务 404 不再触发子集→全量回退（#1506）。"""
    helper = _helper(_report_sids=[1])
    reported = []
    responses = [
        _Response({"code": 0, "data": {"sid_sha1": "sha-subset"}}),
        _Response({"code": 0, "data": {"hash-a": {"torrent": []}}}),
        _Response({"code": 404, "msg": "未查询到可辅种数据"}),
    ]

    def _post(url, **kwargs):
        if "reportExisting" in url:
            reported.append(list(kwargs["json"]["sid_list"]))
        return responses.pop(0)

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.post_res.side_effect = _post

        first, _, _ = helper.get_seed_info(["hash-a"])
        second, message, code = helper.get_seed_info(["hash-b"])

    assert first == {"hash-a": {"torrent": []}}
    assert second is None
    assert code == 404
    assert "未查询到可辅种数据" in message
    assert reported == [[1]]
    assert helper._fallback_attempted is False


def test_http_400_throttle_backs_off_and_recovers():
    """HTTP 400「访问频率过快」按退避重试，不再按接口异常中止（#1506）。"""
    seen = []
    sleeps = []

    def _post(url, **kwargs):
        seen.append(1)
        if len(seen) == 1:
            return _NonOkResponse({"code": 400, "msg": "访问频率过快"},
                                  text='{"code":400,"msg":"访问频率过快"}', status_code=400)
        return _Response({"code": 0, "data": {"hash-b": {"torrent": []}}})

    helper = IyuuHelper("test-token")
    helper._sid_sha1 = "sid-sha1"

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.sleep", side_effect=sleeps.append):
        request_utils.return_value.post_res.side_effect = _post

        result, message, code = helper.get_seed_info(["hash-b"])

    assert result == {"hash-b": {"torrent": []}}
    assert code == 0
    assert sleeps == [helper._throttle_backoffs[0]]
    assert len(seen) == 2


def test_business_400_throttle_backs_off_and_recovers():
    """业务码 400「访问频率过快」同样退避重试后恢复。"""
    seen = []
    sleeps = []

    def _post(url, **kwargs):
        seen.append(1)
        if len(seen) == 1:
            return _Response({"code": 400, "msg": "访问频率过快"})
        return _Response({"code": 0, "data": {"hash-b": {"torrent": []}}})

    helper = IyuuHelper("test-token")
    helper._sid_sha1 = "sid-sha1"

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.sleep", side_effect=sleeps.append):
        request_utils.return_value.post_res.side_effect = _post

        result, message, code = helper.get_seed_info(["hash-b"])

    assert result == {"hash-b": {"torrent": []}}
    assert code == 0
    assert sleeps == [helper._throttle_backoffs[0]]


def test_http_400_non_throttle_keeps_response_message():
    """非频控的 HTTP 400 也保留响应体原因，不再只报 Bad Request。"""
    response = _NonOkResponse({"code": 400, "msg": "参数错误"},
                              text='{"code":400,"msg":"参数错误"}', status_code=400)
    helper = IyuuHelper("test-token")
    helper._sid_sha1 = "sid-sha1"

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = response

        result, message, code = helper.get_seed_info(["hash-b"])

    assert result is None
    assert code == 400
    assert "参数错误" in message


def test_first_report_throttle_backs_off_then_recovers():
    """本轮首次上报站点被频控时同样按退避重打。"""
    helper = _helper(_report_sids=[1])
    reported = []
    sleeps = []
    responses = [
        _Response({"code": 400, "msg": "访问频率过快"}),
        _Response({"code": 0, "data": {"sid_sha1": "sha-subset"}}),
        _Response({"code": 0, "data": {"hash-a": {"torrent": []}}}),
    ]

    def _post(url, **kwargs):
        if "reportExisting" in url:
            reported.append(list(kwargs["json"]["sid_list"]))
        return responses.pop(0)

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.sleep", side_effect=sleeps.append):
        request_utils.return_value.post_res.side_effect = _post

        result, message, code = helper.get_seed_info(["hash-a"])

    assert result == {"hash-a": {"torrent": []}}
    assert code == 0
    assert reported == [[1], [1]]
    assert sleeps == [helper._report_backoffs[0]]
