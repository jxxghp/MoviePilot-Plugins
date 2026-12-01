"""IYUUAutoSeed V2 辅种缓存与失败判定测试。

缓存结构为 ``hash -> {"expire": 过期时间戳, "tries": 已重试次数}``：``expire`` 为 0 表示不再
重试，非 0 到期后放行；旧版 ``list`` 与 ``hash -> 时间戳`` 结构不再兼容，读入时丢弃条目。
判定顺序：不解读站点文案，404/410 与其它未知原因统一按 3 天一次退避、满 5 次判失效；
5xx、超时、限流与下载器问题只在本轮跳过，不写跨轮失效缓存。
站点层另有每轮请求上限、连续失败上限、跨轮熔断与流控/配额窗口，都不写种子缓存。
失败原因取站点响应原话，仅用于展示；同站其它种子成功不作为判失效的证据。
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


def test_permanent_entry_loads_back_as_permanent():
    """写盘再读回的永久条目仍然不再重试。"""
    cache = _load({HASH: _entry(0, 2)})

    assert cache[HASH] == _entry(0.0, 2)
    assert _hit(cache, HASH) is True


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


def _seed_plugin():
    """构造带独立缓存与计数的插件实例。"""
    plugin = _plugin()
    plugin._error_caches = {}
    plugin._permanent_error_caches = {}
    plugin._failure_reasons = {}
    plugin._site_fail_counts = {}
    plugin._site_round_counts = {}
    plugin._site_cooldown = {}
    plugin._site_cooldown_waits = {}
    plugin._site_quota_until = {}
    plugin._site_down = set()
    plugin._site_ok = set()
    plugin._site_fail_streak = {}
    plugin._credential_sites = set()
    plugin.fail = plugin.cached = plugin.dead = plugin.skipped = 0
    return plugin


def test_server_error_only_skips_this_round():
    """5xx 属站点侧异常，只进本轮去重缓存，不占用种子重试次数。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure(HASH, "猫站", "下载种子出错，状态码：500")

    assert HASH in plugin._error_caches
    assert plugin.fail == 1 and plugin.cached == 1 and plugin.dead == 0
    assert plugin._permanent_error_caches == {}


def test_gone_wording_takes_backoff_instead_of_dead():
    """站点说种子不存在也只按次数退避，不凭文案提前判失效。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "馒头", 'HTTP 200 application/json「種子未找到」')

    assert HASH not in plugin._error_caches
    assert plugin._permanent_error_caches[HASH]["tries"] == 1
    assert plugin._permanent_error_caches[HASH]["expire"] > time.time() + 2 * 86400
    assert plugin.dead == 0 and plugin.cached == 1


@pytest.mark.parametrize("reason", [
    "下载种子出错，状态码：502",
    "下载种子出错，状态码：503",
    "无法打开链接：请求超时",
    "无法打开链接：网络连接失败",
    "未下载到种子数据",
    "QB 拒绝添加任务",
])
def test_transient_failure_never_marks_seed_dead(reason):
    """站点侧暂时异常与下载器问题即使站点本轮成功过，也不判种子失效。"""
    plugin = _seed_plugin()
    plugin._site_ok = {"cat.example"}

    plugin._IYUUAutoSeed__register_seed_failure(HASH, "猫站", reason, "cat.example")

    assert HASH in plugin._error_caches
    assert plugin._permanent_error_caches == {}
    assert plugin.dead == 0 and plugin.cached == 1


def test_content_error_hints_credentials_without_settling():
    """种子被换成错误页时提示检查凭据，但只在本轮跳过、不判失效。"""
    plugin = _seed_plugin()
    plugin._site_down = set()
    plugin._site_fail_streak = {}

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "种子数据有误，请确认链接是否正确", "cat.example")

    assert HASH in plugin._error_caches
    assert plugin._site_fail_streak["cat.example"] == 1
    assert plugin.dead == 0 and plugin.cached == 1


def test_probed_quota_wording_does_not_override_404():
    """探测页里出现「下载数」不能把 404 变成配额窗口，仍按资源缺失进入退避。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：404", "cat.example",
        detail="下载种子出错，状态码：404 HTTP 200 text/html「本站下载数已达上限」")

    assert plugin._site_quota_until == {}
    assert plugin._permanent_error_caches[HASH]["tries"] == 1
    assert plugin.dead == 0


