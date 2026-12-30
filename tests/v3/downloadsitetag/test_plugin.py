"""DownloadSiteTag V3 的宿主边界、业务路径和生命周期测试。"""

from __future__ import annotations

import ast
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, call, patch

from app.plugins.downloadsitetag import DownloadSiteTag, _DownloadHistoryView
from app.schemas.types import MediaSource


ROOT = Path(__file__).parents[3]
PLUGIN_SOURCE = ROOT / "plugins.v3" / "downloadsitetag" / "__init__.py"


def _make_plugin() -> DownloadSiteTag:
    """构造不触发宿主插件管理器的最小实例。"""
    plugin = object.__new__(DownloadSiteTag)
    plugin._enabled = True
    plugin._enabled_tag = True
    plugin._enabled_media_tag = False
    plugin._enabled_media_recognize = False
    plugin._enabled_category = False
    plugin._enabled_del_tags = False
    plugin._category_movie = "电影"
    plugin._category_tv = "电视"
    plugin._category_anime = "动漫"
    plugin._downloaders = ["qb"]
    plugin._site_prefix = ""
    plugin._site_tag_aliases = {}
    plugin._media_prefix = ""
    plugin._tracker_mappings = {}
    plugin._event = threading.Event()
    plugin._scheduler = None
    return plugin


def _make_service(downloader: MagicMock) -> SimpleNamespace:
    """构造 DownloadSiteTag 使用的最小下载器服务描述。"""
    return SimpleNamespace(name="qb", type="qbittorrent", instance=downloader)


def test_v3_metadata_and_host_floor_are_declared() -> None:
    """V3 版本、索引和最低宿主版本必须保持一致。"""
    package = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"))
    legacy_package = json.loads((ROOT / "package.v2.json").read_text(encoding="utf-8"))
    metadata = package["DownloadSiteTag"]

    assert DownloadSiteTag.plugin_version == "3.4.0"
    assert metadata["version"] == DownloadSiteTag.plugin_version
    assert metadata["system_version"] == ">=3.0.0"
    assert metadata["history"]["v3.4.0"]
    assert metadata["history"]["v3.2.0"]
    assert legacy_package["DownloadSiteTag"]["v3"] is False


def test_v3_uses_oper_without_importing_or_constructing_host_orm_model() -> None:
    """插件只依赖公开 Oper 查询，不能把宿主 ORM 模型带入插件逻辑。"""
    tree = ast.parse(PLUGIN_SOURCE.read_text(encoding="utf-8"))

    assert not any(
        isinstance(node, ast.ImportFrom)
        and node.module
        and node.module.startswith("app.db.models")
        for node in ast.walk(tree)
    )
    assert "from app.db.oper.downloadhistory import DownloadHistoryOper" in PLUGIN_SOURCE.read_text(
        encoding="utf-8"
    )


def test_history_view_normalizes_media_identity_and_is_detached_from_record() -> None:
    """媒体来源和 ID 必须成对规范化，推导站点标签不得回写宿主记录。"""
    record = SimpleNamespace(
        torrent_site="站点",
        media_id=" 123 ",
        media_source="tmdb",
        type="电视剧",
        title="示例剧",
    )

    view = _DownloadHistoryView.from_record(record)
    view.torrent_site = "推导站点"

    assert view.media_source == MediaSource.TMDB
    assert view.media_id == "123"
    assert record.torrent_site == "站点"

    invalid = _DownloadHistoryView.from_record(
        SimpleNamespace(
            torrent_site=None,
            media_id="0",
            media_source="themoviedb",
            type="电视剧",
            title="示例剧",
        )
    )
    assert invalid.media_source is None
    assert invalid.media_id is None


