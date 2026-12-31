"""核对插件依赖的宿主接口，宿主改动时能提前发现。"""

import inspect

from app.chain.download import DownloadChain
from app.chain.subscribe import SubscribeChain
from app.chain.tmdb import TmdbChain
from app.schemas.event import SubscribeCompletionCheckEventData, SubscribeEpisodesRefreshEventData
from app.schemas.types import ChainEventType
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import app.plugins.malsync as plugin_module
from app.plugins.malsync import MalSync
from app.plugins.malsync.models import AccountData


def test_chain_methods_accept_plugin_arguments():
    """添加订阅、查媒体库和读 TMDB 的参数仍然有效。"""
    added = {"title", "year", "mtype", "media_source", "media_id", "season", "start_episode", "username", "message", "exist_ok"}
    parameters = inspect.signature(SubscribeChain.add).parameters
    accepts_any = any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values())
    assert accepts_any or added <= set(parameters)
    assert {"meta", "mediainfo"} <= set(inspect.signature(DownloadChain.get_no_exists_info).parameters)
    inspect.signature(TmdbChain.tmdb_seasons).bind(None, 1)
    inspect.signature(TmdbChain.tmdb_episodes).bind(None, 1, 1)


def test_event_fields_exist():
    """整季集数和阻止完成用到的事件字段仍然存在。"""
    assert ChainEventType.SubscribeEpisodesRefresh and ChainEventType.SubscribeCompletionCheck
    refresh = {"media_source", "media_id", "season", "current_total_episode", "updated", "total_episode", "source", "reason"}
    assert refresh <= set(SubscribeEpisodesRefreshEventData.model_fields)
    assert {"subscribe", "cancel", "source", "reason"} <= set(SubscribeCompletionCheckEventData.model_fields)


def _client(monkeypatch, allowed: bool) -> TestClient:
    """按宿主的注册字段把插件接口挂到测试应用上。"""
    monkeypatch.setattr(plugin_module._PluginBase, "__init__", lambda self: None)
    plugin = MalSync()
    monkeypatch.setattr(plugin, "api_account", lambda: AccountData(username="abc"))
    application = FastAPI()
    for route in plugin.get_api():
        options = {key: value for key, value in route.items() if key != "auth"}
        application.add_api_route(**options)

    def check_admin() -> None:
        """代替宿主的管理员校验；测试里没有启动完整宿主。"""
        if not allowed:
            raise HTTPException(status_code=403)

    application.dependency_overrides[plugin_module.get_current_active_superuser] = check_admin
    return TestClient(application)


def test_routes_are_documented_and_protected(monkeypatch):
    """接口能注册并出现在文档里；管理员校验没通过时拒绝访问。"""
    client = _client(monkeypatch, allowed=True)
    paths = client.get("/openapi.json").json()["paths"]
    assert set(paths) == {"/season", "/subscribe", "/forget", "/result", "/account"}
    assert client.get("/account").json() == {"error": "", "message": "", "username": "abc"}
    denied = _client(monkeypatch, allowed=False)
    assert {denied.get(path).status_code for path in ("/season", "/result", "/account")} == {403}
    assert {denied.post(path, json={}).status_code for path in ("/subscribe", "/forget", "/account")} == {403}