def test_quota_wording_in_host_reason_still_wins():
    """宿主原话就是配额时照旧记窗口，护栏只约束探测页文案。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "本站每小时下载数已达上限", "cat.example")

    assert plugin._site_quota_until["cat.example"] > time.time()
    assert plugin._permanent_error_caches == {}
    assert plugin.dead == 0


def test_missing_seed_backs_off_until_limit_then_dead():
    """404 每次三天、满 5 次转失效，期间条目带未来过期时间而不是永久。"""
    plugin = _seed_plugin()

    for attempt in range(1, 5):
        plugin._IYUUAutoSeed__register_seed_failure(
            HASH, "猫站", "下载种子出错，状态码：404", "cat.example")
        entry = plugin._permanent_error_caches[HASH]
        assert entry["tries"] == attempt
        assert entry["expire"] > time.time() + 2 * 86400
    assert plugin.dead == 0

    plugin._permanent_error_caches = {HASH: _entry(time.time() - 1, 4)}
    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：404", "cat.example")

    assert plugin._permanent_error_caches[HASH]["expire"] == 0
    assert plugin.dead == 1


def test_backoff_entry_can_be_promoted_to_dead_before_expiry():
    """退避条目即使还没到期，达到重试上限也要能升级为永久失效。"""
    plugin = _seed_plugin()

    for _ in range(5):
        plugin._IYUUAutoSeed__register_seed_failure(
            HASH, "猫站", "Invalid torrent id", "cat.example")

    assert plugin._permanent_error_caches[HASH]["expire"] == 0
    assert plugin.dead == 1

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "Invalid torrent id", "cat.example")

    assert plugin._permanent_error_caches[HASH]["expire"] == 0
    assert plugin.dead == 1


def test_site_success_keeps_ttl_backoff_intact():
    """404 退避只按自身次数推进，同站其它种子成功不会提前把它判失效。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：404", "cat.example")
    expire = plugin._permanent_error_caches[HASH]["expire"]

    plugin._site_ok = {"cat.example"}

    assert plugin._permanent_error_caches[HASH]["expire"] == expire
    assert plugin._permanent_error_caches[HASH]["tries"] == 1
    assert plugin.dead == 0


def test_probed_gone_wording_still_backs_off():
    """探测补上的站点原话不参与判定，仍按 404 退避。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：404", "cat.example",
        detail="下载种子出错，状态码：404 HTTP 404 text/html「種子未找到」")

    assert HASH not in plugin._error_caches
    assert plugin._permanent_error_caches[HASH]["expire"] > time.time() + 2 * 86400
    assert plugin.dead == 0


def test_probed_404_login_page_is_site_rejection():
    """探测显示是登录页时按站点拒绝处理，不把 404 当资源缺失退避。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：404", "cat.example",
        detail="下载种子出错，状态码：404 HTTP 404 text/html「请先登录」")

    assert HASH not in plugin._permanent_error_caches
    assert "cat.example" in plugin._site_down


def test_probed_403_still_stops_site():
    """探测结果带 HTTP 前缀也不能让 403 掉进兜底分支。"""
    plugin = _seed_plugin()
    plugin._site_ok = {"cat.example"}
    plugin._site_down = set()
    plugin._credential_sites = set()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：403", "cat.example",
        detail="下载种子出错，状态码：403 HTTP 403 text/html「Access denied」")

    assert "cat.example" in plugin._site_down
    assert plugin._credential_sites == {"猫站"}
    assert plugin._permanent_error_caches == {}
    assert plugin.dead == 0