def test_complemented_history_projects_oper_record_before_tagging() -> None:
    """补全历史时应通过 Oper 读取并使用插件侧视图生成站点标签。"""
    plugin = _make_plugin()
    downloader = MagicMock()
    torrent = {
        "hash": "abc",
        "size": 100,
        "name": "示例种子",
        "added_on": 1,
        "tags": "",
        "category": "",
        "trackers": [],
    }
    downloader.get_torrents.return_value = ([torrent], None)
    service = _make_service(downloader)
    record = SimpleNamespace(
        torrent_site="站点",
        media_id="123",
        media_source="themoviedb",
        type="电视剧",
        title="示例剧",
    )
    plugin._set_torrent_info = MagicMock()

    with patch.object(
        type(plugin),
        "service_infos",
        new_callable=PropertyMock,
        return_value={"qb": service},
    ), patch("app.plugins.downloadsitetag.SitesHelper") as sites_helper, patch(
        "app.plugins.downloadsitetag.DownloadHistoryOper"
    ) as history_oper:
        sites_helper.return_value.get_indexers.return_value = []
        history_oper.return_value.get_by_hash.return_value = record
        plugin._complemented_history()

    history_oper.return_value.get_by_hash.assert_called_once_with("abc")
    plugin._set_torrent_info.assert_called_once()
    assert plugin._set_torrent_info.call_args.kwargs["_tags"] == ["站点"]
    assert record.torrent_site == "站点"


def test_complemented_history_only_queries_tmdb_for_tmdb_identity() -> None:
    """非 TMDB 媒体身份不能被误传给 TMDB 分类查询。"""
    plugin = _make_plugin()
    plugin._enabled_category = True
    downloader = MagicMock()
    torrent = {
        "hash": "abc",
        "size": 100,
        "name": "示例种子",
        "added_on": 1,
        "tags": "",
        "category": "",
        "trackers": [],
    }
    downloader.get_torrents.return_value = ([torrent], None)
    service = _make_service(downloader)
    record = SimpleNamespace(
        torrent_site="站点",
        media_id="123",
        media_source="douban",
        type="电视剧",
        title="示例剧",
    )
    plugin.chain = MagicMock()
    plugin._set_torrent_info = MagicMock()

    with patch.object(
        type(plugin),
        "service_infos",
        new_callable=PropertyMock,
        return_value={"qb": service},
    ), patch("app.plugins.downloadsitetag.SitesHelper") as sites_helper, patch(
        "app.plugins.downloadsitetag.DownloadHistoryOper"
    ) as history_oper:
        sites_helper.return_value.get_indexers.return_value = []
        history_oper.return_value.get_by_hash.return_value = record
        plugin._complemented_history()

    plugin.chain.tmdb_info.assert_not_called()
    assert plugin._set_torrent_info.call_args.kwargs["_cat"] == "电视"


def test_download_added_routes_event_to_declared_downloader() -> None:
    """下载事件必须使用事件声明的下载器，而不是宿主默认下载器。"""
    plugin = _make_plugin()
    downloader = MagicMock()
    service = _make_service(downloader)
    plugin._set_torrent_info = MagicMock()
    context = SimpleNamespace(
        torrent_info=SimpleNamespace(site_name="站点"),
        media_info=SimpleNamespace(type=None, title=None, genre_ids=None),
    )
    event = SimpleNamespace(event_data={"downloader": "qb", "context": context, "hash": "abc"})

    with patch.object(
        type(plugin),
        "service_infos",
        new_callable=PropertyMock,
        return_value={"qb": service},
    ):
        plugin.download_added(event)

    plugin._set_torrent_info.assert_called_once()
    assert plugin._set_torrent_info.call_args.kwargs["service"] is service
    assert plugin._set_torrent_info.call_args.kwargs["_hash"] == "abc"


def test_qb_category_fallback_keeps_host_call_order() -> None:
    """qBittorrent 分类失败时应先创建分类，再重试当前种子。"""
    plugin = _make_plugin()
    downloader = MagicMock()
    downloader.qbc = MagicMock()
    torrent = MagicMock()
    torrent.setCategory.side_effect = [RuntimeError("category missing"), None]
    service = _make_service(downloader)

    plugin._set_torrent_info(
        service=service,
        _hash="abc",
        _torrent=torrent,
        _tags=["站点"],
        _cat="电视",
        _tags_to_remove=["旧标签"],
    )

    downloader.remove_torrents_tag.assert_called_once_with(ids="abc", tag=["旧标签"])
    downloader.set_torrents_tag.assert_called_once_with(ids="abc", tags=["站点"])
    downloader.qbc.torrents_createCategory.assert_called_once_with(name="电视")
    assert torrent.setCategory.call_args_list == [call(category="电视"), call(category="电视")]


def test_fixed_hour_service_keeps_unused_tag_cleanup_task() -> None:
    """固定小时补全任务不能丢弃已启用的标签清理公共服务。"""
    plugin = _make_plugin()
    plugin._interval = "固定间隔"
    plugin._interval_unit = "小时"
    plugin._interval_time = 2
    plugin._enabled_del_tags = True

    tasks = plugin.get_service()

    assert [task["id"] for task in tasks] == ["DeleteUnusedTags", "DownloadSiteTag"]
    assert tasks[1]["kwargs"] == {"hours": 2}


