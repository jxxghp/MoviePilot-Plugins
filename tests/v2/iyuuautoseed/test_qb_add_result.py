"""qBittorrent 添加结果判定、遗留任务认领与配置容错的回归测试。"""

import hashlib
import time
from collections import UserList
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.plugins import iyuuautoseed
from app.plugins.iyuuautoseed import IYUUAutoSeed
from app.plugins.iyuuautoseed.iyuu_helper import IyuuHelper

# 名称改写后的私有方法，集中声明避免用例里到处写魔法字符串
DOWNLOAD = "_IYUUAutoSeed__download"
DOWNLOAD_TORRENT = "_IYUUAutoSeed__download_torrent"
ADOPT = "_IYUUAutoSeed__adopt_recheck_torrents"


def _bstr(value: bytes) -> bytes:
    return str(len(value)).encode() + b":" + value


# 目标种子内容与其真实 info_hash，取种后要按 hash 校验通过才允许添加
_TORRENT_INFO = b"d" + _bstr(b"length") + b"i1e" + _bstr(b"name") + _bstr(b"test.iso") + b"e"
SEED_HASH = hashlib.sha1(_TORRENT_INFO).hexdigest()
TORRENT_CONTENT = b"d" + _bstr(b"info") + _TORRENT_INFO + b"e"


def _plugin():
    """构造一个只带运行期状态的插件实例，不触发 init_plugin 的外部依赖。"""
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
    # 站点连接测试结果按域名记录；判定链读不到 True 就按站点不可用整站停手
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
    plugin._reuse_save_path = True
    plugin._auto_downloader = None
    plugin._size = 0
    plugin._nopaths = None
    plugin._nolabels = None
    return plugin


def _qb_service(torrents=None):
    service = SimpleNamespace(name="QB", type="qbittorrent", instance=Mock())
    service.instance.get_torrents.return_value = (torrents or [], None)
    service.instance.add_torrent.return_value = (True, ["added-hash"])
    service.instance.get_torrent_id_by_tag.return_value = "tag-hash"
    service.instance.delete_torrents_tag.return_value = True
    return service


@pytest.fixture
def reseed(monkeypatch):
    """馒头 API 取种链路可跑通的 qB 场景。"""
    plugin = _plugin()
    seed = {"sid": 3, "torrent_id": 42, "info_hash": SEED_HASH}
    service = _qb_service()
    sites = Mock()
    torrent = Mock()
    request = Mock()
    sites.get_indexer.side_effect = {}.get
    sites.get_indexers.return_value = [
        {"id": 6, "name": "M-Team", "domain": "m-team.io", "url": "https://kp.m-team.io/", "apikey": "test-key"}
    ]
    sites.check.return_value = (False, "")
    torrent.download_torrent.return_value = (None, TORRENT_CONTENT, None, None, None)
    request.return_value.post_res.return_value.json.return_value = {
        "data": "https://download.example/torrent"
    }
    monkeypatch.setattr(iyuuautoseed, "SitesHelper", lambda: sites)
    monkeypatch.setattr(iyuuautoseed, "TorrentHelper", lambda: torrent)
    monkeypatch.setattr(iyuuautoseed, "RequestUtils", request)
    plugin.iyuu_helper._sites = {
        3: {"base_url": "api.m-team.cc", "download_page": "api/torrent/genDlToken"}
    }
    return SimpleNamespace(plugin=plugin, seed=seed, service=service, sites=sites, torrent=torrent,
                           request=request)


# ---------------------------------------------------------------- 添加结果判定

def test_qb_ids_are_used_without_tag_polling(reseed):
    """添加响应已带任务标识时直接取用，不再逐个种子轮询标签。"""
    torrent_hash, added = getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category="tv", site_name="M-Team"
    )

    assert (torrent_hash, added) == ("added-hash", True)
    reseed.service.instance.get_torrent_id_by_tag.assert_not_called()
    reseed.service.instance.set_torrent_category.assert_called_once_with(
        hash_string="added-hash", category="tv"
    )


def test_qb_falls_back_to_tag_when_ids_empty(reseed):
    """未开启自动分类时 qB 不返回标识，仍需按标签兜底。"""
    reseed.service.instance.add_torrent.return_value = (True, [])

    torrent_hash, added = getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    )

    assert (torrent_hash, added) == ("tag-hash", True)
    reseed.service.instance.get_torrent_id_by_tag.assert_called_once()


def test_qb_rejects_tuple_return_without_falsy_check(reseed):
    """(True, []) 与 (False, []) 都必须按添加结果本身判定。"""
    reseed.service.instance.add_torrent.return_value = (False, ["added-hash"])

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == (None, False)
    reseed.service.instance.get_torrent_id_by_tag.assert_not_called()


def test_qb_added_but_id_unknown_reports_added(reseed):
    """任务已进下载器只是取不到标识，返回 added=True 供上层区分。"""
    reseed.service.instance.add_torrent.return_value = (True, [])
    reseed.service.instance.get_torrent_id_by_tag.return_value = None

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == (None, True)