def test_server_error_counts_toward_site_failure():
    """5xx 计入站点连续失败，连撞 20 个停站，但仍不判种子死。"""
    plugin = _seed_plugin()
    plugin._site_down = set()
    plugin._site_fail_streak = {}

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：503", "cat.example",
        detail="下载种子出错，状态码：503 HTTP 503 text/html「maintenance」")

    assert plugin._site_fail_streak["cat.example"] == 1
    assert HASH in plugin._error_caches
    assert plugin.dead == 0


def test_network_failure_does_not_count_toward_site_failure():
    """本地链路失败可能出在代理或网络，不算到站点头上。"""
    plugin = _seed_plugin()
    plugin._site_down = set()
    plugin._site_fail_streak = {}

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "无法打开链接：请求超时", "cat.example")

    assert plugin._site_fail_streak == {}
    assert HASH in plugin._error_caches
    assert plugin.dead == 0


def test_repeated_unknown_wording_reaches_limit_then_dead():
    """同一个种子反复因未知文案失败，满重试次数后才判失效。"""
    plugin = _seed_plugin()

    for attempt in range(1, 5):
        plugin._IYUUAutoSeed__register_seed_failure(HASH, "猫站", "没有该ID的种子", "cat.example")
        assert plugin._permanent_error_caches[HASH]["tries"] == attempt
        assert plugin._permanent_error_caches[HASH]["expire"] > time.time()
    assert plugin.dead == 0

    plugin._permanent_error_caches = {HASH: _entry(time.time() - 1, 4)}
    plugin._IYUUAutoSeed__register_seed_failure(HASH, "猫站", "没有该ID的种子", "cat.example")

    assert plugin._permanent_error_caches[HASH]["expire"] == 0
    assert plugin.dead == 1


def test_forbidden_stops_site_without_marking_seed_dead():
    """取种接口 403 属站点级鉴权失败，停本轮该站但不判种子失效。"""
    plugin = _seed_plugin()
    plugin._site_ok = {"cat.example"}
    plugin._site_down = set()
    plugin._credential_sites = set()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：403", "cat.example")

    assert "cat.example" in plugin._site_down
    assert plugin._credential_sites == {"猫站"}
    assert HASH in plugin._error_caches
    assert plugin._permanent_error_caches == {}
    assert plugin.dead == 0 and plugin.cached == 1


def test_forbidden_stays_retryable():
    """401/403 只停本轮该站，即使该站随后成功也不会被提升为失效。"""
    plugin = _seed_plugin()
    plugin._site_down = set()
    plugin._credential_sites = set()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：401", "cat.example")
    plugin._site_ok = {"cat.example"}

    assert HASH in plugin._error_caches
    assert plugin._permanent_error_caches == {}
    assert plugin.dead == 0


def test_content_error_does_not_die_after_site_success():
    """同站成功过遇到错误页仍只本轮跳过，不判失效也不连坐整站。"""
    plugin = _seed_plugin()
    plugin._site_ok = {"cat.example"}
    plugin._site_down = set()
    plugin._site_fail_streak = {}

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "种子数据有误，请确认链接是否正确", "cat.example")

    assert HASH in plugin._error_caches
    assert plugin._permanent_error_caches == {}
    # 健康站上的单个错误页不连坐整站，整站都错时交给每轮请求上限兜底
    assert plugin._site_fail_streak == {}
    assert plugin.dead == 0 and plugin.cached == 1





