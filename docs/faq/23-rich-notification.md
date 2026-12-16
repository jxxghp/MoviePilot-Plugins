# 23. 如何在插件中发送富文本通知并接入通知模板？

返回 [README](../../README.md) | [FAQ 索引](../FAQ.md)

从 **MoviePilot v3.3.6** 开始，插件可以通过 `app.sdk.notification` 构造渠道无关的结构化通知，由主程序按各渠道能力自动排版。插件还可以声明通知类型，让用户在通知模板设置页中按插件和 `notice.type` 自定义样式并实时预览。

结构化通知不绑定媒体信息。插件可以自行决定是否附带封面图，不要在插件代码里手工拼接 Telegram HTML 或各渠道的 Markdown 语法。

参考实现见官方插件 [AutoSignIn（站点自动签到）](../../plugins.v3/autosignin/notification.py)。

## 1. 所需最低主程序版本

本能力需要 **MoviePilot v3.3.6 及以上**。

- 推荐在 `package.v3.json` 中按 [限定主系统版本](./18-limit-moviepilot-version.md) 声明 `"system_version": ">=3.3.6"`，直接导入 `app.sdk.notification`。
- 如果插件还需要继续支持低于 v3.3.6 的旧主程序，可以在运行时捕获 `ImportError` 并检查 `ContentType.PluginMessage`，旧宿主回退为普通 `title` 和 `text` 发送（见第 6 节）。

## 2. 完整示例

下面的示例展示如何发送带成对字段、外部链接、折叠段落和页脚的结构化通知，并声明供设置页预览的通知类型。

```python
from typing import List

from app.sdk.notification import (
    ContentType,
    NotificationBlock,
    NotificationContent,
    NotificationField,
    NotificationLink,
    PluginNotificationSample,
    PluginNotificationType,
)
from app.sdk.plugin import _PluginBase
from app.schemas.types import MessageType


class DigestDemo(_PluginBase):
    plugin_name = "摘要演示"

    def send_daily_summary(self, scanned: int, updated: int, detail_text: str) -> None:
        content = NotificationContent(
            title="每日同步完成",
            fields=[
                NotificationField("扫描", f"{scanned} 项"),
                NotificationField("更新", f"{updated} 项"),
                NotificationField("状态", "全部正常", full_width=True),
            ],
            links=[NotificationLink("项目主页", "https://example.com/status")],
            blocks=[
                NotificationBlock(title="执行明细", text=detail_text, collapsed=True),
            ],
            footer=f"来源：{self.plugin_name}",
        )
        self.post_message(
            mtype=MessageType.Plugin,
            title="每日同步完成",
            text=content.plain_text(),
            rich_content=content,
            notice_type="daily_summary",
            template_vars={"scanned": scanned, "updated": updated},
        )

    def get_notification_types(self) -> List[PluginNotificationType]:
        sample_content = NotificationContent(
            title="每日同步完成",
            fields=[
                NotificationField("扫描", "12 项"),
                NotificationField("更新", "3 项"),
                NotificationField("状态", "全部正常", full_width=True),
            ],
            links=[NotificationLink("项目主页", "https://example.com/status")],
            blocks=[NotificationBlock(title="执行明细", text="已同步 3 条新记录", collapsed=True)],
            footer=f"来源：{self.plugin_name}",
        )
        return [
            PluginNotificationType(
                type="daily_summary",
                name="每日同步汇总",
                description="定时同步结束后发送结果汇总",
                sample=PluginNotificationSample(
                    title="每日同步完成",
                    text=sample_content.plain_text(),
                    content=sample_content,
                    variables={"scanned": 12, "updated": 3},
                ),
            )
        ]
```

如果通知与媒体记录相关，可以在 `post_message` 中一并传入 `mediainfo`、`meta` 和 `image`，并在 `PluginNotificationSample` 中设置 `media_scene`（取 `ContentType.OrganizeSuccess`、`DownloadAdded`、`SubscribeAdded` 或 `SubscribeComplete` 之一）。预览时主程序会自动借用该场景最近一条真实记录的媒体变量，若示例未自填 `image` 还会自动带出该记录的封面图。

## 3. 各渠道的显示效果

插件只需提交一份 `NotificationContent`，主程序按渠道能力完成转义与排版。固定顺序为标题、字段、链接、段落、页脚。

