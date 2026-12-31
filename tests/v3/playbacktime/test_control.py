"""插件、SDK 及宿主 HTTP 权限的联动回归。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.application.playbackcontrol import LocalPlaybackControl, PlaybackDenied
from app.plugins.playbacktime import PlaybackTime
from app.plugins.playbacktime.policy import Ledger, Rule, Window
from app.sdk import playback, playback_admin
from app.sdk.playback import PlaybackContext, PlaybackRequest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError


def schedule(**kwargs):
    """构造 UTC 周一晚上的两个允许区间。"""
    opts = {
        "member": 7,
        "timezone": "UTC",
        "daily": 2,
        "windows": [
            Window(days=[1], start="18:00", end="19:00", minutes=1),
            Window(days=[1], start="20:00", end="21:00", minutes=2),
        ],
    }
    return Rule(**{**opts, **kwargs})


def context(session, member=7):
    """构造独立会话测试跨设备竞争。"""
    return PlaybackContext(str(session), member, "movie", "source", "样片", "video")


def request(session, seq=0, credit=0):
    """用序号和已授权剩余量模拟宿主准入及续期。"""
    return PlaybackRequest(
        context(session), "renew" if seq else "play", seq, credit, 15000
    )


def test_window_and_day_limits_persist(tmp_path):
    """重启、并发和换时段不能绕过任一额度。"""
    now = [datetime(2026, 12, 28, 18, tzinfo=UTC)]
    db = Ledger(tmp_path / "guard.db", lambda: now[0])
    rule = schedule()
    db.save(1, 7, rule)
    with ThreadPoolExecutor(max_workers=6) as pool:
        grants = list(pool.map(lambda i: db.authorize(rule, request(i)), range(10)))
    assert sum(g.duration_ms for g in grants) == 60000
    assert db.authorize(rule, request("next")).reason == "本时段播放额度已用完"
    now[0] += timedelta(hours=2)
    reopened = Ledger(db.path, lambda: now[0])
    assert reopened.load() == {7: rule}
    for i in range(4):
        assert reopened.authorize(rule, request(i + 10)).duration_ms == 15000
    assert reopened.authorize(rule, request("final")).reason == "今日播放额度已用完"
    now[0] += timedelta(days=7)
    assert reopened.authorize(rule, request("fresh")).duration_ms == 15000


def test_renewal_and_overnight(tmp_path):
    """跨周拒绝重叠，午夜不跨日预支，重复请求不重复扣费。"""
    now = [datetime(2026, 12, 27, 23, 59, 51, tzinfo=UTC)]
    db = Ledger(tmp_path / "x", lambda: now[0])
    slot = Window(days=[7], start="23:00", end="00:30", minutes=1)
    rule = schedule(windows=[slot])
    with pytest.raises(ValidationError):
        schedule(
            windows=[slot, Window(days=[1], start="00:29", end="02:00", minutes=60)]
        )
    assert db.authorize(rule, request("a")).duration_ms == 9000
    now[0] += timedelta(seconds=4)
    assert db.authorize(rule, request("a")).duration_ms == 5000
    assert db.authorize(rule, request("a", 1, 5000)).duration_ms == 5000
    now[0] += timedelta(seconds=5)
    assert db.authorize(rule, request("b")).duration_ms == 15000
    assert db.dashboard({7: rule})["usage"][7] == {
        "daily_ms": 15000,
        "slot_ms": 24000,
        "slot": slot.key,
    }
    now[0] += timedelta(minutes=30)
    assert db.authorize(rule, request("c")).duration_ms == 0


def test_admin_and_runtime(tmp_path, monkeypatch):
    """从真实管理员依赖、HTTP 路由到 SDK 签发、撤销、热重载和审计。"""
    registry = LocalPlaybackControl()
    monkeypatch.setattr(playback, "local_playback", registry)
    monkeypatch.setattr(PlaybackTime, "get_data_path", lambda _: tmp_path)
    plugin = PlaybackTime()
    plugin.init_plugin()
    plugin._ledger.clock = lambda: datetime(2026, 12, 28, 18, tzinfo=UTC)
    app = FastAPI()
    for route in plugin.get_api():
        app.add_api_route(route["path"], route["endpoint"], methods=route["methods"])
    actor = SimpleNamespace(id=1, is_superuser=False)

    async def members():
        """只让当前普通成员进入候选名单。"""
        return [
            SimpleNamespace(
                id=i,
                name=str(i),
                is_superuser=i == 1,
                account_type="local",
                is_active=i != 9,
            )
            for i in (1, 7, 8, 9)
        ]

    app.dependency_overrides[playback_admin.get_current_active_superuser_async] = (
        lambda: actor
    )
    app.dependency_overrides[playback_admin.get_user_service] = lambda: SimpleNamespace(
        list=members
    )
    with TestClient(app) as client:
        rule = schedule().model_dump()
        assert client.get("/overview").status_code == 403
        for path in ("/rule", "/remove/7", "/stop/abc"):
            assert client.post(path, json=rule).status_code == 403
        actor.is_superuser = True
        actor.authorization_id = "channel"
        assert client.get("/overview").status_code == 403
        actor.authorization_id = None
        assert client.get("/overview").json()["members"] == {"7": "7", "8": "8"}
        assert client.post("/rule", json=dict(rule, member=1)).status_code == 422
        assert client.post("/rule", json=rule).status_code == 200
        assert registry.controlled(7) and not registry.controlled(8)
        registry.open(context("s"))
        assert client.post("/rule", json=dict(rule, member=8)).status_code == 200
        assert client.get("/overview").json()["sessions"][0]["id"] == "s"
        assert client.post("/stop/s").json()["stopped"]
        assert registry.status("s", 7).state == "stopped"
        assert client.get("/overview").json()["audit"][0]["actor"] == 1
        plugin.stop_service()
        with pytest.raises(PlaybackDenied):
            registry.open(context("off"))
        plugin.init_plugin()
        plugin._ledger.clock = lambda: datetime(2026, 12, 28, 18, tzinfo=UTC)
        registry.open(context("again"))
        assert client.post("/remove/7").is_success
        assert not registry.controlled(7) and registry.controlled(8)
        assert registry.status("again", 7).state == "stopped"
