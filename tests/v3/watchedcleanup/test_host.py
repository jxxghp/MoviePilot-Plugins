"""用 MoviePilot 3.3.3 原生加载器、数据库和订阅事务测试插件。"""

import ast
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.runtime.compat.diagnostics import scan_plugin_legacy_imports
from app.runtime.extensions.plugin.loader import PluginLoader
from app.sdk.plugin import _PluginBase
from app.startup.initializers.plugins import _prepare_legacy_plugin_import

ROOT = Path(__file__).resolve().parents[3]


def test_loader(ui_nodes):
    loader = PluginLoader(
        plugins_root=ROOT / "plugins.v3",
        import_preparer=_prepare_legacy_plugin_import,
        import_scanner=scan_plugin_legacy_imports,
        log=logging.getLogger(__name__),
    )
    (cls,) = loader.load("WatchedCleanup", [], lambda obj: issubclass(obj, _PluginBase) and obj != _PluginBase)
    plugin = cls()
    meta = json.loads((ROOT / "package.v3.json").read_text())["WatchedCleanup"]
    assert cls.plugin_version == meta["version"]
    assert (ROOT / "icons" / meta["icon"]).is_file()
    assert cls.plugin_name == meta["name"] and cls.plugin_desc == meta["description"]
    plugin.init_plugin()
    form, defaults = plugin.get_form()
    assert defaults["dry_run"] and not plugin.get_state()
    settings = list(ui_nodes(form))
    status = next(item for item in settings if item["props"].get("model") == "enabled")
    assert status["component"] == "VBtnToggle"
    assert [(button["text"], button["props"]["value"]) for button in status["content"]] == [
        ("停用插件", False),
        ("启用插件", True),
    ]
    tabs, window = [item for item in settings if item["props"].get("model") == "trigger_mode"]
    assert (tabs["component"], window["component"]) == ("VTabs", "VWindow")
    for tab, panel, mode, field in zip(
        tabs["content"],
        window["content"],
        ("storage", "episodes"),
        ("threshold", "episode_threshold"),
        strict=True,
    ):
        assert tab["props"]["value"] == panel["props"]["value"] == mode
        assert tab["props"]["aria-controls"] == panel["props"]["id"]
        assert panel["props"]["aria-labelledby"] == tab["props"]["id"]
        assert panel["content"][0]["props"]["model"] == field
    assert any(item["text"] == "暂无可管理的剧季。" for item in settings)
    warning = next(
        item for item in settings if item["component"] == "VAlert" and item["props"].get("type") == "warning"
    )
    assert warning["props"]["show"] == "enabled === true && dry_run === false"
    assert "存储允许时请继续做种" in warning["content"][0]["text"]
    assert plugin.get_service() == []
    assert {route["path"] for route in plugin.get_api()} == {"/run-once", "/run-status"}
    plugin.init_plugin({"enabled": True})
    (service,) = plugin.get_service()
    assert service["func"] == plugin.check
    assert plugin.get_page() and plugin.get_dashboard("storage")[2]
    assert plugin.preview_once()["errors"]
    plugin.stop_service()
    assert not plugin.get_service()


def test_v3_market_candidate(monkeypatch):
    from app.adapters.external.plugin.client import PluginMarketTransport

    market = PluginMarketTransport()
    monkeypatch.setattr(market, "get_local_repo_paths", lambda: [ROOT])
    candidate = market.get_local_plugin_candidates()["WatchedCleanup"]
    assert candidate["package_version"] == "v3"
    assert candidate["system_version_compatible"]
    assert candidate["path"] == ROOT / "plugins.v3" / "watchedcleanup"


def test_v3_production_code_does_not_import_host_models_or_sessions():
    """Prevent regressions to direct ORM, bare sessions and V2 compatibility imports."""
    for path in (ROOT / "plugins.v3" / "watchedcleanup").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith(("app.db.models", "app.db.session", "app.core.", "app.helper."))
                if module == "app.db":
                    assert not {alias.name for alias in node.names} & {"SessionFactory", "AsyncSessionFactory"}
            elif isinstance(node, ast.Import):
                assert not any(
                    alias.name.startswith(("app.db.models", "app.db.session")) for alias in node.names
                )


@pytest.mark.parametrize("case", ["complete", "changed", "duplicate", "short", "duplicate-in-page"])
def test_public_oper_pagination_is_complete_and_rejects_inconsistent_results(case):
    from app.plugins.watchedcleanup.moviepilot import query_rows
    from app.plugins.watchedcleanup.storage import Blocked

    def row(i):
        return SimpleNamespace(id=i)

    class Oper:
        def query(self, _filters, page):
            if page.page == 1:
                return [row(i) for i in range(200)], 201
            return {
                "complete": ([row(200)], 201),
                "changed": ([row(200)], 202),
                "duplicate": ([row(199)], 201),
                "short": ([], 201),
                "duplicate-in-page": ([row(200), row(200)], 201),
            }[case]

    if case == "complete":
        assert [r.id for r in query_rows(Oper, None, "test")] == list(range(201))
    else:
        with pytest.raises(Blocked):
            list(query_rows(Oper, None, "test"))


def test_api_response_contract():
    from app.plugins.watchedcleanup import WatchedCleanup

    plugin = WatchedCleanup()
    plugin.init_plugin()
    routes = {route["path"]: route for route in plugin.get_api()}
    status = plugin.run_status()
    data = status.model_dump()
    assert set(data) == {"success", "message", "data"}
    assert data == {"success": True, "message": "", "data": {"running": False, "queued": False, "error": ""}}
    assert routes["/run-status"]["response_model"].model_validate(data).model_dump() == data
    assert (
        routes["/run-once"]["response_model"]
        .model_validate({"success": True, "message": "queued", "data": {"queued": True}})
        .data.queued
    )
    assert all(route["dependencies"] for route in routes.values())
    plugin.stop_service()


def test_unsupported_host_has_no_unsafe_mutation_fallback(monkeypatch):
    from app.plugins.watchedcleanup import moviepilot
    from app.plugins.watchedcleanup.storage import Blocked

    monkeypatch.setattr(moviepilot.SyncSubscriptionMutationService, "update", lambda *_args, **_kwargs: None)
    with pytest.raises(Blocked, match="V3.3.1"):
        moviepilot.MoviePilot(None)