def test_failure_reason_and_site_are_collected_for_notice():
    """失败原因与站点分布按轮收集，同一原因只留首个站点示例。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure("a" * 40, "猫站", "没有该ID的种子")
    plugin._IYUUAutoSeed__register_seed_failure("b" * 40, "青蛙", "没有该ID的种子")
    plugin._IYUUAutoSeed__register_seed_failure("c" * 40, "AGSVPT", "你没有该权限！")

    assert plugin._failure_reasons == {"没有该ID的种子": "猫站", "你没有该权限！": "AGSVPT"}
    assert plugin._site_fail_counts == {"猫站": 1, "青蛙": 1, "AGSVPT": 1}


def test_round_limit_skips_without_counting_failure():
    """超单站每轮上限只跳过，不计失败也不拉黑种子。"""
    plugin = _seed_plugin()
    plugin._site_round_limit = 2

    results = [plugin._IYUUAutoSeed__site_round_limited("a.example") for _ in range(3)]

    assert results == [False, False, True]
    assert plugin.fail == 0
    assert plugin._error_caches == {}


def test_round_limit_zero_means_unlimited():
    """上限配 0 时不限速，站点恢复后不会因计数被挡。"""
    plugin = _seed_plugin()
    plugin._site_round_limit = 0

    assert plugin._IYUUAutoSeed__site_round_limited("a.example") is False


def test_probe_is_skipped_for_network_failures():
    """网络层失败不再多打一次请求，避免死站按候选数叠加超时。"""
    plugin = _seed_plugin()

    assert plugin._IYUUAutoSeed__probe_worthwhile("无法打开链接") is False
    assert plugin._IYUUAutoSeed__probe_worthwhile("下载种子出错，状态码：404") is True


def test_sanitize_reason_prefers_api_message():
    """API 站点的 JSON 错误体取 message，不把整段 JSON 塞进日志。"""
    sanitize = IYUUAutoSeed._IYUUAutoSeed__sanitize_reason

    assert sanitize('{"code":"1","data":null,"message":"种子未找到"}') == "种子未找到"


def test_sanitize_reason_drops_style_and_scripts():
    """HTML 先去掉样式与脚本，否则前 80 字全是 CSS。"""
    sanitize = IYUUAutoSeed._IYUUAutoSeed__sanitize_reason
    html = ("<html><head><style>.a{color:red}</style><script>var x=1</script></head>"
            "<body><h2>错误</h2><td>没有该ID的种子</td></body></html>")

    assert sanitize(html) == "错误 没有该ID的种子"


def test_sanitize_reason_marks_cloudflare_challenge():
    """CF 托管挑战页跨站同一模板，正文全是 JS，直接标成拦截而不抄 JS。"""
    sanitize = IYUUAutoSeed._IYUUAutoSeed__sanitize_reason
    page = ("<!DOCTYPE html><html lang=\"en-US\"><head><title>Just a moment...</title>"
            "<script>(function(){window._cf_chl_opt={cFPWv:'g',cRay:'8f2c1b'};})();</script>"
            "</head><body>Enable JavaScript and cookies to continue</body></html>")

    assert sanitize(page) == "Cloudflare 人机校验拦截"


def test_sanitize_reason_keeps_turnstile_login_page():
    """页面内嵌 Turnstile 是正常登录页，不能当成人机校验拦截。"""
    sanitize = IYUUAutoSeed._IYUUAutoSeed__sanitize_reason
    page = ("<html><head><title>ＰＴ之友俱乐部 :: 登录 PTerClub</title></head><body>"
            "<div class=\"cf-turnstile\" data-sitekey=\"0x4AAAA\"></div>"
            "<script src=\"https://challenges.cloudflare.com/turnstile/v0/api.js\"></script>"
            "</body></html>")

    assert sanitize(page) != "Cloudflare 人机校验拦截"
    assert "PTerClub" in sanitize(page)


def test_sanitize_reason_redacts_credentials():
    """正文里的 passkey 与长 hash 一律脱敏。"""
    sanitize = IYUUAutoSeed._IYUUAutoSeed__sanitize_reason

    text = sanitize("错误 没有该ID的种子 passkey=" + "f" * 32)

    assert "f" * 32 not in text
    assert "passkey=<redacted>" in text


def test_sanitize_reason_truncates_for_log():
    """超长正文截断到展示长度，日志与通知不被撑爆。"""
    sanitize = IYUUAutoSeed._IYUUAutoSeed__sanitize_reason

    assert len(sanitize("错误" + "长" * 500)) == IYUUAutoSeed._probe_max_chars


class _FakeResponse:
    """只提供探测需要的状态码、响应头与前缀数据流。"""

    status_code = 404
    headers = {"Content-Type": "text/html; charset=utf-8"}

    def iter_bytes(self):
        yield b"<html><body><style>.a{color:red}</style>"
        yield b"Oops! this record does not exists</body></html>"


class _FakeRequest:
    """替代 RequestUtils，验证探测走流式前缀读取。"""

    def get_stream(self, url):
        from contextlib import contextmanager

        @contextmanager
        def _open():
            yield _FakeResponse()

        return _open()


def test_probe_uses_response_head_as_reason(monkeypatch):
    """探测把状态码与站点的响应原话拼成原因，样式内容不会混进来。"""
    plugin = _seed_plugin()
    monkeypatch.setattr(iyuuautoseed, "RequestUtils", lambda **kwargs: _FakeRequest())

    reason = plugin._IYUUAutoSeed__probe_failure_reason(
        "https://example.invalid/download?id=1", {"name": "猫站"}, use_cookie=False,
        fallback="下载种子出错，状态码：404")

    assert reason.startswith("HTTP 404 text/html「")
    assert "does not exist" in reason
    assert "color:red" not in reason


def test_probe_falls_back_when_disabled(monkeypatch):
    """开关关闭或不给地址时直接沿用宿主文案，不发额外请求。"""
    plugin = _seed_plugin()
    plugin._probe_reason = False
    monkeypatch.setattr(iyuuautoseed, "RequestUtils", lambda **kwargs: _FakeRequest())

    assert plugin._IYUUAutoSeed__probe_failure_reason(
        "https://example.invalid/x", {"name": "猫站"}, True, "下载种子出错，状态码：404"
    ) == "下载种子出错，状态码：404"
    assert plugin._IYUUAutoSeed__probe_failure_reason(
        None, {"name": "猫站"}, True, "未获取到取种链接"
    ) == "未获取到取种链接"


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


def test_single_site_failure_does_not_stop_site():
    """单个种子拿不到取种链接只跳过它，不停整站。"""
    plugin = _seed_plugin()
    plugin.__dict__.setdefault("_site_down", set())
    plugin.__dict__.setdefault("_site_fail_streak", {})

    plugin._IYUUAutoSeed__note_site_failure("cat.example")

    assert plugin._site_down == set()
    assert plugin._site_fail_streak["cat.example"] == 1


def test_repeated_site_failure_stops_site_for_round():
    """同站连续 20 次站点级失败才在本轮停手，且不记种子失败。"""
    plugin = _seed_plugin()
    plugin.__dict__.setdefault("_site_down", set())
    plugin.__dict__.setdefault("_site_fail_streak", {})

    for _ in range(19):
        plugin._IYUUAutoSeed__note_site_failure("cat.example")
    assert plugin._site_down == set()

    plugin._IYUUAutoSeed__note_site_failure("cat.example")
    assert "cat.example" in plugin._site_down
    assert plugin._error_caches == {}


def test_site_failure_streak_resets_after_success():
    """该站取种成功后连续计数清零，之前几次不计入下一个。"""
    plugin = _seed_plugin()
    plugin.__dict__.setdefault("_site_down", set())
    plugin.__dict__.setdefault("_site_fail_streak", {})

    plugin._IYUUAutoSeed__note_site_failure("cat.example")
    plugin._IYUUAutoSeed__note_site_failure("cat.example")
    plugin._IYUUAutoSeed__clear_site_failure("cat.example")
    plugin._IYUUAutoSeed__note_site_failure("cat.example")

    assert "cat.example" not in plugin._site_down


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


def test_site_success_keeps_earlier_failure_retryable():
    """同站随后取种成功不改变此前失败那个的退避计数。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "HTTP 200 text/html「你没有该权限！」", "cat.example")
    expire = plugin._permanent_error_caches[HASH]["expire"]

    plugin._site_ok = {"cat.example"}

    assert plugin._permanent_error_caches[HASH]["tries"] == 1
    assert plugin._permanent_error_caches[HASH]["expire"] == expire
    assert plugin.dead == 0


