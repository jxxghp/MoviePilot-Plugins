"""Cloudflare IP优选插件在获取最新版本失败时的回退下载地址。"""

from unittest.mock import Mock

import pytest

from app.plugins import cloudflarespeedtest as plugin_module

# 不以 Test 结尾的别名，避免被 pytest 当作测试类收集
PluginClass = plugin_module.CloudflareSpeedTest


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    """隔离 GitHub API、系统判断与安装动作，只记录拼出的下载地址。"""
    plugin = object.__new__(PluginClass)
    plugin._cf_path = str(tmp_path / "CloudflareSpeedTest")
    plugin._re_install = False
    plugin._version = None
    monkeypatch.setattr(
        PluginClass,
        "_CloudflareSpeedTest__get_release_version",
        staticmethod(lambda: None),
    )
    module = PluginClass.__module__
    monkeypatch.setattr(f"{module}.SystemUtils.is_windows", staticmethod(lambda: False))
    monkeypatch.setattr(f"{module}.SystemUtils.is_macos", staticmethod(lambda: False))
    monkeypatch.setattr(f"{module}.SystemUtils.execute", staticmethod(lambda _cmd: "x86_64"))
    install = Mock(return_value=(True, "installed"))
    monkeypatch.setattr(plugin, "_CloudflareSpeedTest__os_install", install)
    return plugin, install


def test_release_lookup_failure_falls_back_to_last_run_version(plugin):
    """GitHub 版本获取失败时，应使用上次运行版本拼接下载地址，而不是 None。"""
    plugin, install = plugin
    plugin._version = "v2.3.4"

    plugin._CloudflareSpeedTest__check_environment()

    download_url, cf_file_name, release_version, _ = install.call_args.args
    assert release_version == "v2.3.4"
    assert download_url == (
        "https://github.com/XIU2/CloudflareSpeedTest/releases/download/v2.3.4/cfst_linux_amd64.tar.gz"
    )


def test_release_lookup_failure_without_version_uses_cfst_asset_release(plugin):
    """无已存版本时的默认版本须发布了 cfst_* 资产（v2.2.2 只有 CloudflareST_*）。"""
    plugin, install = plugin

    plugin._CloudflareSpeedTest__check_environment()

    download_url, _, release_version, _ = install.call_args.args
    assert release_version == "v2.3.4"
    assert download_url.endswith("/v2.3.4/cfst_linux_amd64.tar.gz")