| 渠道类型 | 渲染效果 |
| --- | --- |
| Telegram（Rich Message） | 安全 HTTP(S) 封面置于顶部，无分节卡片使用 `<h3>` 标题（含分节长报告保留 `<h2>` + `<h3>`），连续短字段两两并排显示为 `<table bordered striped compact>`，`full_width=True` 与落单字段占满整行，链接放在表格末行，`collapsed=True` 渲染为 `<blockquote expandable>`，页脚使用 `<footer>` 灰字显示。超出单块安全体积的折叠段会自动降级为可分段段落。 |
| 飞书卡片、企业微信机器人、Discord、钉钉、VoceChat、QQ Bot | 标题由渠道原生显示，字段按 `**标签**：值` 逐行展示，链接转为可点击 Markdown 链接，段落与页脚依次输出并自动转义特殊字符。 |
| Slack、Synology Chat | 字段按 `*标签*：值` 展示，链接转为 `<url\|标签>`，段落与页脚按 `mrkdwn` 语法转义输出。 |
| 企业微信应用、微信 ClawBot、WebPush、通知中心、消息历史 | 使用 `message.text`（推荐用 `content.plain_text()` 生成，省略 `text` 时宿主也会自动补齐），不含任何 HTML 或 Markdown 标记。 |

字段值与链接由宿主统一转义，阻断 `@` 群体提醒与语法注入。`NotificationLink` 只接受不含凭据、空白和控制字符的 `http://` 或 `https://` 地址，非法地址在构造时直接抛出 `ValueError`。

## 4. 模板变量与两级覆盖

只有 `post_message` 传入合法 `notice_type`（匹配 `^[a-z][a-z0-9_]{0,31}$`）的通知才会进入插件通知模板。带附件、原图（`native_image=True`）或交互回复的消息不套用模板。

用户在主程序「消息与交互 -> 通知模板 -> 插件通知」中可配置两级模板，发送时按插件覆盖优先逐字段合并。

- `pluginMessage` 为通用插件模板。
- `pluginMessage:<源插件ID>` 为单个插件的独立覆盖。分身实例自动归属源插件 ID。
- 不同通知类型不单独占配置键，模板内通过 `{% if notice.type == 'daily_summary' %}` 分支。

模板可用变量如下。

- `notice` 对象包含 `title`、`text`、`content_title`、`image`、`link`、`plugin_id`、`instance_id`、`plugin_name`、`type`、`fields`、`links`、`blocks`、`footer`，缺失文字统一为空字符串。
- 传入 `mediainfo` 或 `meta` 时，与系统场景一致提供 `title_year`、`season_fmt`、`backdrop`、`poster`、`__mediainfo__` 等媒体变量。
- `template_vars` 中的键会暴露到模板顶层，必须为合法标识符，不能以下划线开头或占用保留名（如 `notice`、`message`、`meta`、`mediainfo`、`instance_name` 等），取值只能是纯 JSON 标量、列表或字典。传入 `template_vars` 时必须同时传 `notice_type`。

注意两项行为规则。

- 仅自定义 `title` 时保留结构化内容并同步替换结构化标题。
- 自定义 `text` 或 `rich_message` 后，该条通知不再使用结构化内容。如果用户只改写了 `rich_message`（Telegram 富文本），飞书、Slack 等其他渠道也会随之回退到普通正文。

## 5. Telegram 封面与声明钩子要求

- **Telegram 封面地址**：结构化通知带 `image` 且 `native_image=False` 时，宿主直接把安全的 `http(s)` 地址写入 `<img src>`，由 Telegram 服务器拉取，宿主不代为下载上传。封面地址无法被 Telegram 服务器访问时，Telegram 会返回 400 拒绝整条富文本消息。单段富文本且纯文本不超过 4096 字时主程序会自动降级为纯文本重发（表格等样式丢失），超出时整条发送失败。内网地址或本地图片需要原图展示时，请改用 `native_image=True`。
- **`get_notification_types()` 必须是纯声明**：主程序会在打开通知模板设置页或构建目录时调用该钩子，且不要求插件处于启用状态。方法内不得请求网络、读取数据库、访问下载器或依赖初始化后的运行时状态，单个插件抛异常会被隔离并跳过。

## 6. 兼容低于 v3.3.6 主程序的写法

如果插件不希望把 `system_version` 提高到 `>=3.3.6`，可以在发送和声明入口做能力探测，旧主程序继续走纯文本发送。

```python
try:
    from app.sdk.notification import ContentType, NotificationContent, NotificationField
except ImportError:
    ContentType = None
    NotificationContent = None
    NotificationField = None


def supports_rich_plugin_notice() -> bool:
    return ContentType is not None and hasattr(ContentType, "PluginMessage")
```

声明 `system_version: ">=3.3.6"` 的插件无需保留这套探测代码，直接导入 `app.sdk.notification` 即可。