def test_unknown_failure_backs_off_when_site_never_succeeds():
    """同站一个都没取到也不立即判失效，按次数退避后到期重试。"""
    plugin = _seed_plugin()

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "HTTP 200 text/html「你没有该权限！」", "cat.example")
    plugin._site_ok = {"other.example"}

    assert plugin._permanent_error_caches[HASH]["tries"] == 1
    assert plugin._permanent_error_caches[HASH]["expire"] > time.time() + 2 * 86400
    assert plugin.dead == 0


def test_failure_after_site_success_stays_retryable():
    """同站本轮先成功、后失败，404 只按自身退避处理，不因同站成功连坐失效。"""
    plugin = _seed_plugin()
    plugin._site_ok = {"cat.example"}

    plugin._IYUUAutoSeed__register_seed_failure(
        HASH, "猫站", "下载种子出错，状态码：404", "cat.example")

    assert plugin._permanent_error_caches[HASH]["tries"] == 1
    assert plugin._permanent_error_caches[HASH]["expire"] > time.time()
    assert plugin.dead == 0


def test_healthy_site_failure_does_not_count_against_it():
    """该站本轮已成功取种时，个别种子拿不到链接不累计、也不停站。"""
    plugin = _seed_plugin()
    plugin._site_ok = {"cat.example"}
    plugin._site_down = set()
    plugin._site_fail_streak = {}

    for _ in range(50):
        plugin._IYUUAutoSeed__note_site_failure("cat.example")

    assert plugin._site_down == set()
    assert plugin._site_fail_streak == {}