def test_random_tag_is_removed_after_add(reseed):
    """定位用的随机标签在拿到任务标识后摘除，并补删全局定义，避免标签栏残留孤立随机标签。"""
    getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    )

    tags = reseed.service.instance.add_torrent.call_args.kwargs["tag"]
    random_tag = [tag for tag in tags if tag != "辅种"]
    assert len(random_tag) == 1
    calls = reseed.service.instance.delete_torrents_tag.call_args_list
    assert [call.kwargs["ids"] for call in calls] == ["added-hash", None]
    assert all(call.kwargs["tag"] == random_tag[0] for call in calls)


def test_random_tag_is_removed_when_resolved_by_tag(reseed):
    """回退标签轮询拿到标识时同样摘除随机标签并补删全局定义。"""
    reseed.service.instance.add_torrent.return_value = (True, [])

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == ("tag-hash", True)
    calls = reseed.service.instance.delete_torrents_tag.call_args_list
    assert [call.kwargs["ids"] for call in calls] == ["tag-hash", None]


def test_random_tag_definition_is_dropped_when_id_unknown(reseed):
    """取不到标识时也要删全局定义：qB 删定义会连带把标签从任务上摘掉。"""
    reseed.service.instance.add_torrent.return_value = (True, [])
    reseed.service.instance.get_torrent_id_by_tag.return_value = None

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == (None, True)
    calls = reseed.service.instance.delete_torrents_tag.call_args_list
    assert [call.kwargs["ids"] for call in calls] == [None]
    reseed.service.instance.remove_torrents_tag.assert_not_called()


def test_random_tag_removal_failure_does_not_break_add(reseed):
    """摘标签失败只记调试日志，不影响辅种结果。"""
    reseed.service.instance.delete_torrents_tag.side_effect = RuntimeError("boom")

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == ("added-hash", True)


def test_host_without_remove_tag_api_still_works(reseed):
    """旧宿主没有 remove_torrents_tag 时跳过摘除，不抛异常。"""
    reseed.service.instance = Mock(
        spec=["add_torrent", "get_torrent_id_by_tag", "set_torrent_category"]
    )
    reseed.service.instance.add_torrent.return_value = (True, ["added-hash"])

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == ("added-hash", True)


def test_host_without_delete_api_falls_back_to_remove_tag(reseed):
    """宿主没有 delete_torrents_tag 时回退到仅从任务移除标签。"""
    reseed.service.instance = Mock(
        spec=["add_torrent", "get_torrent_id_by_tag", "set_torrent_category", "remove_torrents_tag"]
    )
    reseed.service.instance.add_torrent.return_value = (True, ["added-hash"])
    reseed.service.instance.remove_torrents_tag.return_value = True

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == ("added-hash", True)
    reseed.service.instance.remove_torrents_tag.assert_called_once()


def test_tag_cleanup_false_result_does_not_break_add(reseed):
    """删除返回 False 时只记警告，不影响辅种结果。"""
    reseed.service.instance.delete_torrents_tag.return_value = False

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == ("added-hash", True)


def test_tag_cleanup_falls_back_to_global_definition(reseed):
    """带任务标识删除失败时改为只删全局标签定义，避免标签栏残留随机串。"""
    reseed.service.instance.delete_torrents_tag.side_effect = [False, True]

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == ("added-hash", True)

    calls = reseed.service.instance.delete_torrents_tag.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["ids"] == "added-hash"
    assert calls[1].kwargs["ids"] is None


def test_tag_cleanup_falls_back_after_exception(reseed):
    """摘除抛异常时同样退化为只删全局标签定义。"""
    reseed.service.instance.delete_torrents_tag.side_effect = [RuntimeError("boom"), True]

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == ("added-hash", True)

    calls = reseed.service.instance.delete_torrents_tag.call_args_list
    assert len(calls) == 2
    assert calls[1].kwargs["ids"] is None


def test_tag_cleanup_gives_up_after_two_failures(reseed):
    """两次都失败时保持辅种结果不变，仅记一条警告。"""
    reseed.service.instance.delete_torrents_tag.return_value = False

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == ("added-hash", True)
    assert reseed.service.instance.delete_torrents_tag.call_count == 2


def test_temp_tag_definition_redrop_failure_is_ignored(reseed):
    """补删全局定义抛异常时不影响辅种结果，也不重复补删。"""
    reseed.service.instance.delete_torrents_tag.side_effect = [True, RuntimeError("boom")]

    assert getattr(reseed.plugin, DOWNLOAD)(
        service=reseed.service, content=b"torrent", save_path="/data",
        save_category=None, site_name="M-Team"
    ) == ("added-hash", True)
    assert reseed.service.instance.delete_torrents_tag.call_count == 2


# ------------------------------------------------------- 失败缓存只在真失败时写

def test_seed_failure_is_cached(reseed):
    """添加被下载器拒绝时按失败处理并写入缓存。"""
    reseed.service.instance.add_torrent.return_value = (False, [])

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    assert reseed.plugin.fail == 1
    assert reseed.seed["info_hash"] in reseed.plugin._error_caches


def test_seed_added_without_id_is_not_cached(reseed):
    """已添加但未取到标识不得写入失败缓存，否则该种永远进不了兜底链路。"""
    reseed.service.instance.add_torrent.return_value = (True, [])
    reseed.service.instance.get_torrent_id_by_tag.return_value = None

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    assert reseed.plugin.fail == 1
    assert reseed.plugin._error_caches == {}
    assert reseed.plugin._permanent_error_caches == {}
    assert reseed.plugin._success_caches == {}


