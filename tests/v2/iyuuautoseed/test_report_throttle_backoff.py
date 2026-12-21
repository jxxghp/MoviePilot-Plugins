"""IYUUAutoSeed V2 站点上报频控容错的回归测试（#1491）。"""

from unittest.mock import patch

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
        """返回模拟 JSON 结果。"""
        return self._payload


def _helper(**overrides) -> IyuuHelper:
    """构造一个已带站点清单的 helper，避免用例重复铺缓存。"""
    helper = IyuuHelper("test-token")
    helper._sites = dict(_SITES)
    for key, value in overrides.items():
        setattr(helper, key, value)
    return helper


def _post_by_url(calls, responses):
    """按调用顺序吐预置响应，并记录每次上报的站点集合。"""

    def _post(url, **kwargs):
        if "reportExisting" in url:
            calls.append(list(kwargs["json"]["sid_list"]))
        return responses.pop(0)

    return _post


def test_fallback_report_backoff_recovers_from_throttle():
    """回退全量重报撞上频控时按退避重打，不应让整轮停在一次上报上（#1491）。"""
    helper = _helper(_report_sids=[1])
    reported = []
    sleeps = []
    responses = [
        _Response({"code": 0, "data": {"sid_sha1": "sha-subset"}}),
        _Response({"code": 404, "msg": "未查询到可辅种数据"}),
        _Response({"code": 400, "msg": "访问频率过快"}),
        _Response({"code": 0, "data": {"sid_sha1": "sha-full"}}),
        _Response({"code": 0, "data": {"hash-a": {"torrent": []}}}),
    ]

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.sleep",
                  side_effect=sleeps.append):
        request_utils.return_value.post_res.side_effect = _post_by_url(reported, responses)

        result, message, code = helper.get_seed_info(["hash-a"])

    assert result == {"hash-a": {"torrent": []}}
    assert code == 0
    # 子集一次、全量一次、被频控后重报一次
    assert reported == [[1], [1, 2, 3], [1, 2, 3]]
    assert sleeps == [helper._report_backoffs[0]]
    assert helper._report_full_only is True


def test_throttled_fallback_reports_real_reason_and_stops_subset():
    """重报始终被频控时透出真实原因，并让下一轮直接全量上报，不再背靠背重撞。"""
    helper = _helper(_report_sids=[1])
    reported = []
    sleeps = []
    responses = [
        _Response({"code": 0, "data": {"sid_sha1": "sha-subset"}}),
        _Response({"code": 404, "msg": "未查询到可辅种数据"}),
        _Response({"code": 400, "msg": "访问频率过快"}),
        _Response({"code": 400, "msg": "访问频率过快"}),
        _Response({"code": 400, "msg": "访问频率过快"}),
    ]

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.sleep",
                  side_effect=sleeps.append):
        request_utils.return_value.post_res.side_effect = _post_by_url(reported, responses)

        result, message, code = helper.get_seed_info(["hash-a"])

    assert result is None
    # 子集那轮的 404 会让上层写成“没有可辅种数据或无权限”，必须换成真实原因
    assert code == 400
    assert "访问频率过快" in message
    assert sleeps == list(helper._report_backoffs)
    assert helper._report_full_only is True


def test_non_throttle_failure_is_not_retried():
    """鉴权失败不属于频控，不退避重打，也不该被粘成全量上报。"""
    helper = _helper(_report_sids=[1])
    reported = []
    sleeps = []
    responses = [
        _Response({"code": 0, "data": {"sid_sha1": "sha-subset"}}),
        _Response({"code": 404, "msg": "未查询到可辅种数据"}),
        _Response({"code": 401, "msg": "token未注册，请先绑定推荐站点"}),
    ]

    with patch("app.plugins.iyuuautoseed.iyuu_helper.RequestUtils") as request_utils, \
            patch("app.plugins.iyuuautoseed.iyuu_helper.time.sleep",
                  side_effect=sleeps.append):
        request_utils.return_value.post_res.side_effect = _post_by_url(reported, responses)

        result, message, code = helper.get_seed_info(["hash-a"])

    assert result is None
    assert code == 401
    assert "token未注册" in message
    assert sleeps == []
    assert reported == [[1], [1, 2, 3]]
    assert helper._report_full_only is False


def test_full_only_sticky_released_when_local_sites_change():
    """本机上报集变化后重新尝试子集，不能永久钉在全量上报。"""
    helper = _helper(_report_full_only=True, _subset_key="1")

    helper.set_report_sids([1])
    assert helper._report_full_only is True

    helper.set_report_sids([1, 2])
    assert helper._report_full_only is False
    assert helper._subset_key == "1,2"


def test_full_only_sticky_kept_when_subset_unchanged():
    """上报集没变时保持全量粘住，否则下一轮又要背靠背撞一次频控。"""
    helper = _helper(_report_full_only=True, _subset_key="1,2")

    helper.set_report_sids([2, 1])

    assert helper._report_full_only is True
    assert helper._subset_key == "1,2"