def test_site_wide_evidence_bypasses_healthy_site_protection():
    """站点先成功一个后整站 5xx，仍要在 20 次内停手，而不是打满请求上限。"""
    plugin = _seed_plugin()
    plugin._site_ok = {"cat.example"}
    plugin._site_down = set()
    plugin._site_fail_streak = {}

    for index in range(plugin._site_fail_streak_limit):
        plugin._IYUUAutoSeed__register_seed_failure(
            f"{index:040x}", "猫站", "下载种子出错，状态码：502", "cat.example",
            detail="下载种子出错，状态码：502 HTTP 502 text/html「bad gateway」")

    assert plugin._site_down == {"cat.example"}
    assert plugin._site_fail_streak["cat.example"] == plugin._site_fail_streak_limit
    assert plugin._permanent_error_caches == {}
    assert plugin.dead == 0


def test_site_side_login_page_keeps_every_seed_retryable():
    """整站被登录页拦住时，多个种子都不累计重试次数，不会十几天后集体判死。"""
    plugin = _seed_plugin()
    hashes = [f"{index:040x}" for index in range(5)]

    for seed_hash in hashes:
        plugin._IYUUAutoSeed__register_seed_failure(
            seed_hash, "猫站", "HTTP 200 text/html「您还没有登录」", "cat.example")

    assert plugin._permanent_error_caches == {}
    assert plugin.dead == 0 and plugin.cached == 5
    assert plugin._site_side_domains == {"cat.example"}
    assert plugin._credential_sites == {"猫站"}
    # 只按站点记一次连续失败，避免按种子逐条累计把熔断计数灌满
    assert plugin._site_fail_streak["cat.example"] == 1
    assert set(plugin._error_caches) == set(hashes)


def test_site_side_judgement_withdraws_earlier_backoff_entries():
    """判定为站点侧问题后，本轮先前记下的退避次数要撤回，旧条目不能留下。"""
    plugin = _seed_plugin()
    first, second, third = (f"{index:040x}" for index in range(3))

    for seed_hash in (first, second):
        plugin._IYUUAutoSeed__register_seed_failure(
            seed_hash, "猫站", "HTTP 200 text/html「您还没有登录」", "cat.example")
    assert plugin._permanent_error_caches[first]["tries"] == 1

    plugin._IYUUAutoSeed__register_seed_failure(
        third, "猫站", "HTTP 200 text/html「您还没有登录」", "cat.example")

    assert plugin._permanent_error_caches == {}
    assert plugin.cached == 3 and plugin.dead == 0
    assert all(seed_hash in plugin._error_caches for seed_hash in (first, second, third))