# -------------------------------------------------------- 遗留辅种任务的认领兜底

def test_existing_seed_tagged_task_is_adopted_for_recheck(reseed):
    """下载器里已有的暂停辅种任务补入校验队列，避免停在未校验状态。"""
    torrent = {"hash": SEED_HASH, "tags": "辅种,M-Team", "state": "stalledDL"}
    reseed.service.instance.get_torrents.return_value = ([torrent], None)

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    assert reseed.plugin.exist == 1
    assert reseed.plugin._recheck_torrents["QB"] == [SEED_HASH]


def test_existing_task_without_seed_label_is_left_alone(reseed):
    """用户自行暂停的普通下载不属于辅种，不得被接管。"""
    torrent = {"hash": SEED_HASH, "tags": "电影", "state": "pausedDL"}
    reseed.service.instance.get_torrents.return_value = ([torrent], None)

    getattr(reseed.plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv")

    assert reseed.plugin._recheck_torrents.get("QB", []) == []


@pytest.mark.parametrize("labels, tags, skipverify", [
    ("已整理,辅种", "已整理,电影", False),
    ("已整理,辅种", "辅种", False),
    ("归档,保种", "归档", False),
    ("已整理,辅种", "已整理,辅种", True),
])
def test_adopt_respects_all_labels_and_manual_start(reseed, labels, tags, skipverify):
    """部分标签命中或跳检后要求手动开始时，后续轮询也不得校验或启动。"""
    plugin, service = reseed.plugin, reseed.service
    plugin._labelsafterseed = labels
    plugin._skipverify = skipverify
    plugin._auto_start = False
    plugin._auto_rechecked = set()
    torrent = {"hash": SEED_HASH, "tags": tags, "state": "stoppedDL", "progress": 0}
    service.instance.get_torrents.return_value = ([torrent], False)

    getattr(plugin, DOWNLOAD_TORRENT)(reseed.seed, service, "/data", "tv")
    plugin.check_recheck_service(service)
    torrent.update(state="stoppedUP", progress=1)
    plugin.check_recheck_service(service)

    service.instance.get_torrents.assert_called_once_with(ids=[SEED_HASH])
    service.instance.recheck_torrents.assert_not_called()
    service.instance.start_torrents.assert_not_called()


@pytest.mark.parametrize("skipverify, auto_start", [(False, False), (True, True)])
def test_adopt_accepts_all_labels_with_extra_site_tag(reseed, skipverify, auto_start):
    """标签顺序、空格和额外站点标签不影响正常补登。"""
    plugin, service = reseed.plugin, reseed.service
    plugin._labelsafterseed = "已整理, 辅种"
    plugin._skipverify = skipverify
    plugin._auto_start = auto_start
    torrent = {"hash": SEED_HASH, "tags": "辅种, 站点A, 已整理", "state": "stoppedDL"}
    service.instance.get_torrents.return_value = ([torrent], False)

    getattr(plugin, DOWNLOAD_TORRENT)(reseed.seed, service, "/data", "tv")

    assert plugin._recheck_torrents["QB"] == [SEED_HASH]


@pytest.mark.parametrize("tags, expected", [(["已整理"], []), ([" 辅种", "已整理"], [SEED_HASH])])
def test_transmission_adoption_ignores_qb_skipverify(reseed, tags, expected):
    """Transmission 同样要求完整标签，且不受仅限 qB 的跳检设置影响。"""
    plugin = reseed.plugin
    plugin._labelsafterseed = "已整理,辅种"
    plugin._skipverify = True
    plugin._auto_start = False
    service = SimpleNamespace(type="transmission", name="TR")
    torrent = SimpleNamespace(hashString=SEED_HASH, labels=tags, percent_done=0)

    getattr(plugin, ADOPT)(service, torrent)

    assert plugin._recheck_torrents.get("TR", []) == expected


def test_existing_seeding_task_is_not_adopted(reseed):
    """已在做种的种子无需校验，避免反复打断正常做种。"""
    torrent = {"hash": SEED_HASH, "tags": "辅种", "state": "pausedUP"}
    reseed.service.instance.get_torrents.return_value = ([torrent], None)

    getattr(reseed.plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv")

    assert reseed.plugin._recheck_torrents.get("QB", []) == []


def test_adopt_does_not_duplicate_queued_hash(reseed):
    """同一轮重复命中时不重复排队。"""
    torrent = {"hash": SEED_HASH, "tags": "辅种", "state": "stoppedDL"}
    reseed.service.instance.get_torrents.return_value = ([torrent], None)

    getattr(reseed.plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv")
    getattr(reseed.plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv")

    assert reseed.plugin._recheck_torrents["QB"] == [SEED_HASH]


# ------------------------------------------------------------------ 校验轮询自愈

def test_recheck_flag_is_reset_when_downloaders_unavailable(monkeypatch):
    """下载器不可用时必须复位运行标记，否则校验轮询永久停摆。"""
    plugin = _plugin()
    plugin._downloaders = ["QB"]
    plugin._recheck_torrents = {"QB": [SEED_HASH]}
    calls = []
    monkeypatch.setattr(IYUUAutoSeed, "service_infos",
                        property(lambda self: calls.append(1) or None))
    monkeypatch.setattr(IYUUAutoSeed, "auto_service_info", property(lambda self: None))

    plugin.check_recheck()
    assert plugin._is_recheck_running is False

    plugin.check_recheck()
    assert len(calls) == 2


def test_recheck_falls_back_when_auto_downloader_missing(monkeypatch):
    """主辅分离下载器不可用时回退检查全部下载器，校验队列不停摆。"""
    plugin = _plugin()
    plugin._auto_downloader = "QB2"
    plugin._recheck_torrents = {"QB2": [SEED_HASH]}
    fallback = SimpleNamespace(name="QB", type="qbittorrent", instance=Mock())
    checked = []
    monkeypatch.setattr(IYUUAutoSeed, "auto_service_info", property(lambda self: None))
    monkeypatch.setattr(IYUUAutoSeed, "service_infos",
                        property(lambda self: {"QB": fallback}))
    monkeypatch.setattr(plugin, "check_recheck_service", lambda service: checked.append(service.name))

    plugin.check_recheck()

    assert checked == ["QB"]
    assert plugin._is_recheck_running is False


# ------------------------------------------------------------------- 配置与站点

def test_invalid_size_config_does_not_break_init(monkeypatch):
    """体积配置填了非数字时按不限制处理，插件仍可初始化。"""
    plugin = _plugin()
    plugin.get_config = lambda plugin_id=None: None
    plugin.update_config = lambda config: None
    monkeypatch.setattr(iyuuautoseed, "SiteOper",
                        lambda: SimpleNamespace(list_order_by_pri=lambda: []))

    plugin.init_plugin({"enabled": False, "size": "20G", "sites": []})

    assert plugin._size == 0


def test_site_deleted_accepts_string_site_id():
    """自定义站点 ID 是非数字字符串时，取消勾选不应抛异常。"""
    plugin = _plugin()
    plugin._sites = ["10001", 6]
    plugin.get_config = lambda plugin_id=None: {"sites": ["10001", 6]}
    saved = {}
    plugin.update_config = lambda config: saved.update(config)

    plugin.site_deleted(SimpleNamespace(event_data={"site_id": "10001"}))

    assert plugin._sites == [6]
    assert saved["sites"] == [6]


# ---------------------------------------------------------- 取种失败按次数判定

@pytest.mark.parametrize("error_msg", [
    "下载种子出错，状态码：403",
    "种子数据有误，请确认链接是否正确",
])
def test_first_failure_is_retried_later(reseed, error_msg):
    """没有判失效证据的首轮失败只在本轮跳过，下一轮还会重试。"""
    reseed.torrent.download_torrent.return_value = (None, None, "", [], error_msg)

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    assert reseed.seed["info_hash"] in reseed.plugin._error_caches
    assert reseed.plugin._permanent_error_caches == {}
    assert reseed.plugin.cached == 1


def test_missing_torrent_is_deferred_with_ttl(reseed):
    """站点回 404 只记一次退避，首轮不判失效。"""
    reseed.plugin._site_healthy["m-team.io"] = True
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "下载种子出错，状态码：404"
    )

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    entry = reseed.plugin._permanent_error_caches[SEED_HASH]
    assert entry["tries"] == 1
    assert entry["max"] == 3 and entry["expire"] == 0.0
    assert reseed.plugin.dead == 0 and reseed.plugin.cached == 1


def test_probe_result_does_not_override_status_code(reseed):
    """探测只补充日志文案：404 的退避判定不被登录页文案改写。"""
    reseed.plugin._site_healthy["m-team.io"] = True
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "下载种子出错，状态码：404"
    )
    reseed.plugin._IYUUAutoSeed__probe_failure_reason = Mock(
        return_value="HTTP 404 text/html「请先登录」")

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    assert reseed.plugin._permanent_error_caches[SEED_HASH]["tries"] == 1
    assert reseed.plugin._site_down == set()


def test_rate_limit_sets_cooldown_instead_of_stopping_site(reseed):
    """取种接口限流只本轮跳过，不封整站，也不写跨轮失效缓存。"""
    reseed.plugin._site_healthy["m-team.io"] = True
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "站点限流：Request frequency limit, please try in 5 seconds."
    )

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    assert reseed.plugin._site_down == set()
    assert reseed.plugin.cached == 1
    assert SEED_HASH in reseed.plugin._error_caches
    assert reseed.plugin._permanent_error_caches == {}
    # 限流文案不带状态码，按宿主统一错误串走本轮跳过，不额外记冷却窗口
    assert reseed.plugin._site_cooldown == {}


def test_unhealthy_site_does_not_count_seed_failure(reseed):
    """站点连接测试明确失败时整站本轮停手，失败不记到种子上。"""
    reseed.plugin._site_healthy["m-team.io"] = False
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "下载种子出错，状态码：404"
    )

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False

    assert reseed.plugin._permanent_error_caches == {}
    # 本轮跳过会留单轮缓存，但没有跨轮次数
    assert SEED_HASH in reseed.plugin._error_caches
    assert "m-team.io" in reseed.plugin._site_down
    assert reseed.plugin.cached == 1 and reseed.plugin.dead == 0