def test_config_number_parser_handles_missing_values() -> None:
    """缺失或非法的间隔配置应回退到默认值。"""
    assert DownloadSiteTag.str_to_number(None, 6) == 6
    assert DownloadSiteTag.str_to_number("invalid", 6) == 6
    assert DownloadSiteTag.str_to_number("8", 6) == 8


def test_stop_service_is_idempotent_and_shuts_down_scheduler() -> None:
    """插件停止时应移除任务并释放调度器，重复停止不应失败。"""
    plugin = _make_plugin()
    scheduler = MagicMock()
    scheduler.running = True
    plugin._scheduler = scheduler

    plugin.stop_service()
    plugin.stop_service()

    scheduler.remove_all_jobs.assert_called_once_with()
    scheduler.shutdown.assert_called_once_with()
    assert plugin._scheduler is None


def _make_recognize_plugin(cache: dict | None = None) -> DownloadSiteTag:
    """构造开启剧名识别兜底的最小插件实例。"""
    plugin = _make_plugin()
    plugin._enabled_media_tag = True
    plugin._enabled_media_recognize = True
    plugin.chain = MagicMock()
    plugin.get_data = MagicMock(return_value=cache if cache is not None else {})
    plugin.save_data = MagicMock()
    return plugin


def _make_recognize_torrent() -> dict:
    """已打站点标签但无下载历史的种子，识别兜底的目标形态。"""
    return {
        "hash": "nohist",
        "size": 200,
        "name": "小气鬼.The.Thrifty.Angel.2026.2160p.WEB-DL",
        "added_on": 2,
        "tags": "站点",
        "category": "",
        "trackers": [],
    }


def _run_complemented_history(plugin: DownloadSiteTag, torrent: dict) -> None:
    """在屏蔽宿主服务与识别解析的条件下执行一次补全任务。"""
    downloader = MagicMock()
    downloader.get_torrents.return_value = ([torrent], None)
    service = _make_service(downloader)
    plugin._set_torrent_info = MagicMock()

    with patch.object(
        type(plugin),
        "service_infos",
        new_callable=PropertyMock,
        return_value={"qb": service},
    ), patch("app.plugins.downloadsitetag.SitesHelper") as sites_helper, patch(
        "app.plugins.downloadsitetag.DownloadHistoryOper"
    ) as history_oper, patch("app.plugins.downloadsitetag.MetaInfo") as meta_cls:
        sites_helper.return_value.get_indexers.return_value = [{"name": "站点"}]
        history_oper.return_value.get_by_hash.return_value = None
        meta_cls.return_value = SimpleNamespace(name="小气鬼", year=None, type=None)
        plugin._complemented_history()


def test_recognize_fallback_tags_torrent_without_history() -> None:
    """无下载历史的种子应通过资源名识别剧名并打标签。"""
    plugin = _make_recognize_plugin()
    plugin.chain.recognize_media.return_value = SimpleNamespace(title="小气鬼")

    _run_complemented_history(plugin, _make_recognize_torrent())

    plugin.chain.recognize_media.assert_called_once()
    assert plugin._set_torrent_info.call_args.kwargs["_tags"] == ["小气鬼"]
    plugin.save_data.assert_called_once_with('MediaTitleCacheV2', {'["小气鬼", "", ""]': {"title": "小气鬼", "names": []}})


def test_recognize_fallback_is_disabled_without_switch() -> None:
    """识别开关关闭时不得触发识别，也不产生剧名标签。"""
    plugin = _make_recognize_plugin()
    plugin._enabled_media_recognize = False

    _run_complemented_history(plugin, _make_recognize_torrent())

    plugin.chain.recognize_media.assert_not_called()
    plugin._set_torrent_info.assert_not_called()


