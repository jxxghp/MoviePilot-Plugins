"""签到结果的统一结构、通知模板声明、通知样式开关和 V3 版本依赖契约。"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.plugins.autosignin import AutoSignIn
from app.plugins.autosignin.notification import build_notification_content, build_notification_types
from app.plugins.autosignin.result import SiteResult, merge_failure_messages


def _parse_group_lines(text: str) -> list[tuple[str, str]]:
    """按行解析分组段落中的“原因：站点列表”条目。"""
    return [tuple(line.split("：", 1)) for line in text.splitlines()]


@pytest.mark.parametrize("action", ["签到", "登录"])
def test_notification_counts_groups_and_retry(action):
    """业务结果分组、紧凑统计表和重试标记独立，不需要知道任何投递渠道。"""
    results = [SiteResult("成功站", "奖励 10", True, True),
               SiteResult("保号站", "登录成功，签到未确认", False, True),
               SiteResult("失败站", "Cookie已失效", False)]
    content = build_notification_content("2026-10-14", action, results, 5, [1, 3], [1, 2, 3])
    success_label = "确认签到" if action == "签到" else "确认登录"
    mode_label = "自动签到" if action == "签到" else "模拟登录"
    login_label = "仅确认登录 · 签到未确认" if action == "签到" else "仅确认登录访问"

    assert content.title == f"站点自动{action}"
    expected_fields = [
        ("日期", "2026-10-14"),
        ("方式", mode_label),
        ("已选", "5 个"),
        ("本次", "3 个"),
    ]
    # 签到结果单独显示「登录成功」，并明确「仅登录·签到未确认」只统计登录成功但未确认签到的站点。
    if action == "签到":
        expected_fields.append(("登录成功", "2 个"))
    expected_fields += [
        (success_label, "1 个"),
        ("仅登录·签到未确认" if action == "签到" else "仅登录", "1 个"),
        ("失败", "1 个"),
        ("下次执行", "2 个"),
    ]
    assert [(field.label, field.value) for field in content.fields] == expected_fields
    assert all(field.full_width is False for field in content.fields)
    assert [(block.title, block.collapsed) for block in content.blocks] == [
        ("登录或访问失败 · 1", False),
        (f"{login_label} · 1", True),
        (f"{success_label}成功 · 1", True),
    ]
    texts = [block.text or "" for block in content.blocks]
    assert _parse_group_lines(texts[0]) == [("Cookie / Token / 登录状态异常", "失败站 ↻")]
    assert _parse_group_lines(texts[1]) == [("登录成功，签到未确认", "保号站")]
    assert _parse_group_lines(texts[2]) == [("奖励 10", "成功站 ↻")]
    assert sum(text.count("↻") for text in texts) == 2
    expected_footer = "仅登录不计入签到成功。↻ 表示下次执行。" if action == "签到" else "本次执行为登录保号。↻ 表示下次执行。"
    assert content.footer == expected_footer

    no_retry = build_notification_content("2026-10-14", action, results, 5, [], [1, 2, 3])
    assert no_retry.footer == ("仅登录不计入签到成功。" if action == "签到" else "本次执行为登录保号。")


def test_external_results_are_raw_data_in_universal_payload():
    """插件保留站点文本原意，转义和渠道语法由宿主完成。"""
    from app.schemas.notification import NotificationTextFormat

    result = SiteResult("<script>*站_点*", "<!channel> [链接](https://bad.example) **成功**", False)
    content = build_notification_content("2026-10-14", "签到", [result], 1, [], [1])
    assert len(content.blocks) == 1
    assert content.blocks[0].text == f"{result.message}：{result.site_name}"
    assert set(content.to_dict()) == {"title", "blocks", "fields", "footer"}

    html = content.render(NotificationTextFormat.RICH_HTML)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<!channel>" not in html and "&lt;!channel&gt;" in html
    markdown = content.render(NotificationTextFormat.MARKDOWN)
    assert "<script>" not in markdown and "[链接](https://bad.example)" not in markdown
    mrkdwn = content.render(NotificationTextFormat.MRKDWN)
    assert "<!channel>" not in mrkdwn and "&lt;!channel&gt;" in mrkdwn


def test_large_report_prioritizes_failures_and_keeps_every_site():
    """全部站点进入同一份内容，超长折叠段由宿主降级分段且不丢任何站点。"""
    from app.adapters.external.telegram import telegram_notification_rich_source
    from app.modules.telegram.telegram import Telegram
    from app.schemas.message import Message

    success = [SiteResult(f"成功站{index}", "奖励 " * 5000, True) for index in range(40)]
    failure = SiteResult("失败站", "失败 " * 5000, False)
    content = build_notification_content("2026-10-14", "签到", success + [failure], 41, [40], list(range(41)))
    field_map = {field.label: field.value for field in content.fields}
    assert field_map["确认签到"] == "40 个"
    assert field_map["失败"] == "1 个"
    assert len(content.blocks) == 2
    assert content.blocks[0].title == "登录或访问失败 · 1" and content.blocks[0].collapsed is False
    assert content.blocks[1].title == "确认签到成功 · 40" and content.blocks[1].collapsed is True
    failed_reason, failed_names = _parse_group_lines(content.blocks[0].text)[0]
    success_reason, success_names = _parse_group_lines(content.blocks[1].text)[0]
    assert failed_names == "失败站 ↻"
    assert all(f"成功站{index}" in success_names for index in range(40))
    assert failed_reason.endswith("…") and success_reason.endswith("…")

    # 单段超过宿主折叠引用字节上限与单条消息上限时自动降级分段，全部站点名完整保留。
    huge_success = [SiteResult(f"超长站点{index:03d}", f"签到奖励明细第{index:03d}项" * 3, True) for index in range(450)]
    huge_content = build_notification_content(
        "2026-10-14", "签到", huge_success + [failure], 451, [450], list(range(451))
    )
    message = Message(title="【站点自动签到】", text="原有完整结果", rich_content=huge_content)
    source, fmt = telegram_notification_rich_source(message)
    assert source is not None and fmt == "html"
    chunks = Telegram._build_rich_message_chunks(source, fmt)
    body = "".join(chunk["html"] for chunk in chunks)
    assert "<blockquote expandable>" not in body
    assert len(chunks) > 1
    assert "失败站 ↻" in body
    assert all(f"超长站点{index:03d}" in body for index in range(450))


def test_same_reason_is_grouped_before_display_truncation():
    """相同原因只出现一次，长原因显示前缀相同时也不能误合并不同结果。"""
    reasons = ["Cookie已失效", "Cookie已失效", "相同前缀" * 80 + "原因一", "相同前缀" * 80 + "原因二"]
    results = [SiteResult(f"站点{index}", reason, False) for index, reason in enumerate(reasons)]
    content = build_notification_content("2026-10-16", "签到", results, 4, [0], list(range(4)))
    assert len(content.blocks) == 1
    lines = _parse_group_lines(content.blocks[0].text)
    assert len(lines) == 3
    assert lines[0] == ("Cookie / Token / 登录状态异常", "站点0 ↻、站点1")
    assert lines[1][0].endswith("…") and lines[1][1] == "站点2"
    assert lines[2][0].endswith("…") and lines[2][1] == "站点3"


@pytest.mark.parametrize("signin,login,expected,category", [
    ("签到失败，未配置站点地址或Cookie", "模拟登录失败，未配置站点地址或Cookie", "未配置站点地址或Cookie", "站点配置缺失"),
    ("签到失败，状态码：466！", "模拟登录失败，状态码：466！", "状态码：466！", "HTTP 状态异常（466）"),
    ("签到失败，无法打开网站！", "模拟登录失败，无法打开网站！", "无法打开网站！", "网络连接失败"),
    ("签到失败，未识别到登录状态", "模拟登录失败，未识别到登录状态", "未识别到登录状态", "Cookie / Token / 登录状态异常"),
    ("签到失败，Cookie已失效", "模拟登录失败，Cookie已失效", "Cookie已失效", "Cookie / Token / 登录状态异常"),
    ("签到失败，状态码：404！", "模拟登录失败，未识别到登录状态", "状态码：404！；未识别到登录状态", "Cookie / Token / 登录状态异常"),
    ("签到失败，未识别到登录状态", "模拟登录失败，Cookie已失效", "未识别到登录状态；Cookie已失效", "Cookie / Token / 登录状态异常"),
    ("签到失败： 状态码：466！", "模拟登录失败，状态码：466", "状态码：466！", "HTTP 状态异常（466）"),
])
def test_failure_reasons_merge_without_action_prefixes(signin, login, expected, category):
    """原始结果只去重实际错误，通知另按语义分类，两种合同独立验证。"""
    assert merge_failure_messages(signin, login) == expected
    combined = SiteResult("测试站", f"{signin}；{login}", False)
    content = build_notification_content("2026-10-18", "签到", [combined], 1, [1], [1])
    assert _parse_group_lines(content.blocks[0].text) == [(category, "测试站 ↻")]


def test_old_and_new_failure_messages_share_one_reason_group():
    """旧历史中的双动作前缀和当前简洁原因在通知中归入同一组。"""
    results = [SiteResult("旧站", "签到失败，Cookie已失效；模拟登录失败，Cookie已失效", False),
               SiteResult("新站", "签到失败，Cookie已失效", False)]
    content = build_notification_content("2026-10-18", "签到", results, 2, [1], [1, 2])
    assert _parse_group_lines(content.blocks[0].text) == [
        ("Cookie / Token / 登录状态异常", "旧站 ↻、新站"),
    ]


def test_47_site_report_has_compact_groups_and_native_telegram_hierarchy():
    """按反馈中的 47 站经过真实转换器，验证紧凑表、可折叠引用、页脚和全部名称。"""
    import json
    from pathlib import Path

    from app.adapters.external.telegram import telegram_notification_rich_source
    from app.modules.telegram.telegram import Telegram
    from app.schemas.message import Message
    from app.schemas.types import NotificationChannel

    rows = json.loads((Path(__file__).parent / "fixtures/notification_47.json").read_text())
    results = [SiteResult(row["name"], row["message"], row["success"], row["logged_in"]) for row in rows]
    content = build_notification_content("2026-10-16", "签到", results, 47, list(range(9)), list(range(47)))
    assert len(content.fields) == 9
    field_map = {field.label: field.value for field in content.fields}
    assert field_map["登录成功"] == f"{sum(1 for row in rows if row['logged_in'])} 个"
    assert field_map["仅登录·签到未确认"] == (
        f"{sum(1 for row in rows if row['logged_in'] and not row['success'])} 个")
    assert [(block.title, block.collapsed) for block in content.blocks] == [
        ("登录或访问失败 · 9", False),
        ("仅确认登录 · 签到未确认 · 10", True),
        ("确认签到成功 · 28", True),
    ]
    failed_lines = _parse_group_lines(content.blocks[0].text)
    login_lines = _parse_group_lines(content.blocks[1].text)
    success_lines = _parse_group_lines(content.blocks[2].text)
    assert dict(failed_lines)["Cookie / Token / 登录状态异常"] == "我堡 ↻、藏宝阁 ↻、冬樱 ↻、烧包乐园 ↻、1PTBA ↻、铂金学院 ↻、AGSVPT ↻"
    assert len(login_lines) == 1 and login_lines[0][0] == "登录成功，签到未确认"
    assert len(success_lines) == 1 and success_lines[0][0] == "签到成功"

    message = Message(title="【站点自动签到】", text="原有完整结果", rich_content=content,
                      link="https://example.com/#/plugins?tab=installed&id=AutoSignIn")
    chunks = Telegram._build_rich_message_chunks(*telegram_notification_rich_source(message))
    body = "".join(chunk["html"] for chunk in chunks)
    assert "<h3>站点自动签到</h3>" in body
    assert "<h2>" not in body
    assert "<table bordered striped compact>" in body
    assert body.count("<blockquote expandable>") == 2
    assert "<footer>仅登录不计入签到成功。↻ 表示下次执行。</footer>" in body
    assert '<a href="https://example.com/#/plugins?tab=installed&amp;id=AutoSignIn">查看详情</a>' in body
    assert "&lt;a href" not in body
    assert all(row["name"] in body for row in rows)
    assert Message.model_validate_json(message.model_dump_json()).rich_content == content

    # 其他渠道 Markdown / Mrkdwn 和纯文本同样可读且完整保留所有站点名。
    for channel in (NotificationChannel.Feishu, NotificationChannel.Slack):
        rendered = message.channel_text(channel)
        assert rendered is not None
        assert "登录或访问失败" in rendered
        assert all(row["name"] in rendered for row in rows)
    plain = content.plain_text()
    assert "仅登录不计入签到成功。↻ 表示下次执行。" in plain
    assert all(row["name"] in plain for row in rows)


def test_notification_types_declaration_is_pure_and_valid():
    """通知类型声明不依赖运行态或外部服务，样本变量与结构化内容均满足宿主契约。"""
    from app.adapters.external.telegram import telegram_notification_rich_source
    from app.application.messaging.template.plugin import validate_plugin_template_vars
    from app.modules.telegram.telegram import Telegram
    from app.runtime.extensions.plugin.projection import PluginProjection
    from app.schemas.message import Message
    from app.sdk.notification import NotificationContent, PluginNotificationSample, PluginNotificationType

    plugin = object.__new__(AutoSignIn)
    declared = plugin.get_notification_types()
    assert declared == build_notification_types()
    assert [item.type for item in declared] == ["signin", "login"]

    expected_keys = {"day", "action", "total", "executed", "succeeded", "login_succeeded",
                     "login_only", "failed", "retry_count"}
    for item in declared:
        assert isinstance(item, PluginNotificationType)
        assert isinstance(item.sample, PluginNotificationSample)
        assert item.sample.title and item.sample.text
        assert isinstance(item.sample.content, NotificationContent)
        assert set(item.sample.variables) == expected_keys
        assert validate_plugin_template_vars(item.sample.variables) == item.sample.variables
        msg = Message(title=item.sample.title, text=item.sample.text, rich_content=item.sample.content)
        source, fmt = telegram_notification_rich_source(msg)
        assert source is not None and fmt == "html"
        chunks = Telegram._build_rich_message_chunks(source, fmt)
        html = "".join(chunk["html"] for chunk in chunks)
        assert "<table bordered striped compact>" in html
        assert "<blockquote expandable>" in html
        assert "<footer>" in html

    projection = PluginProjection({"AutoSignIn": plugin})
    entries = projection.notification_types()
    assert len(entries) == 1
    assert entries[0].plugin_id == "AutoSignIn"
    assert [item.type for item in entries[0].types] == ["signin", "login"]


@pytest.mark.parametrize("rich_enabled", [True, False])
@pytest.mark.parametrize("action,expected_notice_type,site_method", [
    ("签到", "signin", "signin_site"),
    ("登录", "login", "login_site"),
])
def test_execution_keeps_plain_fallback_and_one_broadcast(monkeypatch, rich_enabled, action, expected_notice_type, site_method):
    """只广播一次，保留完整旧正文，始终传递模板参数，关闭开关时不提供结构化内容。"""
    from app.application.messaging.template.plugin import validate_plugin_template_vars

    plugin = object.__new__(AutoSignIn)
    plugin._notify = True
    plugin._rich_notify = rich_enabled
    plugin._clean = False
    plugin._auto_cf = 0
    plugin._retry_keyword = "失败"
    for method in ("post_message", "save_data", "update_config", "_clean_history"):
        monkeypatch.setattr(plugin, method, Mock())
    monkeypatch.setattr(plugin, "get_data", Mock(return_value=None))
    monkeypatch.setattr(plugin, "_AutoSignIn__custom_sites", Mock(return_value=[]))
    monkeypatch.setattr("app.plugins.autosignin.SitesHelper", lambda: SimpleNamespace(
        get_indexers=lambda: [{"id": 1, "name": "站点一"}]))
    result_msg = "签到成功" if action == "签到" else "登录成功"
    monkeypatch.setattr(plugin, site_method, Mock(return_value=SiteResult("站点一", result_msg, True, True)))
    plugin._AutoSignIn__do(datetime(2026, 10, 14), action, [1])
    plugin.post_message.assert_called_once()
    kwargs = plugin.post_message.call_args.kwargs
    if action == "签到":
        assert kwargs["text"] == (
            "全部签到数量: 1 \n本次签到数量: 1 \n下次签到数量: 0 \n"
            "登录成功: 1 \n"
            "确认签到成功: 1 \n仅登录·签到未确认: 0 \n登录或访问失败: 0 \n【站点一】签到成功"
        )
    else:
        assert kwargs["text"] == (
            "全部登录数量: 1 \n本次登录数量: 1 \n下次登录数量: 0 \n"
            "确认登录成功: 1 \n登录或访问失败: 0 \n【站点一】登录成功"
        )
    assert kwargs["notice_type"] == expected_notice_type
    assert kwargs["template_vars"] == {
        "day": "2026-10-14",
        "action": action,
        "total": 1,
        "executed": 1,
        "succeeded": 1,
        "login_succeeded": 1,
        "login_only": 0,
        "failed": 0,
        "retry_count": 0,
    }
    assert validate_plugin_template_vars(kwargs["template_vars"]) == kwargs["template_vars"]
    assert ("rich_content" in kwargs) == rich_enabled


@pytest.mark.parametrize("config,expected", [({"notify": True}, True), ({"rich_notify": False}, False), ({}, True)])
def test_style_switch_default_configuration_and_persistence(monkeypatch, config, expected):
    """升级缺少开关的旧配置默认启用，用户关闭后持久化，重新初始化不泄漏旧状态。"""
    plugin = object.__new__(AutoSignIn)
    plugin._rich_notify = False
    for method in ("stop_service", "update_config"):
        monkeypatch.setattr(plugin, method, Mock())
    monkeypatch.setattr(plugin, "_AutoSignIn__custom_sites", Mock(return_value=[]))
    monkeypatch.setattr("app.plugins.autosignin.SiteOper", lambda: SimpleNamespace(list_order_by_pri=lambda: []))
    plugin.init_plugin(config)
    assert plugin._rich_notify is expected
    if config:
        assert plugin.update_config.call_args.args[0]["rich_notify"] is expected


def test_form_exposes_enabled_style_switch(monkeypatch):
    """配置表单提供默认开启的优化通知样式开关。"""
    plugin = object.__new__(AutoSignIn)
    monkeypatch.setattr(plugin, "_AutoSignIn__custom_sites", Mock(return_value=[]))
    monkeypatch.setattr("app.plugins.autosignin.SiteOper", lambda: SimpleNamespace(list_order_by_pri=lambda: []))
    form, defaults = plugin.get_form()

    def models(nodes):
        """提取声明式表单字段供契约断言。"""
        return [node.get("props", {}).get("model") for node in nodes] + [
            value for node in nodes for value in models(node.get("content", []))]

    assert "rich_notify" in models(form)
    assert defaults["rich_notify"] is True


def test_v3_metadata_requires_next_backend_version_and_preserves_v2():
    """V3 与 V2 可独立发布补丁，版本历史和各自宿主兼容范围必须保持一致。"""
    import json
    from pathlib import Path
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version

    root = Path(__file__).resolve().parents[3]
    v3 = json.loads((root / "package.v3.json").read_text())["AutoSignIn"]
    v2 = json.loads((root / "package.v2.json").read_text())["AutoSignIn"]
    assert AutoSignIn.plugin_version == v3["version"]
    assert Version(v3["version"]).major == 3
    assert f'v{v3["version"]}' in v3["history"]
    assert v3["system_version"] == ">=3.3.6"
    requirement = SpecifierSet(v3["system_version"])
    assert "3.1.5" not in requirement
    assert "3.3.5" not in requirement
    assert "3.3.6" in requirement
    assert "3.3.7" in requirement
    assert Version(v2["version"]).major == 2 and v2["v3"] is True
    assert v2["system_version"] == "<=3.1.5"
    legacy_requirement = SpecifierSet(v2["system_version"])
    assert "2.2.1" in legacy_requirement
    assert "3.1.5" in legacy_requirement
    assert "3.1.6" not in legacy_requirement
    assert f'v{v2["version"]}' in v2["history"]


def test_old_v3_can_install_v2_compatible_entry(monkeypatch):
    """旧版 V3 可选择兼容 V2，新版要求支持插件通知模板与结构化排版的宿主。"""
    import json
    from pathlib import Path

    from packaging.version import Version

    from app.adapters.external.plugin import client as client_module
    from app.adapters.external.plugin.client import PluginMarketTransport

    root = Path(__file__).resolve().parents[3]
    indexes = {generation: json.loads((root / f"package.{generation}.json").read_text())
               for generation in ("v2", "v3")}
    monkeypatch.setattr(client_module, "get_runtime_setting",
                        lambda key, default=None: "v3" if key == "VERSION_FLAG" else default)
    monkeypatch.setattr(PluginMarketTransport, "get_current_system_version",
                        staticmethod(lambda: Version("3.1.5")))
    transport = PluginMarketTransport()
    monkeypatch.setattr(transport, "get_plugins",
                        lambda _repo, package_version=None: indexes.get(package_version, {}))
    assert transport.get_plugin_package_version("AutoSignIn", "https://github.com/jxxghp/MoviePilot-Plugins",
                                                package_version="v2") == "v2"
    assert transport.check_plugin_install_compatibility(indexes["v2"]["AutoSignIn"])[0]
    assert not transport.check_plugin_install_compatibility(indexes["v3"]["AutoSignIn"])[0]
    monkeypatch.setattr(PluginMarketTransport, "get_current_system_version",
                        staticmethod(lambda: Version("3.3.5")))
    assert not transport.check_plugin_install_compatibility(indexes["v2"]["AutoSignIn"])[0]
    assert not transport.check_plugin_install_compatibility(indexes["v3"]["AutoSignIn"])[0]
    monkeypatch.setattr(PluginMarketTransport, "get_current_system_version",
                        staticmethod(lambda: Version("3.3.6")))
    assert transport.check_plugin_install_compatibility(indexes["v3"]["AutoSignIn"])[0]