def test_unknown_site_health_does_not_count_seed_failure(reseed):
    """站点连接测试拿不到结果时同样按不可用处理，不写次数。"""
    reseed.plugin._site_healthy["m-team.io"] = None
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "种子数据有误，请确认链接是否正确"
    )

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False

    assert reseed.plugin._permanent_error_caches == {}
    assert SEED_HASH in reseed.plugin._error_caches
    assert "m-team.io" in reseed.plugin._site_down
    assert reseed.plugin.cached == 1 and reseed.plugin.dead == 0


def test_quota_wording_with_rate_limit_prefix_skips_round(reseed):
    """宿主识别为限流的配额文案只本轮跳过，不计数也不判失效。"""
    reseed.plugin._site_healthy["m-team.io"] = True
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "站点限流：本站每小时下载数已达上限"
    )

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False

    assert reseed.plugin._permanent_error_caches == {}
    assert SEED_HASH in reseed.plugin._error_caches
    assert reseed.plugin.dead == 0


def test_quota_wording_does_not_stop_whole_site(reseed):
    """配额文案只影响该种子，同一站其它种子不受连带停站。"""
    reseed.plugin._site_healthy["m-team.io"] = True
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "站点限流：本站每小时下载数已达上限"
    )

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False

    assert reseed.plugin._site_down == set()
    assert reseed.plugin._permanent_error_caches == {}


