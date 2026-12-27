"""SubtitleAgentBridge V3 插件合同、安全响应、存储过滤、Agent 工具与自有数据库回归测试。"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.responses import HTMLResponse
from sqlalchemy import inspect as sa_inspect, select

import app.db.plugin.registry as registry_module
import app.runtime.extensions.plugin.datadir as datadir_module
from app.agent.tools.base import MoviePilotTool
from app.plugins import subtitleagentbridge as sab_mod
from app.schemas.message import PluginNotificationType
from app.schemas.response import Response
from app.schemas.types import EventType, MediaSource, MediaType, MessageType, NotificationChannel
from app.sdk.config import settings
from app.sdk.events import Event


REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """在隔离 PLUGIN_DATA_PATH 下初始化插件并在结束时释放自有数据库句柄。"""
    data_root = tmp_path / "plugins"
    monkeypatch.setattr(
        datadir_module,
        "get_runtime_setting",
        lambda key, default=None: data_root if key == "PLUGIN_DATA_PATH" else default,
    )
    instance = sab_mod.SubtitleAgentBridge()
    store: dict[str, object] = {}
    posted: list[dict[str, object]] = []
    monkeypatch.setattr(instance, "save_data", lambda key, val: store.__setitem__(key, val))
    monkeypatch.setattr(instance, "get_data", lambda key: store.get(key))
    monkeypatch.setattr(instance, "del_data", lambda key: store.pop(key, None))
    monkeypatch.setattr(instance, "post_message", lambda **kw: posted.append(kw))
    instance._test_store = store  # type: ignore[attr-defined]
    instance._test_posted = posted  # type: ignore[attr-defined]
    instance.init_plugin({
        "enabled": True,
        "host": "http://127.0.0.1:8178",
        "periodic_enabled": False,
    })
    try:
        yield instance
    finally:
        instance.close()
        registry_module.release_database("SubtitleAgentBridge")


def test_package_metadata_matches_source() -> None:
    """市场索引、类级版本与降序历史必须保持一致。"""
    entry = json.loads((REPO_ROOT / "package.v3.json").read_text(encoding="utf-8"))["SubtitleAgentBridge"]
    assert entry["version"] == sab_mod.SubtitleAgentBridge.plugin_version == "1.2.1"
    assert entry["system_version"] == ">=3.0.0"
    assert entry["release"] is True
    assert next(iter(entry["history"])) == f"v{entry['version']}"


def test_api_contracts_and_captcha_web_security(plugin) -> None:
    """API 鉴权声明及 /captcha_web 安全头、viewport meta、XSS 拦截与无 API_TOKEN 泄漏。"""
    apis = {item["path"]: item for item in plugin.get_api()}
    assert apis["/captcha_web"]["allow_anonymous"] is True
    assert "auth" not in apis["/captcha_web"]
    assert apis["/captcha_web"]["response_class"] is HTMLResponse
    for path in (
        "/download_subtitle",
        "/download_subtitle_async",
        "/job_status",
        "/notify_status",
        "/submit_captcha",
        "/backfill_directory",
        "/debug_subtitle_presence",
    ):
        assert apis[path]["auth"] == "apikey"
        assert "response_model" in apis[path]

    ok_resp = plugin.notify_status(text="hello from v3")
    assert ok_resp.success is True
    assert plugin._test_posted[-1]["mtype"] == MessageType.Plugin
    assert plugin.notify_status(text="nope", apikey="wrong").success is False

    token = str(getattr(settings, "API_TOKEN", "") or "")
    unauth = plugin.captcha_web()
    assert unauth.status_code == 401
    assert unauth.headers.get("cache-control") == "no-store"
    assert unauth.headers.get("referrer-policy") == "no-referrer"
    unauth_html = unauth.body.decode("utf-8")
    assert "<meta name='viewport' content='width=device-width, initial-scale=1'>" in unauth_html
    assert "<meta name='referrer' content='no-referrer'>" in unauth_html
    if token:
        assert token not in unauth_html

    valid_web_token = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"
    plugin._SubtitleAgentBridge__upsert_captcha_task(
        task_id="t1",
        payload={
            "challenge_id": "c1",
            "web_token": valid_web_token,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "media_name": "Test Movie",
            "target_file": "/media/test.mkv",
            "image_path": "javascript:alert(1)",
            "image_available": True,
            "detail_url": "data:text/html,<script>alert(1)</script>",
        },
    )
    ok_page = plugin.captcha_web(token=valid_web_token)
    body = ok_page.body.decode("utf-8")
    assert ok_page.status_code == 200
    assert "javascript:" not in body
    assert "data:text/html" not in body
    if token:
        assert token not in body

    miss = plugin.captcha_web(token="deadbeef", task_id="t1")
    assert miss.status_code == 404
    assert "<meta name='viewport' content='width=device-width, initial-scale=1'>" in miss.body.decode("utf-8")


def test_transfer_filters_music_and_remote_storage(plugin, monkeypatch: pytest.MonkeyPatch) -> None:
    """音乐入库与远端/未知存储实例跳过，本地多实例存储正常进入下载。"""
    calls: list[str] = []
    monkeypatch.setattr(
        plugin,
        "_SubtitleAgentBridge__download_for_media_file",
        lambda **kw: (calls.append(kw["media_file"]) or (True, "ok.zh.srt")),
    )
    monkeypatch.setattr(plugin, "_SubtitleAgentBridge__skip_reason_for_media", lambda *_a, **_kw: "")

    storages = {
        "u115_acct": SimpleNamespace(id="u115_acct", type="u115"),
        "local_nas": SimpleNamespace(id="local_nas", type="local"),
    }
    monkeypatch.setattr(
        sab_mod,
        "StorageHelper",
        lambda: SimpleNamespace(get_storage=lambda ref: storages.get(ref)),
    )

    plugin.download_on_transfer_complete(
        Event(
            event_type=EventType.TransferComplete,
            event_data={
                "mediainfo": SimpleNamespace(type=MediaType.MUSIC, title="Song"),
                "transferinfo": SimpleNamespace(file_list_new=["/music/a.flac"], target_item=SimpleNamespace(storage="local_nas"), target_diritem=None),
            },
        )
    )
    plugin.download_on_transfer_complete(
        Event(
            event_type=EventType.TransferComplete,
            event_data={
                "mediainfo": SimpleNamespace(type=MediaType.MOVIE, title="Remote"),
                "transferinfo": SimpleNamespace(file_list_new=["/movies/r.mkv"], target_item=SimpleNamespace(storage="u115_acct"), target_diritem=None),
            },
        )
    )
    plugin.download_on_transfer_complete(
        Event(
            event_type=EventType.TransferComplete,
            event_data={
                "mediainfo": SimpleNamespace(type=MediaType.MOVIE, title="Unknown"),
                "transferinfo": SimpleNamespace(file_list_new=["/movies/u.mkv"], target_item=SimpleNamespace(storage="missing"), target_diritem=None),
            },
        )
    )
    assert calls == []

    plugin.download_on_transfer_complete(
        Event(
            event_type=EventType.TransferComplete,
            event_data={
                "mediainfo": SimpleNamespace(type=MediaType.MOVIE, title="Local"),
                "transferinfo": SimpleNamespace(file_list_new=["/movies/l.mkv"], target_item=SimpleNamespace(storage="local_nas"), target_diritem=None),
            },
        )
    )
    assert calls == ["/movies/l.mkv"]


def test_dashboard_widgets_notifications_and_agent_tools(plugin, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """仪表板、小组件、声明式通知类型及真实 MoviePilotTool 工具与脱敏/钳位校验。"""
    secret_web_token = "super-secret-web-token-999"
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    plugin._SubtitleAgentBridge__upsert_captcha_task(
        task_id="cap1",
        payload={"challenge_id": "ch1", "web_token": secret_web_token, "media_name": "Dune", "created_at": now_ts, "updated_at": now_ts},
    )
    plugin._SubtitleAgentBridge__save_manual_job(
        job_id="job1",
        payload={
            "job_id": "job1",
            "media_name": "Dune",
            "status": "captcha_required",
            "message": "err HTTPS://user:pass@mp.example/cap?TOKEN=msgsec&id=42#apikey=fragsec&tab=1",
            "created_at": now_ts,
            "updated_at": now_ts,
            "result_data": {
                "web_url": f"https://mp.example/cap?token={secret_web_token}",
                "frag_q": "https://mp.example/cap#token=fqsec?next=/home",
                "frag_url": "https://mp.example/app#https://du:dp@db.example/mp",
                "bad_url": "https://user:pass@[bad?token=bsec",
                "nested_url": "https://mp.example/go?redirect=https%3A%2F%2Fother.example%2F%3Fsecret%3Dnsec&ok=2",
                "deep_url": ("a://b?u=" * 250) + "x",
                "nested": {"cookie": "sid=sec", "ok": True},
            },
        },
    )

    assert plugin.get_dashboard_meta() == [{"key": "overview", "name": "Subtitle Agent 状态"}]
    dash = plugin.get_dashboard(key="overview", user_agent="TestUA")
    assert dash is not None and secret_web_token not in json.dumps(dash, ensure_ascii=False)
    wdata = plugin.get_widget_data("overview")
    assert wdata is not None and secret_web_token not in json.dumps(wdata, ensure_ascii=False)

    ntypes = plugin.get_notification_types()
    assert ntypes is not None and len(ntypes) == 3
    for item in ntypes:
        assert isinstance(item, PluginNotificationType)
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,31}", item.type)

    tool_classes = plugin.get_agent_tools()
    assert len(tool_classes) == 3
    tools = [cls(session_id="s1", user_id="u1") for cls in tool_classes]
    by_name = {t.name: t for t in tools}
    for t in tools:
        assert isinstance(t, MoviePilotTool)
        assert t.require_admin is True
        assert t.required_channel_scopes == ()

    job_out = asyncio.run(by_name["subtitle_agent_status"].run(job_id="job1"))
    for leaked in (secret_web_token, "user:pass", "msgsec", "fragsec", "fqsec", "du:dp", "bsec", "nsec", "sid=sec"):
        assert leaked not in job_out
    job_json = json.loads(job_out)
    assert job_json["data"]["result_data"]["bad_url"] == "[REDACTED_URL]"
    assert job_json["data"]["result_data"]["nested"] == {"ok": True}
    assert "id=42" in job_json["data"]["message"]
    assert "ok=2" in job_json["data"]["result_data"]["nested_url"]

    seen_max: list[int] = []
    monkeypatch.setattr(
        plugin,
        "backfill_directory",
        lambda **kw: (seen_max.append(kw["max_files"]) or Response(success=True, message="ok", data={"items": list(range(30))})),
    )
    bf_json = json.loads(asyncio.run(by_name["subtitle_agent_backfill"].run(directory=str(tmp_path), max_files=0)))
    assert seen_max == [1]
    assert len(bf_json["data"]["items"]) == 20


def test_plugin_database_migration_pk_guard_and_rollback(plugin, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """自有表声明、旧数据一次性迁移、超长主键保护、提交回滚保留旧键及并发删除不复活。"""
    assert plugin.get_database_models() == [sab_mod.SubtitleManualJob, sab_mod.SubtitleCaptchaTask]
    now = datetime.now()
    fresh_ts = now.strftime("%Y-%m-%d %H:%M:%S")
    old_ts = (now - timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S")
    long_key = "x" * 70

    plugin.save_data(
        "manual_jobs",
        {
            "j_ok": {"job_id": "j_ok", "status": "queued", "media_name": "Fresh", "created_at": fresh_ts, "updated_at": fresh_ts},
            "j_old": {"job_id": "j_old", "status": "failed", "media_name": "Old", "created_at": old_ts, "updated_at": old_ts},
            long_key: {"job_id": long_key, "status": "queued", "created_at": fresh_ts, "updated_at": fresh_ts},
        },
    )
    plugin.init_plugin({"enabled": True, "host": "http://127.0.0.1:8178", "periodic_enabled": False})
    assert plugin.get_data("manual_jobs") is None
    assert plugin.job_status(job_id="j_ok").success is True
    assert plugin.job_status(job_id="j_old").success is False
    assert plugin.job_status(job_id=long_key).success is False

    handle = plugin.get_database()
    assert {"subtitle_manual_jobs", "subtitle_captcha_tasks"}.issubset(
        set(sa_inspect(handle.engine).get_table_names())
    )
    with handle.session() as session:
        assert "j_ok" in set(session.execute(select(sab_mod.SubtitleManualJob.job_id)).scalars().all())

    # 验证码提交期间并发删除任务不得被复活
    target_mkv = str(tmp_path / "a.mkv")
    plugin._SubtitleAgentBridge__upsert_captcha_task(
        task_id="cap_del",
        payload={"challenge_id": "ch", "web_token": "tok", "media_name": "Del", "target_file": target_mkv, "created_at": fresh_ts},
    )
    monkeypatch.setattr(
        plugin,
        "_SubtitleAgentBridge__solve_captcha_download",
        lambda **_kw: (
            plugin._SubtitleAgentBridge__delete_captcha_task(task_id="cap_del"),
            (b"1\n00:00:01,000 --> 00:00:02,000\nhi\n", "srt", "ok", None),
        )[1],
    )
    monkeypatch.setattr(plugin, "_SubtitleAgentBridge__resolve_target_file_for_write", lambda **_kw: target_mkv)
    monkeypatch.setattr(plugin, "_SubtitleAgentBridge__maybe_auto_sync_timing", lambda **kw: (kw["content"], ""))
    res = plugin._SubtitleAgentBridge__submit_captcha_task(task_id="cap_del", code="1234")
    assert res.success is True
    assert "cap_del" not in plugin._SubtitleAgentBridge__load_captcha_tasks()

    # 提交失败回滚保留旧键
    plugin.save_data("captcha_tasks", {"cap_rb": {"challenge_id": "crb", "web_token": "trb", "created_at": fresh_ts}})

    # 包装真实会话以模拟数据库提交失败。
    class _FailCommitSession:
        # 保留底层会话用于查询和回滚。
        def __init__(self, inner): self._inner = inner
        # 进入底层会话并让测试继续使用包装对象。
        def __enter__(self): self._inner.__enter__(); return self
        # 委托底层会话清理事务。
        def __exit__(self, *args): return self._inner.__exit__(*args)
        # 将未拦截的操作交给真实会话。
        def __getattr__(self, name): return getattr(self._inner, name)
        # 固定抛出异常以验证失败后的数据隔离。
        def commit(self): raise RuntimeError("commit fail")

    # 保留真实引擎，仅替换会话的提交行为。
    class _FailCommitHandle:
        # 复用原句柄及数据库引擎。
        def __init__(self, inner): self._inner = inner; self.engine = inner.engine
        # 为每次会话请求注入提交失败。
        def session(self): return _FailCommitSession(self._inner.session())

    with monkeypatch.context() as mp:
        mp.setattr(plugin, "get_database", lambda: _FailCommitHandle(handle))
        with pytest.raises(RuntimeError, match="commit fail"):
            plugin.init_plugin({"enabled": True, "host": "http://127.0.0.1:8178", "periodic_enabled": False})
    assert "cap_rb" in (plugin.get_data("captcha_tasks") or {})

    # 验证统一媒体身份与渠道分离
    payload = plugin._SubtitleAgentBridge__build_search_payload(
        SimpleNamespace(title="Dune", type=MediaType.MOVIE, year="2021", season=None, media_source=MediaSource.TMDB, media_id="438631", tmdb_id=None, imdb_id=None),
        None,
    )
    assert payload["tmdbid"] == 438631
    ctx = plugin._SubtitleAgentBridge__extract_message_context({"channel": "telegram", "source": "tg-1", "userid": "1"})
    plugin._SubtitleAgentBridge__post_message_to_context(title="T", text="B", message_context=ctx)
    assert plugin._test_posted[-1]["channel"] == NotificationChannel.Telegram
