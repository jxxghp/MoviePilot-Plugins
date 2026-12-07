import asyncio
import json
from pathlib import Path
from typing import List

from app import schemas
from app.plugins.otvdiscover import (
    OTVDiscover,
    _IqiyiEngine,
    _TencentEngine,
    _YoukuEngine,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_plugin_version_matches_package_index() -> None:
    """发布门禁约定：索引 version 必须与插件源码类级 plugin_version 一致。"""
    package = json.loads((REPO_ROOT / "package.v3.json").read_text(encoding="utf-8"))
    assert package["OTVDiscover"]["version"] == OTVDiscover.plugin_version


def test_engine_routes_declare_explicit_response_envelope() -> None:
    """探索公共组件要求显式 envelope，各引擎路由模型必须与端点返回值一致。"""
    expected = schemas.Response[List[schemas.MediaInfo]]
    for engine_cls in (_IqiyiEngine, _TencentEngine, _YoukuEngine):
        route = object.__new__(engine_cls).get_api()[0]
        assert route["response_model"] == expected


def test_iqiyi_endpoint_rejects_invalid_token_without_network() -> None:
    """无效令牌不访问爱奇艺，并按探索组件合同返回空的统一响应。"""
    from app.runtime.config import settings

    plugin = object.__new__(_IqiyiEngine)
    endpoint = plugin.get_api()[0]["endpoint"]
    response = asyncio.run(endpoint(apikey=f"{settings.API_TOKEN}-invalid"))

    assert response.success is True
    assert response.data == []


def test_youku_endpoint_rejects_invalid_token_without_network() -> None:
    """无效令牌不访问优酷，并按探索组件合同返回空的统一响应。"""
    from app.runtime.config import settings

    plugin = object.__new__(_YoukuEngine)
    endpoint = plugin.get_api()[0]["endpoint"]
    response = asyncio.run(endpoint(apikey=f"{settings.API_TOKEN}-invalid"))

    assert response.success is True
    assert response.data == []


class _FakeEventData:
    """仅承载 extra_sources 的轻量替身，避免依赖事件 schema 构造细节。"""

    def __init__(self):
        self.extra_sources = []


class _FakeEvent:
    def __init__(self):
        self.event_data = _FakeEventData()


def _build_plugin_stub() -> OTVDiscover:
    """构造全开关打开的插件实例替身，用于验证推荐源注入顺序。"""
    plugin = object.__new__(OTVDiscover)
    plugin._enabled = True
    plugin._recommend_enabled = True
    plugin._enable_iqiyi = True
    plugin._enable_tencent = True
    plugin._enable_youku = True
    plugin._recommend_iqiyi = True
    plugin._recommend_iqiyi_movie = True
    plugin._recommend_tencent = True
    plugin._recommend_tencent_movie = True
    plugin._recommend_youku = True
    plugin._recommend_youku_movie = True
    plugin._recommend_mango = True
    plugin._recommend_mango_movie = True
    return plugin


def test_recommend_sources_are_grouped_by_platform() -> None:
    """推荐源按平台分组注入：同一平台电影在前、剧集在后。"""
    plugin = _build_plugin_stub()
    event = _FakeEvent()

    plugin.recommend_source(event)

    names = [source.name for source in event.event_data.extra_sources]
    assert names == [
        "爱奇艺电影热播",
        "爱奇艺热播剧",
        "腾讯视频电影热播",
        "腾讯视频热播剧",
        "优酷电影热播",
        "优酷热播",
        "芒果TV电影热播",
        "芒果TV热播",
    ]


def test_recommend_source_types_use_i18n_keys() -> None:
    """推荐源 type 必须使用前端 i18n key（recommend.categoryMovie/categoryTV）。"""
    plugin = _build_plugin_stub()
    event = _FakeEvent()

    plugin.recommend_source(event)

    types = {source.name: source.type for source in event.event_data.extra_sources}
    assert types["爱奇艺电影热播"] == "recommend.categoryMovie"
    assert types["爱奇艺热播剧"] == "recommend.categoryTV"
    assert types["腾讯视频电影热播"] == "recommend.categoryMovie"
    assert types["优酷热播"] == "recommend.categoryTV"
    assert types["芒果TV电影热播"] == "recommend.categoryMovie"
    assert types["芒果TV热播"] == "recommend.categoryTV"