def test_content_error_counts_toward_retry_limit():
    """内容错误页按次数计，未达上限前不判失效。"""
    plugin = _plugin()
    plugin._site_healthy["pt.example.cn"] = True
    plugin._IYUUAutoSeed__register_seed_failure(
        SEED_HASH, "示例站", "种子数据有误，请确认链接是否正确", "pt.example.cn")

    assert plugin._permanent_error_caches[SEED_HASH]["tries"] == 1
    assert plugin.dead == 0


def test_status_429_is_rate_limited_not_settled():
    """宿主只给状态码的 429 只本轮跳过，不写失效缓存。"""
    plugin = _plugin()
    plugin._site_healthy["pt.example.cn"] = True
    plugin._IYUUAutoSeed__register_seed_failure(
        SEED_HASH, "示例站", "下载种子出错，状态码：429", "pt.example.cn")

    assert SEED_HASH not in plugin._permanent_error_caches
    assert SEED_HASH in plugin._error_caches
    assert plugin._site_down == set()


def test_download_rejection_backs_off_without_dead():
    """站点以 200 文本页拒绝下载时不解读文案，按未知原因退避而非判死。"""
    plugin = _plugin()
    plugin._site_healthy["uhddolby.com"] = True
    plugin._IYUUAutoSeed__register_seed_failure(
        SEED_HASH, "高清杜比", "HTTP 200 text/html「Old Passkey no Support!」", "uhddolby.com")

    assert plugin._permanent_error_caches[SEED_HASH]["tries"] == 1
    assert plugin.dead == 0
    assert plugin._site_down == set()


def test_browser_block_is_not_marked_dead():
    """反爬拦截（Browser access is blocked）同样只停本轮，不写失效缓存。"""
    plugin = _plugin()
    plugin._site_healthy["uhddolby.com"] = True
    plugin._IYUUAutoSeed__register_seed_failure(
        SEED_HASH, "高清杜比", "下载种子出错，状态码：405 Browser access is blocked!", "uhddolby.com")

    assert plugin._permanent_error_caches[SEED_HASH]["tries"] == 1
    assert plugin.dead == 0


def test_permission_wording_is_not_marked_dead():
    """中文权限话术（没有权限下载）按未知原因退避，不直接判失效。"""
    plugin = _plugin()
    plugin._site_healthy["pt.example.cn"] = True
    plugin._IYUUAutoSeed__register_seed_failure(
        SEED_HASH, "示例站", "您没有权限下载此种子", "pt.example.cn")

    assert plugin._permanent_error_caches[SEED_HASH]["tries"] == 1
    assert plugin.dead == 0