def test_recognize_fallback_skipped_when_history_has_title() -> None:
    """历史已有标题的种子走原路径，不触发识别。"""
    plugin = _make_recognize_plugin()

    torrent = _make_recognize_torrent()
    downloader = MagicMock()
    downloader.get_torrents.return_value = ([torrent], None)
    service = _make_service(downloader)
    plugin._set_torrent_info = MagicMock()

    with patch.object(
        type(plugin),
        "service_infos",
        new_callable=PropertyMock,
        return_value={"qb": service},
    ), patch("app.plugins.downloadsitetag.SitesHelper") as sites_helper, patch(
        "app.plugins.downloadsitetag.DownloadHistoryOper"
    ) as history_oper, patch("app.plugins.downloadsitetag.MetaInfo") as meta_cls:
        sites_helper.return_value.get_indexers.return_value = [{"name": "站点"}]
        history_oper.return_value.get_by_hash.return_value = SimpleNamespace(
            torrent_site="站点",
            media_id="123",
            media_source="themoviedb",
            type="电视剧",
            title="历史剧名",
        )
        plugin._complemented_history()

    plugin.chain.recognize_media.assert_not_called()
    # 种子已有站点标签时原逻辑不会重复添加, 只断言剧名标签来自历史标题
    assert plugin._set_torrent_info.call_args.kwargs["_tags"] == ["历史剧名"]


def test_recognize_fallback_uses_cached_title_without_api_call() -> None:
    """缓存命中的解析名不再调用识别接口。"""
    plugin = _make_recognize_plugin(cache={'["小气鬼", "", ""]': {"title": "缓存剧名", "names": []}})

    _run_complemented_history(plugin, _make_recognize_torrent())

    plugin.chain.recognize_media.assert_not_called()
    assert plugin._set_torrent_info.call_args.kwargs["_tags"] == ["缓存剧名"]


def test_recognize_fallback_caches_failure_and_skips_tagging() -> None:
    """识别失败应缓存空结果，且不打剧名标签。"""
    plugin = _make_recognize_plugin()
    plugin.chain.recognize_media.return_value = None

    _run_complemented_history(plugin, _make_recognize_torrent())

    plugin.chain.recognize_media.assert_called_once()
    plugin.save_data.assert_called_once_with('MediaTitleCacheV2', {'["小气鬼", "", ""]': {}})
    plugin._set_torrent_info.assert_not_called()


def test_recognize_fallback_reuses_existing_alias_tag() -> None:
    """种子已有该媒体别名标签时应沿用既有标签，不新增其它语言的重复标签。"""
    plugin = _make_recognize_plugin()
    plugin.chain.recognize_media.return_value = SimpleNamespace(
        title="外语标题", names=["外语标题", "既有剧名"]
    )
    torrent = _make_recognize_torrent()
    torrent["tags"] = "站点,既有剧名"

    _run_complemented_history(plugin, torrent)

    plugin.chain.recognize_media.assert_called_once()
    # 沿用的既有标签已在种子上, 差集后无标签可写, 缓存记录解析后的标签值
    plugin._set_torrent_info.assert_not_called()
    plugin.save_data.assert_called_once_with('MediaTitleCacheV2', {'["小气鬼", "", ""]': {"title": "外语标题", "names": ["外语标题", "既有剧名"]}})


def test_recognize_fallback_adds_new_title_when_no_alias_matched() -> None:
    """种子标签与识别媒体别名无交集时正常新增识别标题。"""
    plugin = _make_recognize_plugin()
    plugin.chain.recognize_media.return_value = SimpleNamespace(
        title="新剧名", names=["新剧名", "别名"]
    )

    _run_complemented_history(plugin, _make_recognize_torrent())

    plugin.chain.recognize_media.assert_called_once()
    assert plugin._set_torrent_info.call_args.kwargs["_tags"] == ["新剧名"]
    plugin.save_data.assert_called_once_with('MediaTitleCacheV2', {'["小气鬼", "", ""]': {"title": "新剧名", "names": ["新剧名", "别名"]}})


def test_recognition_cache_separates_year_and_keeps_aliases_per_torrent() -> None:
    """同名不同年份分别识别，缓存命中仍可沿用每颗种子的既有别名。"""
    plugin = _make_recognize_plugin()
    cache = {}
    plugin.get_data.side_effect = lambda key: cache
    plugin.save_data.side_effect = lambda key, value: cache.update(value)
    plugin.chain.recognize_media.side_effect = [
        SimpleNamespace(title="新版", names=["New", "新版"]),
        SimpleNamespace(title="旧版", names=["Old", "旧版"]),
    ]
    with patch("app.plugins.downloadsitetag.MetaInfo") as meta_cls:
        meta_cls.return_value = SimpleNamespace(name="Example", year="2026", type=None)
        assert plugin._recognize_media_title("new release", ["New"]) == "New"
        assert plugin._recognize_media_title("new release", ["新版"]) == "新版"
        meta_cls.return_value = SimpleNamespace(name="Example", year="1999", type=None)
        assert plugin._recognize_media_title("old release") == "旧版"
    assert plugin.chain.recognize_media.call_count == 2


