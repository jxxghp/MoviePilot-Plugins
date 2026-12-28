"""AutoMissSubscribe V3 纯逻辑回归测试：配置归一、缺集计算、订阅匹配、cron 与页面结构。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.plugins.automisssubscribe import (
    DEFAULT_CONFIG,
    PLUGIN_VERSION,
    AutoMissSubscribe,
    _build_cron_trigger,
    _build_subscription_index,
    _episode_index,
    _format_episodes,
    _is_aired,
    _is_virtual,
    _normalize_config,
    _parse_int,
    _provider_tmdb_id,
    _select_libraries,
    _standard_weekdays,
    _subscription_state_text,
    _to_str_list,
)
from app.plugins.automisssubscribe.page import build_form, build_page

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_package_metadata_matches_source() -> None:
    """市场索引、插件类元数据与作者必须一致。"""
    entry = json.loads((REPO_ROOT / "package.v3.json").read_text(encoding="utf-8"))["AutoMissSubscribe"]
    assert entry["version"] == AutoMissSubscribe.plugin_version == PLUGIN_VERSION == "1.0.0"
    assert entry["name"] == AutoMissSubscribe.plugin_name
    assert entry["author"] == AutoMissSubscribe.plugin_author == "uaena112"
    assert AutoMissSubscribe.author_url == "https://github.com/uaena112"
    assert AutoMissSubscribe.plugin_config_prefix == "automisssubscribe_"
    assert entry["system_version"] == ">=3.0.0"
    assert entry["release"] is True
    assert next(iter(entry["history"])) == f"v{entry['version']}"


def test_parse_int_and_str_list() -> None:
    """数值与列表配置容忍字符串、空值与全角分隔符。"""
    assert _parse_int("12") == 12
    assert _parse_int(" 3.9 ") == 3
    assert _parse_int(True) is None
    assert _parse_int("abc") is None
    assert _parse_int(None) is None
    assert _to_str_list("a，b, c ") == ["a", "b", "c"]
    assert _to_str_list([" x ", "", None]) == ["x", "None"]
    assert _to_str_list(None) == []


def test_normalize_config_defaults_and_bounds() -> None:
    """配置合并默认值并钳位边界，布尔项转为 bool。"""
    cfg = _normalize_config(None)
    assert cfg == DEFAULT_CONFIG
    cfg = _normalize_config({
        "enabled": 1,
        "cron": "  5 5 * * * ",
        "servers": "Emby-A, Emby-B",
        "min_missing": 0,
        "max_new_per_run": 9999,
        "unknown_key": "ignored",
    })
    assert cfg["enabled"] is True
    assert cfg["cron"] == "5 5 * * *"
    assert cfg["servers"] == ["Emby-A", "Emby-B"]
    assert cfg["min_missing"] == 1
    assert cfg["max_new_per_run"] == 200
    assert "unknown_key" not in cfg
    assert _normalize_config({"min_missing": "bad", "max_new_per_run": None})["max_new_per_run"] == 20


def test_format_episodes_compresses_ranges() -> None:
    """集号去重排序后压缩为区间。"""
    assert _format_episodes([]) == ""
    assert _format_episodes([3]) == "E3"
    assert _format_episodes([3, 1, 2, 5]) == "E1-E3, E5"
    assert _format_episodes([10, 11, 12, 14, 15]) == "E10-E12, E14-E15"


def test_provider_tmdb_id_and_virtual() -> None:
    """TMDB ID 键名大小写不敏感，占位条目被识别。"""
    assert _provider_tmdb_id({"ProviderIds": {"Tmdb": "123"}}) == 123
    assert _provider_tmdb_id({"ProviderIds": {"tmdb": 456}}) == 456
    assert _provider_tmdb_id({"ProviderIds": {"Tmdb": "abc"}}) is None
    assert _provider_tmdb_id({"ProviderIds": {"Tmdb": "0"}}) is None
    assert _provider_tmdb_id({}) is None
    assert _provider_tmdb_id({"ProviderIds": "bad"}) is None
    assert _is_virtual({"LocationType": "Virtual"}) is True
    assert _is_virtual({"IsMissing": True}) is True
    assert _is_virtual({"LocationType": "FileSystem"}) is False


def test_select_libraries_filters_collections_and_names() -> None:
    """跳过非影视库；显式指定库名时按名称精确筛选，家庭视频仅在未指定时跳过。"""
    libraries = [
        {"Name": "电视剧", "ItemId": "1", "CollectionType": "tvshows"},
        {"Name": "电影", "ItemId": "2", "CollectionType": "movies"},
        {"Name": "音乐", "ItemId": "3", "CollectionType": "music"},
        {"Name": "家庭视频", "ItemId": "4", "CollectionType": "homevideos"},
        {"Name": "混合", "Id": "5", "CollectionType": ""},
        {"Name": "无ID", "CollectionType": "tvshows"},
        "not-a-dict",
    ]
    assert _select_libraries(libraries, []) == [
        ("电视剧", "1", "tvshows"),
        ("电影", "2", "movies"),
        ("混合", "5", ""),
    ]
    assert _select_libraries(libraries, ["家庭视频", "音乐"]) == [("家庭视频", "4", "homevideos")]


def test_episode_index_merges_ranges_and_ignores_invalid() -> None:
    """多集文件按 IndexNumberEnd 展开，异常跨度过大时不展开。"""
    episodes = [
        {"ParentIndexNumber": 1, "IndexNumber": 1},
        {"ParentIndexNumber": "1", "IndexNumber": "2", "IndexNumberEnd": "4"},
        {"ParentIndexNumber": 1, "IndexNumber": 5, "IndexNumberEnd": 999},
        {"ParentIndexNumber": 2, "IndexNumber": 1, "IndexNumberEnd": 1},
        {"IndexNumber": 3},
        {"ParentIndexNumber": 1},
        {"ParentIndexNumber": 0, "IndexNumber": 2, "IndexNumberEnd": "1"},
    ]
    index = _episode_index(episodes)
    assert index[1] == {1, 2, 3, 4, 5}
    assert index[2] == {1}
    assert index[0] == {2}


def test_subscription_index_and_state_text() -> None:
    """订阅按 (来源, 媒体 ID, 季号) 建索引，状态文案包含缺口集数。"""
    subs = [
        SimpleNamespace(media_source="themoviedb", media_id="100", season=1, state="R", lack_episode=3),
        SimpleNamespace(media_source="themoviedb", media_id="100", season=1, state="P", lack_episode=9),
        SimpleNamespace(media_source="tmdb", media_id="200", season=None, state="S", lack_episode=0),
        SimpleNamespace(media_source="", media_id="300", season=1),
    ]
    index = _build_subscription_index(subs)
    assert index[("themoviedb", "100", 1)].state == "R"
    assert ("tmdb", "200", None) in index
    assert len(index) == 2
    assert _subscription_state_text(subs[0]) == "订阅中，缺 3 集"
    assert _subscription_state_text(subs[1]) == "待定，缺 9 集"
    assert _subscription_state_text(subs[2]) == "已暂停"
    assert _subscription_state_text(SimpleNamespace(state=None)) == "已订阅"


def test_is_aired_only_accepts_known_past_dates() -> None:
    """未知播出日期不计入，已播日期按字符串比较。"""
    assert _is_aired("2026-12-01", "2026-12-28") is True
    assert _is_aired("2026-12-28", "2026-12-28") is True
    assert _is_aired("2026-12-29", "2026-12-28") is False
    assert _is_aired("", "2026-12-28") is False


def test_standard_weekdays_maps_crontab_sunday() -> None:
    """标准 crontab 的 0/7 映射为 sun，英文缩写原样保留。"""
    assert _standard_weekdays("*") == "*"
    assert _standard_weekdays("0") == "sun"
    assert _standard_weekdays("7") == "sun"
    assert _standard_weekdays("1-5") == "mon,tue,wed,thu,fri"
    assert _standard_weekdays("0,6") == "sun,sat"
    assert _standard_weekdays("*/2") == "sun,tue,thu,sat"
    assert _standard_weekdays("mon-fri") == "mon-fri"
    with pytest.raises(ValueError):
        _standard_weekdays("1/")
    with pytest.raises(ValueError):
        _standard_weekdays("8")


def test_build_cron_trigger_fields() -> None:
    """cron 表达式要求 5 段，并可按标准星期含义构建触发器。"""
    pytest.importorskip("apscheduler")
    with pytest.raises(ValueError):
        _build_cron_trigger("* * * *")
    trigger = _build_cron_trigger("0 4 * * 0")
    assert trigger is not None


def test_page_builders_smoke() -> None:
    """配置表单与详情页均可生成合法结构，缺集行与日志正确展示。"""
    form = build_form(["Emby-家里"])
    assert form[0]["component"] == "VForm"
    assert "Emby-家里" in json.dumps(form, ensure_ascii=False)

    empty = build_page("AutoMissSubscribe", None, "", [])
    assert empty[0]["component"] == "div"

    result = {
        "finished_at": "2026-12-28 04:00:00",
        "duration_seconds": 1.5,
        "aborted": False,
        "stats": {
            "series": 1, "unmatched": 0, "tmdb_failed": 0,
            "missing_seasons": 1, "missing_episodes": 2,
            "existing_subscriptions": 0, "new_subscriptions": 1, "subscribe_failures": 0,
        },
        "rows": [{
            "title": "测试剧", "year": "2026", "tmdb_id": 123, "server": "Emby-家里",
            "library": "电视剧", "season": 1, "missing": [1, 2], "missing_text": "E1-E2",
            "aired": 10, "have": 8, "state": "已创建订阅（ID 9）", "action": "已自动订阅", "message": "",
        }],
        "errors": [],
    }
    page = build_page("AutoMissSubscribe", result, "", ["[12-28 04:00:00] INFO 完成"])
    text = json.dumps(page, ensure_ascii=False)
    assert "VTable" in text
    assert "测试剧" in text
    assert "E1-E2" in text
    assert "运行日志" in text