def test_failure_without_evidence_backs_off_before_dead(reseed):
    """站点没成功过、种子也没明确消失时按次数退避，未达上限不判失效。"""
    reseed.plugin._site_healthy["m-team.io"] = True
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "HTTP 200 text/html「你没有该权限！」"
    )

    getattr(reseed.plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv")
    getattr(reseed.plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv")
    assert reseed.plugin._permanent_error_caches[reseed.seed["info_hash"]]["tries"] == 2
    assert reseed.plugin._permanent_error_caches[reseed.seed["info_hash"]]["max"] == 3
    assert reseed.plugin.dead == 0


@pytest.mark.parametrize("content,error_msg", [
    ("magnet:?xt=urn:btih:" + "a" * 40, "磁力链接"),
    ("magnet:?xt=urn:btih:" + "b" * 40, "获取到磁力链接"),
])
def test_magnet_is_not_submitted_to_downloader(reseed, content, error_msg):
    """宿主把磁力放在 content 位置返回时不得提交下载器，直接判失效。"""
    reseed.torrent.download_torrent.return_value = (None, content, "", [], error_msg)

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    reseed.service.instance.add_torrent.assert_not_called()
    assert reseed.seed["info_hash"] in reseed.plugin._permanent_error_caches
    assert reseed.plugin._error_caches == {}
    assert reseed.plugin.dead == 1


def test_success_clears_stale_gone_record(reseed):
    """补档后辅种成功的种子，旧的 TTL 条目与重试计数一并作废。"""
    reseed.plugin._permanent_error_caches = {
        SEED_HASH: {"expire": time.time() - 1, "tries": 3}
    }
    reseed.plugin._error_caches = {SEED_HASH: {"expire": time.time() + 60, "tries": 1}}

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is True
    assert SEED_HASH not in reseed.plugin._permanent_error_caches
    assert SEED_HASH not in reseed.plugin._error_caches
    assert reseed.plugin._success_caches[SEED_HASH] == {"expire": 0.0, "tries": 0}


def test_transient_cache_is_reset_for_next_round(reseed, monkeypatch):
    """上一轮的暂态失败不应固化成永久跳过，每轮开始时重清。"""
    plugin = reseed.plugin
    plugin._error_caches = {"last-round-hash": {"expire": 0.0, "tries": 0}}
    plugin._notify = False
    reseed.service.instance.get_completed_torrents.return_value = []
    monkeypatch.setattr(plugin.iyuu_helper, "reset_sites", lambda: None)
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__update_config", lambda: None)
    monkeypatch.setattr(type(plugin), "service_infos",
                        property(lambda self: {"QB": reseed.service}), raising=True)

    plugin.auto_seed()

    assert plugin._error_caches == {}


def test_seed_url_is_not_logged(reseed, monkeypatch):
    """种子链接带 passkey，成功与失败日志都不得原样输出，但失败原因要留下。"""
    recorder = Mock()
    monkeypatch.setattr(iyuuautoseed, "logger", recorder)
    reseed.request.return_value.post_res.return_value.json.return_value = {
        "data": "https://download.example/torrent?passkey=SECRET-TOKEN"
    }
    # 成功路径：拿到与目标 hash 一致的种子内容
    reseed.torrent.download_torrent.return_value = (
        None, TORRENT_CONTENT, "folder", ["file.mkv"], ""
    )
    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is True
    # 失败路径：403 属暂态
    reseed.torrent.download_torrent.return_value = (
        None, None, "", [], "下载种子出错，状态码：403"
    )
    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False

    joined = "\n".join(str(call.args[0]) for call in recorder.method_calls if call.args)
    # 凭证链接确实进了流程，否则上面两条断言是空断言
    assert "SECRET-TOKEN" in reseed.torrent.download_torrent.call_args.kwargs["url"]
    assert "SECRET-TOKEN" not in joined
    assert "download.example" not in joined
    assert "状态码：403" in joined


def test_missing_torrent_url_skips_only_that_seed(reseed):
    """单个种子拿不到取种链接只按它自己记一次退避，不停整站。"""
    plugin = reseed.plugin
    plugin.skipped = 0
    plugin._site_healthy["m-team.io"] = True
    plugin._enclosure_error = "key無效"
    plugin._IYUUAutoSeed__get_download_url = Mock(return_value=(None, False))

    assert getattr(plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    assert plugin._permanent_error_caches[SEED_HASH]["tries"] == 1
    assert plugin.dead == 0
    assert plugin._site_down == set()


def test_missing_torrent_url_with_bad_credential_stops_site(reseed):
    """缺令牌或用错 apikey 时重试无法自愈，本轮直接停站并提示检查配置。"""
    plugin = reseed.plugin
    plugin.skipped = 0
    plugin.fail = 0
    plugin._enclosure_error = "站点的apikey未配置"
    plugin._enclosure_credential = True
    plugin._IYUUAutoSeed__get_download_url = Mock(return_value=(None, False))

    assert getattr(plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    assert plugin._site_down
    assert plugin._credential_sites
    assert plugin.skipped == 1
    assert plugin.fail == 0


def test_downloader_rejection_records_which_downloader(reseed):
    """下载器拒收任务时记一次失败，原因写明是哪台下载器拒绝的。"""
    reseed.service.instance.add_torrent.return_value = (False, [])

    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv"
    ) is False
    assert reseed.seed["info_hash"] in reseed.plugin._error_caches
    assert "QB 拒绝添加任务" in reseed.plugin._failure_reasons


def test_detail_only_text_keeps_original_reason():
    """探测页文案单独传入时，原始原因仍参与判定，内容错误页不会被误判失效。"""
    plugin = _plugin()
    for _ in range(6):
        plugin._IYUUAutoSeed__register_seed_failure(
            SEED_HASH, "示例站", "种子数据有误，请确认链接是否正确", "pt.example.cn",
            detail="HTTP 200 text/html「您还没有登录，请重新登录」")

    assert plugin.dead == 0
    assert plugin._permanent_error_caches == {}


def test_site_side_login_page_keeps_real_chain_retryable(reseed):
    """真实取种链路上整站被登录页拦住时，这批种子各自只记一次，不直接判失效。"""
    reseed.plugin._site_healthy["m-team.io"] = True
    reseed.torrent.download_torrent.return_value = (
        None, None, None, None, "HTTP 200 text/html「您还没有登录，请重新登录」"
    )

    for index in range(5):
        reseed.seed["info_hash"] = f"{index:040x}"
        assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(
            reseed.seed, reseed.service, "/data", "tv"
        ) is False

    assert len(reseed.plugin._permanent_error_caches) == 5
    assert all(entry["tries"] == 1 for entry in reseed.plugin._permanent_error_caches.values())
    assert reseed.plugin.dead == 0 and reseed.plugin.cached == 5


# ------------------------------------------------------- 每轮重复劳动的护栏

_OTHER_INFO = b"d" + _bstr(b"length") + b"i1e" + _bstr(b"name") + _bstr(b"other.iso") + b"e"
OTHER_HASH = hashlib.sha1(_OTHER_INFO).hexdigest()
OTHER_CONTENT = b"d" + _bstr(b"info") + _OTHER_INFO + b"e"


class _FakeTorrent(dict):
    """按 qBittorrent 的返回形态模拟：既能属性访问也能 get()。"""

    def __getattr__(self, item):
        try:
            return self[item]
        except KeyError:
            raise AttributeError(item)


def _completed(hash_str, **kwargs):
    torrent = {"hash": hash_str, "name": "示例种子", "save_path": "/media/tv",
               "tags": "", "category": "", "state": "stalledUP",
               "total_size": 1000, "completed": 1000, "progress": 1, "availability": 0}
    torrent.update(kwargs)
    return _FakeTorrent(torrent)


def _entered_hashes(plugin, service, torrents, monkeypatch):
    """跑一遍 auto_seed 的下载器遍历，返回真正进入取种流程的种子。"""
    entered = []
    plugin._hash_names = {}
    plugin._notify = False
    service.instance.get_completed_torrents.return_value = torrents
    monkeypatch.setattr(
        plugin, "_IYUUAutoSeed__seed_torrents",
        lambda hash_strs, service, completed_hashes_downloader, **_kwargs:
        entered.extend(item["hash"] for item in hash_strs))
    monkeypatch.setattr(plugin.iyuu_helper, "reset_sites", lambda: None)
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__update_config", lambda: None)
    monkeypatch.setattr(type(plugin), "service_infos",
                        property(lambda self: {"QB": service}), raising=True)

    plugin.auto_seed()
    return entered


def test_dead_swarm_torrent_is_not_treated_as_incomplete(reseed, monkeypatch):
    """站点上没人有数据（availability=0）但本地已下完的任务，不能当成下载不完整永久排除辅种。"""
    assert _entered_hashes(reseed.plugin, reseed.service,
                           [_completed(SEED_HASH)], monkeypatch) == [SEED_HASH]


def test_seed_batches_are_split_by_50(reseed, monkeypatch):
    """单批 50 个种子，避免大批次在接口高峰期拖过读超时。"""
    plugin = reseed.plugin
    plugin._hash_names = {}
    plugin._notify = False
    service = reseed.service
    torrents = [_completed(hashlib.sha1(f"seed-{i}".encode()).hexdigest()) for i in range(120)]
    batches = []
    service.instance.get_completed_torrents.return_value = torrents
    monkeypatch.setattr(
        plugin, "_IYUUAutoSeed__seed_torrents",
        lambda hash_strs, service, completed_hashes_downloader, **_kwargs:
        batches.append(len(hash_strs)))
    monkeypatch.setattr(plugin.iyuu_helper, "reset_sites", lambda: None)
    monkeypatch.setattr(plugin, "_IYUUAutoSeed__update_config", lambda: None)
    monkeypatch.setattr(type(plugin), "service_infos",
                        property(lambda self: {"QB": service}), raising=True)

    plugin.auto_seed()
    assert batches == [50, 50, 20]


def test_incomplete_torrent_is_still_skipped(reseed, monkeypatch):
    """只勾选部分文件的任务照旧排除：qB 的 completed 只算勾选字节，total_size 是全部文件。"""
    assert _entered_hashes(reseed.plugin, reseed.service,
                           [_completed(SEED_HASH, completed=999)], monkeypatch) == []


@pytest.mark.parametrize("repacked", [False, True], ids=["target", "site"])
@pytest.mark.parametrize("failure", [
    ([], True), (None, False), ([{"hash": SEED_HASH}], True), TimeoutError(), None,
], ids=["error", "no-list", "partial", "timeout", "no-response"])
def test_duplicate_query_failure_skips_only_this_attempt(reseed, repacked, failure):
    """两次查重都须区分查询失败和查无任务，失败不写缓存也不归责站点。"""
    plugin, service = reseed.plugin, reseed.service
    client = service.instance
    if repacked:
        reseed.torrent.download_torrent.return_value = (None, OTHER_CONTENT, "", [], "")
    # 站点重打包的候选先按目标 hash 查重，取种后再查实际 hash。
    client.get_torrents.side_effect = [([], False), failure] if repacked else [failure]
    assert getattr(plugin, DOWNLOAD_TORRENT)(reseed.seed, service, "/data", "tv") is False
    client.get_torrents.assert_called_with(ids=[OTHER_HASH if repacked else SEED_HASH])
    client.add_torrent.assert_not_called()
    assert reseed.torrent.download_torrent.call_count == int(repacked)
    assert plugin._skip_reasons == {"下载器查重失败": 1}
    assert not plugin._success_caches and not plugin._error_caches and not plugin._permanent_error_caches
    assert not plugin._site_fail_streak and not plugin._recheck_torrents
    assert plugin.fail == plugin.exist == 0
    if not repacked:
        assert not plugin._site_round_counts
        reseed.request.return_value.post_res.assert_not_called()

    client.get_torrents.side_effect = None
    client.get_torrents.return_value = ([], False)
    assert getattr(plugin, DOWNLOAD_TORRENT)(reseed.seed, service, "/data", "tv") is True
    client.add_torrent.assert_called_once()


@pytest.mark.parametrize("result", [[], (UserList(), False)])
def test_duplicate_lookup_accepts_list_responses(reseed, result):
    """兼容旧版列表返回值和 qB 客户端使用的 UserList。"""
    reseed.service.instance.get_torrents.return_value = result
    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv") is True


def test_missing_target_hash_never_queries_downloader_or_site(reseed):
    """缺少目标哈希时，在查询下载器和申请下载地址前退出。"""
    reseed.seed.pop("info_hash")
    assert getattr(reseed.plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv") is False
    reseed.service.instance.get_torrents.assert_not_called()
    reseed.request.return_value.post_res.assert_not_called()
    reseed.service.instance.add_torrent.assert_not_called()


def test_site_hash_already_in_downloader_caches_target(reseed):
    """站方重打包后站点 hash 与目标不同且已在下载器：记下目标 hash，下一轮不再重复取种。"""
    plugin = reseed.plugin

    def _lookup(ids=None, **_kwargs):
        return ([{"hash": ids[0]}] if ids and ids[0] == OTHER_HASH else []), None

    reseed.service.instance.get_torrents.side_effect = _lookup
    reseed.torrent.download_torrent.return_value = (None, OTHER_CONTENT, "", [], "")

    assert getattr(plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv") is False
    assert plugin.exist == 1
    assert plugin._success_caches[SEED_HASH] == {"expire": 0.0, "tries": 0}
    assert plugin._IYUUAutoSeed__cache_hit(plugin._success_caches, SEED_HASH) is True
    reseed.service.instance.add_torrent.assert_not_called()


def test_site_hash_missing_from_downloader_is_still_added(reseed):
    """站点种子不在下载器时仍按站点种子提交，不能被新缓存误挡。"""
    plugin = reseed.plugin

    reseed.service.instance.get_torrents.return_value = ([], None)
    reseed.torrent.download_torrent.return_value = (None, OTHER_CONTENT, "", [], "")

    assert getattr(plugin, DOWNLOAD_TORRENT)(reseed.seed, reseed.service, "/data", "tv") is True
    assert plugin.exist == 0
    assert plugin._success_caches[SEED_HASH] == {"expire": 0.0, "tries": 0}


@pytest.mark.parametrize("files, allowed", [
    ([{"name": "Show/01.mp4", "size": 2}], False),
    ([{"name": "Other/01.mp4", "size": 1}], False),
    (None, False),
    ([{"name": "Show/01.mp4", "size": 1}, {"name": "Show/02.mp4", "size": 2}], True),
])
def test_reuse_checks_episode_against_source_pack(reseed, files, allowed):
    """同路径不同长度不能写入整季目录；匹配的子集仍暂停添加并校验。"""
    plugin, qb = reseed.plugin, reseed.service.instance
    info = b"d5:filesld6:lengthi1e4:pathl6:01.mp4eee4:name4:Showe"
    reseed.seed["info_hash"] = hashlib.sha1(info).hexdigest()
    reseed.torrent.download_torrent.return_value = (None, b"d4:info" + info + b"e", None, None, None)
    qb.get_files.return_value = files
    plugin.iyuu_helper.get_seed_info = Mock(return_value=(
        {"source": {"torrent": [reseed.seed]}}, "", 0))
    plugin._IYUUAutoSeed__precheck_sites = Mock()
    plugin._IYUUAutoSeed__save_history = Mock()
    plugin._IYUUAutoSeed__seed_torrents(
        [{"hash": "source", "save_path": "/data", "category": "tv"}], reseed.service, set())
    if allowed:
        assert qb.add_torrent.call_args.kwargs["is_paused"] is True
        qb.recheck_torrents.assert_called_once_with(ids=["added-hash"])
    else:
        qb.add_torrent.assert_not_called()
        qb.recheck_torrents.assert_not_called()
        plugin._IYUUAutoSeed__save_history.assert_not_called()
        assert not plugin._permanent_error_caches
    qb.get_files.assert_called_once_with("source")


def test_repacked_candidate_checked_before_add(reseed):
    """目标 hash 不同的站点重打包种子也要检查实际文件。"""
    reseed.seed["info_hash"] = "a" * 40
    result = getattr(reseed.plugin, DOWNLOAD_TORRENT)(
        reseed.seed, reseed.service, "/data", "tv", source_files={"test.iso": 2})
    assert result is False
    reseed.service.instance.add_torrent.assert_not_called()
    assert reseed.plugin._skip_reasons["辅种文件清单不匹配"] == 1


def test_reuse_disabled_does_not_query_source_files(reseed):
    plugin, qb = reseed.plugin, reseed.service.instance
    plugin._reuse_save_path = False
    plugin.iyuu_helper.get_seed_info = Mock(return_value=(
        {"source": {"torrent": [reseed.seed]}}, "", 0))
    plugin._IYUUAutoSeed__precheck_sites = Mock()
    plugin._IYUUAutoSeed__save_history = Mock()
    plugin._IYUUAutoSeed__seed_torrents(
        [{"hash": "source", "save_path": "/data", "category": "tv"}], reseed.service, set())
    qb.get_files.assert_not_called()
    qb.add_torrent.assert_called_once()
