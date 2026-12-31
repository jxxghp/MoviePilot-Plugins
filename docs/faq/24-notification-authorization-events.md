# 24. 如何跟踪通知投递并参与渠道授权审批？

返回 [README](../../README.md) | [FAQ 索引](../FAQ.md) | [V3 开发指南](../Plugin_Development.md)

要确认渠道是否接收了一条通知，订阅 `NotificationSent` 并检查 `status`。要在发送或审批前
执行规则，订阅对应的链式事件。已有的[自定义推送渠道](./01-extend-notification-channel.md)
仍可使用 `EventType.NoticeMessage`。

这六个事件由 [MoviePilot #8091](https://github.com/jxxghp/MoviePilot/pull/8091) 引入，
已发布的 `v3.3.10` 标签尚未包含它们。插件依赖这些事件时，请按首个包含该功能的正式版本
在 `package.v3.json` 中[声明最低宿主版本](./18-limit-moviepilot-version.md)。
如需兼容旧版，先检查事件枚举是否存在，再导入新模型并注册处理器，避免插件在加载时出错。

## 1. 选择事件

| 事件 | `event.event_data` 的类型 | 触发时机 |
| --- | --- | --- |
| `ChainEventType.NotificationIntercept` | `NotificationInterceptEventData` | 普通通知按路由发送前 |
| `EventType.NotificationPrepared` | `NotificationEventData` | 路由准备、入队、被接管或取消时 |
| `EventType.NotificationSent` | `NotificationEventData` | 一次投递尝试结束后 |
| `ChainEventType.ChannelAuthorizationIntercept` | `ChannelAuthorizationInterceptEventData` | 登记申请、批准或增权前 |
| `EventType.ChannelAuthorizationRequested` | `ChannelAuthorizationEventData` | 显式申请提交后，包括复用已有成员记录 |
| `EventType.ChannelAuthorizationChanged` | `ChannelAuthorizationEventData` | 审批、调权或删除提交后 |

广播提供结果快照，修改快照不会改变宿主状态。链式处理器按 `priority` 从小到大依次执行，
直接修改 `event.event_data`。宿主会隔离处理器异常，否决操作须显式设置 `cancel = True`。
处理器应快速、幂等，保留前面处理器的取消决定和已收窄的范围。

以下示例基于[开发指南中的最小插件](../Plugin_Development.md#4-最小可运行插件)。
将导入放在模块顶部，后两节的方法按需加入 `MyPlugin` 类。

```python
from app.schemas.types import ChainEventType, EventType
from app.sdk.events import (
    ChannelAuthorizationEventData,
    ChannelAuthorizationInterceptEventData,
    Event,
    NotificationEventData,
    NotificationInterceptEventData,
    eventmanager,
)
from app.sdk.logging import logger
```

## 2. 改写普通通知并跟踪投递结果

一条通知可以发往多条路由，每条路由分别产生事件。立即发送通常先报告 `prepared`，再报告发送结果。
延迟发送会额外报告 `queued`，直到出队尝试发送后才报告结果。持久投递恢复时可能复用预处理结果，
同一路由也可能重试，不能假设两个广播一一对应。

| 事件 | `status` | `success` | 含义 |
| --- | --- | --- | --- |
| `NotificationPrepared` | `prepared` / `queued` | `None` | 路由已准备 / 已入队，尚无投递结果 |
| `NotificationPrepared` | `handled` | `None` | 插件已接管，宿主不再发送该路由 |
| `NotificationPrepared` | `cancelled` | `False` | 拦截器已取消该路由，宿主不再发送 |
| `NotificationSent` | `confirmed` | `True` | 至少一段获渠道确认，其余分段已确认或跳过 |
| `NotificationSent` | `sent` | `None` | 发送调用已返回，没有分段回执 |
| `NotificationSent` | `unknown` | `None` | 存在结果未知的分段 |
| `NotificationSent` | `skipped` | `None` | 所有分段均跳过 |
| `NotificationSent` | `failed` | `False` | 发送异常、显式返回 `False` 或分段失败，`error` 固定为 `delivery_failed` |

分段汇总时，失败优先于未知，未知优先于确认。只有 `success is True` 表示渠道已确认，
无法据此判断用户是否已读。统计失败次数请检查 `status == "failed"`，以免把取消也计入失败。

```python
@eventmanager.register(ChainEventType.NotificationIntercept, priority=20)
def filter_notification(self, event: Event) -> None:
    """
    仅在测试渠道取消调试通知，并统一日报标题。
    """
    data: NotificationInterceptEventData = event.event_data
    if not self.get_state() or data.cancel or data.source != "测试机器人":
        return
    if data.title == "调试通知":
        data.cancel = True
    elif data.title == "日报":
        data.title = "每日摘要"


@eventmanager.register([EventType.NotificationPrepared, EventType.NotificationSent])
def observe_notification(self, event: Event) -> None:
    """
    记录每次路由状态，省略消息内容和接收人。
    """
    if not self.get_state():
        return
    data: NotificationEventData = event.event_data
    logger.debug(f"通知状态={data.status} 渠道确认={data.success} 错误类别={data.error}")
```

同步和异步发送都只回写 `title`、`text`、`image`、`poster`、`link`、`parse_mode` 这六个展示字段，
值可以是字符串或 `None`。`cancel = True` 只取消当前路由。接收人、渠道、连接、授权、任务归属和历史记录标志均由宿主控制。
强制私聊、审批回执和任务结果会跳过拦截，两个新广播也会省略展示内容和 `userid`。

## 3. 审核渠道授权并观察变更

| 链式事件的 `action` | 何时触发 | 插件可执行的操作 |
| --- | --- | --- |
| `request` | 显式登记申请前，尚未查询成员 | 设置 `cancel` 和 `reason` 否决申请。此时 `member_id` 为空，是否复用要等申请广播 |
| `approve` | 批准成员前 | 否决批准，或从普通成员的 `scopes` 中移除能力 |
| `update` | 为已批准的普通成员增权时，包括提升为管理员 | 否决增权，或收窄普通成员的能力范围 |

审批时可用 `current_status`、`current_role`、`current_scopes` 对照 `requested_status`、`requested_role` 和
`scopes`。`scopes` 必须是字符串列表，宿主取管理员指定范围与最终列表的交集。插件不能自动批准、
改变成员身份、授予管理员角色或扩大权限。管理员拥有全部能力，要阻止晋升须否决操作，清空 `scopes` 无法限制管理员。

下面的规则仅对指定通知实例生效。请将 `demo-bot` 和 `blocked-user` 替换为通知实例 ID 和平台发送者 ID。

```python
@eventmanager.register(ChainEventType.ChannelAuthorizationIntercept, priority=10)
def review_authorization(self, event: Event) -> None:
    """
    拒绝指定账号的申请，批准或增权时从普通成员的范围中移除媒体库查询能力。
    """
    data: ChannelAuthorizationInterceptEventData = event.event_data
    if not self.get_state() or data.cancel or data.notification_id != "demo-bot":
        return
    if data.action == "request" and data.sender_id == "blocked-user":
        data.cancel = True
        data.reason = "该账号暂不接受授权申请"
    elif data.action in {"approve", "update"} and data.requested_role == "member":
        data.scopes = [scope for scope in data.scopes if scope != "library"]


@eventmanager.register([EventType.ChannelAuthorizationRequested, EventType.ChannelAuthorizationChanged])
def observe_authorization(self, event: Event) -> None:
    """
    区分申请复用与已提交的成员变更。
    """
    if not self.get_state():
        return
    data: ChannelAuthorizationEventData = event.event_data
    if data.action == "requested":
        logger.debug(f"渠道授权申请复用已有记录={data.reused}")
    else:
        logger.debug(f"渠道授权操作={data.action} 状态={data.previous_status} -> {data.status}")
```

- 申请广播的 `action` 为 `requested`，`reused=True` 表示复用已有记录。申请与批准分别提交，
  批准被否决时已登记的申请仍保留。管理员直接管理已有成员不会重复触发申请拦截。
- 变更广播的 `action` 为 `approve`、`reject`、`disable`、`update` 或 `delete`。拒绝、停用、删除、
  管理员降级和普通成员纯减权只触发事后广播。删除时 `status="deleted"`、`scopes=[]`，可从
  `previous_status`、`previous_role` 和 `previous_scopes` 读取删除前的状态、角色与能力。
- 插件审核在写事务外执行。单条和批量审批都校验原成员版本，冲突时接口返回 HTTP 409。
  批量批准中任一项被否决或发生冲突，整批变更和审批回执都不会提交。

这六个事件都在进程内分发，重启后不保证重放。需要持久审计时，请自行保存必要的脱敏字段，
避免记录消息正文、链接和完整用户标识。授权事件不提供内部业务账号身份、关联码或登录令牌。
更多细节见[宿主事件说明](https://github.com/jxxghp/MoviePilot/blob/v3/docs/plugin-events.md)。