def test_healthy_site_keeps_counting_unknown_failures():
    """该站本轮已正常取种过时，陌生失败仍按次数累计，单个死种照常判失效。"""
    plugin = _seed_plugin()
    plugin._site_ok = {"cat.example"}

    for seed_hash in (f"{index:040x}" for index in range(5)):
        plugin._IYUUAutoSeed__register_seed_failure(
            seed_hash, "猫站", "HTTP 200 text/html「您还没有登录」", "cat.example")

    assert plugin._permanent_error_caches
    assert all(entry["tries"] == 1 for entry in plugin._permanent_error_caches.values())
    assert plugin._site_side_domains == set()


def test_site_side_judgement_rescues_seed_settled_in_same_round():
    """同一轮内刚被判死的种子也要撤回，恢复成退避条目并把失效计数减回去。"""
    plugin = _seed_plugin()
    dying = "d" * 40
    # 这个已累计 4 次，本轮第 5 次会直接判死
    plugin._permanent_error_caches = {dying: _entry(time.time() - 1, 4)}
    plugin._IYUUAutoSeed__register_seed_failure(
        dying, "猫站", "HTTP 200 text/html「您还没有登录」", "cat.example")
    assert plugin.dead == 1
    assert plugin._permanent_error_caches[dying]["expire"] == 0

    for index in range(2):
        plugin._IYUUAutoSeed__register_seed_failure(
            f"{index:040x}", "猫站", "HTTP 200 text/html「您还没有登录」", "cat.example")

    assert plugin.dead == 0
    assert plugin.cached == 3
    assert len(plugin._permanent_error_caches) == 1
    assert plugin._permanent_error_caches[dying]["tries"] == 4
    assert plugin._permanent_error_caches[dying]["expire"] > time.time()


def test_site_side_unknown_failures_enter_round_hold():
    """整站陌生失败不写 _site_down，但同样要进跨轮熔断，否则每轮撞满该站候选。"""
    plugin = _seed_plugin()
    plugin._site_down = set()
    plugin._site_down_reason = {}

    for round_seq in range(1, 5):
        plugin._round_seq = round_seq
        plugin._site_ok = set()
        plugin._site_side_domains = {"cat.example"}
        plugin._IYUUAutoSeed__escalate_site_failures()

    assert plugin._site_fail_rounds["cat.example"] == 4
    assert plugin._site_hold_until["cat.example"] == 7
    plugin._round_seq = 5
    assert plugin._IYUUAutoSeed__site_held("cat.example") is True
    plugin._round_seq = 7
    assert plugin._IYUUAutoSeed__site_held("cat.example") is False


def test_site_side_domain_with_round_success_is_not_counted():
    """该站本轮有成功取种时不进熔断，正常站点不被陌生话术连坐。"""
    plugin = _seed_plugin()
    plugin._site_down = set()
    plugin._site_down_reason = {}
    plugin._round_seq = 1
    plugin._site_side_domains = {"cat.example"}
    plugin._site_ok = {"cat.example"}

    plugin._IYUUAutoSeed__escalate_site_failures()

    assert plugin._site_fail_rounds == {}
    assert plugin._site_hold_until == {}


def test_absorb_restores_earliest_tries_for_repeated_seed():
    """同一个种子本轮被记多次时，撤回要落在最早的那次次数上。"""
    plugin = _seed_plugin()
    repeated = "e" * 40
    plugin._permanent_error_caches = {repeated: _entry(time.time() + 86400, 2)}

    for _ in range(2):
        plugin._IYUUAutoSeed__register_seed_failure(
            repeated, "猫站", "HTTP 200 text/html「您还没有登录」", "cat.example")
    assert plugin._permanent_error_caches[repeated]["tries"] == 4

    for index in range(2):
        plugin._IYUUAutoSeed__register_seed_failure(
            f"{index:040x}", "猫站", "HTTP 200 text/html「您还没有登录」", "cat.example")

    assert plugin._permanent_error_caches[repeated]["tries"] == 2