def test_recognition_exception_is_retried_without_poisoning_cache() -> None:
    """暂时性识别异常不写入永久空缓存。"""
    plugin = _make_recognize_plugin()
    plugin.chain.recognize_media.side_effect = [RuntimeError("offline"), SimpleNamespace(title="恢复后标题", names=[])]
    with patch("app.plugins.downloadsitetag.MetaInfo", return_value=SimpleNamespace(name="Example", year="2026", type=None)):
        assert plugin._recognize_media_title("release") is None
        plugin.save_data.assert_not_called()
        assert plugin._recognize_media_title("release") == "恢复后标题"


def test_site_tag_alias_parser_and_prefix() -> None:
    """仅替换完整站点名，忽略空值、注释及非法别名，并保留前缀。"""
    plugin = _make_plugin()
    plugin._site_tag_aliases = plugin._parse_site_tag_aliases(
        "# comment\n 馒头 -> MT \n 观众 -> AUD\n无效\n空 -> \n站点 -> A,B\n"
    )
    assert plugin._site_tag_aliases == {"馒头": "MT", "观众": "AUD"}
    assert plugin._generate_site_tag("馒头") == "MT"
    assert plugin._generate_site_tag("站点") == "站点"
    assert plugin._generate_site_tag(None) == ""
    plugin._site_prefix = "PT-"
    assert plugin._generate_site_tag("馒头") == "PT-MT"
    assert plugin._generate_site_tag("站点") == "PT-站点"


def test_download_added_uses_site_tag_alias() -> None:
    """下载事件写入别名，而不是改写宿主站点名。"""
    plugin = _make_plugin()
    plugin._site_tag_aliases = {"馒头": "MT"}
    plugin._set_torrent_info = MagicMock()
    context = SimpleNamespace(
        torrent_info=SimpleNamespace(site_name="馒头"),
        media_info=SimpleNamespace(type=None, title=None, genre_ids=None),
    )
    event = SimpleNamespace(event_data={"downloader": "qb", "context": context, "hash": "abc"})
    with patch.object(type(plugin), "service_infos", new_callable=PropertyMock,
                      return_value={"qb": _make_service(MagicMock())}):
        plugin.download_added(event)
    assert plugin._set_torrent_info.call_args.kwargs["_tags"] == ["MT"]
    assert context.torrent_info.site_name == "馒头"


def test_complemented_history_updates_original_site_tag_only() -> None:
    """补全已知站点旧标签，保留第三方插件标签；别名存在时不重复写入。"""
    plugin = _make_plugin()
    plugin._site_tag_aliases = {"馒头": "MT"}
    plugin._site_prefix = "PT-"
    downloader = MagicMock()
    torrent = {"hash": "abc", "size": 100, "name": "example", "added_on": 1,
               "tags": "PT-馒头,刷流-馒头", "category": "", "trackers": []}
    downloader.get_torrents.return_value = ([torrent], None)
    record = SimpleNamespace(torrent_site="馒头", media_id="123", media_source="tmdb",
                             type="电视剧", title="示例剧")
    plugin._set_torrent_info = MagicMock()
    with patch.object(type(plugin), "service_infos", new_callable=PropertyMock,
                      return_value={"qb": _make_service(downloader)}), patch(
        "app.plugins.downloadsitetag.SitesHelper"
    ) as sites_helper, patch("app.plugins.downloadsitetag.DownloadHistoryOper") as history_oper:
        sites_helper.return_value.get_indexers.return_value = [{"name": "馒头"}]
        history_oper.return_value.get_by_hash.return_value = record
        plugin._complemented_history()
        assert plugin._set_torrent_info.call_args.kwargs["_tags"] == ["PT-MT"]
        assert plugin._set_torrent_info.call_args.kwargs["_tags_to_remove"] == ["PT-馒头"]
        assert record.torrent_site == "馒头"
        plugin._set_torrent_info.reset_mock()
        torrent["tags"] = "PT-MT,刷流-馒头"
        plugin._complemented_history()
        plugin._set_torrent_info.assert_not_called()
