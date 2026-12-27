"""MultiRatingsRecommend V3 插件合同、评分规则、Agent 脱敏与自有数据库回归测试。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import BigInteger, inspect as sa_inspect, select

import app.db.plugin.registry as registry_module
import app.runtime.extensions.plugin.datadir as datadir_module
from app.agent.tools.base import MoviePilotTool
from app.plugins import multiratingsrecommend as mrr_mod
from app.schemas.types import MediaSource, MediaType
from app.sdk.media import MediaInfo, MusicInfo


REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """在隔离 PLUGIN_DATA_PATH 下初始化插件并在结束时释放自有数据库句柄与后台循环。"""
    data_root = tmp_path / "plugins"
    monkeypatch.setattr(
        datadir_module,
        "get_runtime_setting",
        lambda key, default=None: data_root if key == "PLUGIN_DATA_PATH" else default,
    )
    instance = mrr_mod.MultiRatingsRecommend()
    store: dict[str, object] = {}
    monkeypatch.setattr(instance, "update_config", lambda _conf: True)
    monkeypatch.setattr(instance, "save_data", lambda key, val: store.__setitem__(key, val))
    monkeypatch.setattr(instance, "get_data", lambda key: store.get(key))
    monkeypatch.setattr(instance, "del_data", lambda key: store.pop(key, None))
    monkeypatch.setattr(instance, "_trigger_recommend_cache_clear", lambda wait=False: None)
    instance._test_store = store  # type: ignore[attr-defined]
    instance.init_plugin({
        "enable": True,
        "enable_douban": False,
        "enable_imdb": False,
        "prewarm_list_cache_on_startup": False,
    })
    try:
        yield instance
    finally:
        instance.close()
        registry_module.release_database("MultiRatingsRecommend")


def test_package_metadata_matches_source() -> None:
    """市场索引、类级版本、图标与降序历史必须保持一致。"""
    entry = json.loads((REPO_ROOT / "package.v3.json").read_text(encoding="utf-8"))["MultiRatingsRecommend"]
    assert entry["version"] == mrr_mod.MultiRatingsRecommend.plugin_version == "3.3.1"
    assert entry["icon"] == mrr_mod.MultiRatingsRecommend.plugin_icon == "Moviepilot_A.png"
    assert entry["system_version"] == ">=3.0.0"
    assert entry["release"] is True
    assert next(iter(entry["history"])) == f"v{entry['version']}"


def test_rating_priority_and_tagline(plugin) -> None:
    """主评分取豆瓣与 TMDB 较低分，缺失时按 IMDb、Bangumi 回退。"""
    assert plugin._select_primary_rating({"TMDB": 8.2, "豆瓣": 6.4, "IMDb": 7.5, "Bangumi": 7.0}) == 6.4
    assert plugin._select_primary_rating({"TMDB": 5.5, "豆瓣": 7.8, "IMDb": 7.5}) == 5.5
    assert plugin._select_primary_rating({"IMDb": 7.9, "Bangumi": 8.8}) == 7.9
    tagline = plugin._merge_rating_tagline(
        plugin._display_ratings({"Bangumi": 8.0, "IMDb": 7.5, "豆瓣": 6.4, "TMDB": 8.2})
    )
    assert tagline == "TMDB 8.2 / 豆瓣 6.4 / IMDb 7.5 / Bangumi 8.0"


def test_music_passthrough_and_anilist_conversion(plugin, monkeypatch: pytest.MonkeyPatch) -> None:
    """音乐实体直通保护，AniList 来源经统一媒体身份转换接口获取 TMDB 详情。"""
    track = MusicInfo(media_source=MediaSource.MusicBrainz, media_id="mb-1", title="Track")
    assert plugin._is_music_media(track) is True
    assert plugin._is_music_request({"mtype": MediaType.MUSIC}) is True

    convert_mock = AsyncMock(return_value={"id": 999, "vote_average": 8.1})
    info_mock = AsyncMock(return_value={"id": 999, "vote_average": 8.4, "external_ids": {"imdb_id": "tt1234567"}})
    monkeypatch.setattr(plugin._media_chain, "async_convert_media_identity", convert_mock)
    monkeypatch.setattr(plugin._media_chain, "async_tmdb_info", info_mock)

    media = MediaInfo(media_source=MediaSource.AniList, media_id="154587", type=MediaType.TV, title="Frieren")
    detail = asyncio.run(plugin._resolve_tmdb_detail(media))
    assert detail is not None and detail["id"] == 999
    convert_mock.assert_awaited_once()
    info_mock.assert_awaited_once()


def test_api_dashboard_widgets_and_agent_tool_redaction(plugin) -> None:
    """API 鉴权声明、仪表板、桌面小组件与真实 MoviePilotTool 工具及脱敏边界。"""
    apis = {item["path"]: item for item in plugin.get_api()}
    for path in ("/imdb/status", "/imdb/rebuild", "/imdb/unblock"):
        assert apis[path]["auth"] == "apikey"
        assert "response_model" in apis[path]

    secret_key = "secret-omdb-key-test"
    plugin._omdb_api_key = secret_key
    plugin._external_douban_status = (
        "错误 HTTPS://user:pass@ext.example/api?APIKEY=leak1&id=42#token=fragsec&tab=1 "
        "AND https://ext.example/cap#token=fragq?next=/h "
        "AND https://ext.example/app#https://dbu:dbp@db.example/mp "
        "AND https://user:pass@[bad?token=badsec "
        "AND https://ext.example/go?redirect=https%3A%2F%2Fother.example%2F%3Fsecret%3Dnsec&ok=2 "
        f"AND {'a://b?u=' * 250}x"
    )
    plugin._imdb_blocked_until = time.time() + 600

    assert plugin.get_dashboard_meta() == [{"key": "overview", "name": "全平台低分保护状态"}]
    dash = plugin.get_dashboard(key="overview", user_agent="TestUA")
    assert dash is not None and len(dash) == 3
    assert secret_key not in json.dumps(dash, ensure_ascii=False)

    widgets = plugin.get_widgets()
    assert len(widgets) == 1 and widgets[0]["key"] == "overview"
    wdata = plugin.get_widget_data("overview")
    assert wdata is not None and len(wdata["metrics"]) <= 8
    assert secret_key not in json.dumps(wdata, ensure_ascii=False)

    tool_classes = plugin.get_agent_tools()
    assert len(tool_classes) == 3
    tools = [cls(session_id="s1", user_id="u1") for cls in tool_classes]
    by_name = {t.name: t for t in tools}
    for t in tools:
        assert isinstance(t, MoviePilotTool)
        assert t.require_admin is True
        assert t.required_channel_scopes == ()

    raw = asyncio.run(by_name["multi_ratings_status"].run())
    for leaked in (secret_key, "leak1", "fragsec", "user:pass", "fragq", "dbu:dbp", "badsec", "nsec"):
        assert leaked not in raw
    parsed = json.loads(raw)
    assert parsed["success"] is True
    assert "id=42" in parsed["data"]["external_douban_status"]
    assert "tab=1" in parsed["data"]["external_douban_status"]
    assert "ok=2" in parsed["data"]["external_douban_status"]
    assert "[REDACTED_URL]" in parsed["data"]["external_douban_status"]

    unblock_resp = plugin.api_imdb_unblock()
    assert unblock_resp.success is True
    assert plugin._imdb_blocked_until == 0


def test_plugin_database_models_migration_and_rollback(plugin, monkeypatch: pytest.MonkeyPatch) -> None:
    """自有表声明 BigInteger、旧数据迁移保留较新 DB 行、超长键安全截断且提交失败不改内存。"""
    assert plugin.get_database_models() == [mrr_mod.DoubanRatingRecord, mrr_mod.DoubanWebMissRecord]
    assert isinstance(mrr_mod.DoubanRatingRecord.__table__.c.updated_at.type, BigInteger)
    assert isinstance(mrr_mod.DoubanWebMissRecord.__table__.c.missed_at.type, BigInteger)

    now = int(time.time())
    long_prefix = "9" * 64
    plugin._enable_douban = True
    plugin._remember_douban_rating("keep_db", 8.8, "db")
    plugin.save_data(
        plugin._DOUBAN_RATING_STORE_KEY,
        {
            "keep_db": {"rating": 6.0, "updated_at": now - 600, "source": "old"},
            long_prefix + "_b": {"rating": 9.3, "updated_at": now + 50, "source": "new"},
            long_prefix + "_a": {"rating": 7.1, "updated_at": now - 50, "source": "old"},
        },
    )
    plugin.save_data(plugin._DOUBAN_WEB_MISS_STATE_KEY, {"miss_ok": now, "miss_old": now - 999999})
    plugin._load_douban_rating_store()
    plugin._load_douban_web_miss_state()

    assert plugin.get_data(plugin._DOUBAN_RATING_STORE_KEY) is None
    assert plugin.get_data(plugin._DOUBAN_WEB_MISS_STATE_KEY) is None
    assert plugin._build_cached_douban_info("keep_db")["rating"]["value"] == 8.8
    assert plugin._build_cached_douban_info(long_prefix + "_x")["rating"]["value"] == 9.3
    assert plugin._is_recent_douban_web_miss("miss_ok") is True
    assert plugin._is_recent_douban_web_miss("miss_old") is False

    handle = plugin.get_database()
    assert {"douban_rating_cache", "douban_web_miss_state"}.issubset(
        set(sa_inspect(handle.engine).get_table_names())
    )
    with handle.session() as session:
        ids = set(session.execute(select(mrr_mod.DoubanRatingRecord.douban_id)).scalars().all())
    assert {"keep_db", long_prefix}.issubset(ids)

    class _FailCommitSession:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def commit(self):
            raise RuntimeError("commit failed")

    class _FailCommitHandle:
        def __init__(self, inner):
            self._inner = inner
            self.engine = inner.engine

        def session(self):
            return _FailCommitSession(self._inner.session())

    with monkeypatch.context() as mp:
        mp.setattr(plugin, "get_database", lambda: _FailCommitHandle(handle))
        with pytest.raises(RuntimeError, match="commit failed"):
            plugin._remember_douban_rating("fail_id", 7.0, "fail")
        with pytest.raises(RuntimeError, match="commit failed"):
            plugin._mark_douban_web_miss("fail_miss")
        with pytest.raises(RuntimeError, match="commit failed"):
            plugin._clear_douban_web_miss("miss_ok")
    assert "fail_id" not in plugin._douban_rating_store
    assert "fail_miss" not in plugin._douban_web_miss_state
    assert "miss_ok" in plugin._douban_web_miss_state


def test_shared_async_runner_lifecycle(plugin) -> None:
    """共享事件循环支持执行任务并在 close() 后正确清理状态。"""
    assert plugin._run_async(asyncio.sleep(0, result="ok")) == "ok"
    plugin.close()
    assert plugin._db_ready_engine is None
    assert plugin._agent_tool_classes is None
