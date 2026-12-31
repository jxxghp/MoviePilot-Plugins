"""BugReporter 依赖版本范围回归测试。"""

from pathlib import Path

import pytest

from app.adapters.system.plugin.manifest import load_dependency_manifest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins.v2" / "bugreporter"


@pytest.mark.parametrize(
    ("version", "allowed"),
    [("2.44.0", True), ("3.0.0rc1", False), ("3.0.2", False)],
)
def test_sentry_sdk_version_range(version, allowed):
    """sentry-sdk 3.x 移除了 send_default_pii，依赖范围只能接受仍支持该参数的 2.x。"""
    manifest = load_dependency_manifest(PLUGIN_DIR)
    requirement = next(
        item for item in manifest.dependencies
        if item.name.replace("_", "-") == "sentry-sdk"
    )

    assert requirement.specifier.contains(version, prereleases=True) is allowed
