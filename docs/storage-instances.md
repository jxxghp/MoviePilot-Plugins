# 存储多实例插件开发

本专题适用于支持多实例合同的 V3 宿主；旧单实例宿主可能没有 `StorageConf.id`。旧插件继续服务每种类型的首实例，是否支持全部账号必须由插件实现决定，不能只由市场标签推断。

## ID、类型和名称分别使用

```python
from app.sdk.services import StorageHelper


def resolve_account(reference: str):
    """从稳定 ID 或旧类型首项别名读取最新账号配置。"""
    account = StorageHelper().get_storage(reference)
    if account is None:
        raise ValueError("存储账号已删除或未配置")
    return account
```

- `account.id` 是不可变、区分大小写的实例身份，用于路由、持久任务、会话和缓存。
- `account.type` 是驱动类型，用于决定插件是否能提供该能力；不要执行 `StorageSchema(fileitem.storage)`。
- `account.name` 是用户可改的展示名称，不能用于自动注册判断、权限或客户端键。
- `account.config` 只属于该账号。`get_storage(type)`、`set_storage(type, conf)` 和 `reset_storage(type)` 仍只匹配配置中第一项；使用 ID 才能精确操作第二项。

`get_storagies()` 的历史拼写保留，返回全部实例。新代码应在入口取得 `account.id`，之后持续传递该 ID，不在异步任务执行时重新解析类型别名。宿主会在单次调用中固定首项身份，同时读取该 ID 的最新凭据；不要把整个连接配置长久复制进任务快照。

自动注册可沿用以下首项检查，不能用 `s.name == type` 限制用户改名：

```python
helper = StorageHelper()
if not any(item.type == "acme-drive" for item in helper.get_storagies()):
    helper.add_storage("acme-drive", name="Acme 网盘", conf={})
```

注册不会自动把一个旧的单客户端插件变成多个账号。用户新增第二实例后，插件必须能从该实例的配置创建独立连接。

## 完成改造后再声明能力

在插件类上设置严格布尔值：

```python
from app.sdk.plugin import _PluginBase


class AcmeStoragePlugin(_PluginBase):
    """按精确实例 ID 管理网盘能力的插件。"""

    supports_storage_instances = True
```

这只是能力声明片段，不是可直接发布的完整插件。`True` 必须是布尔值；`1`、`"true"` 或存在同名属性都不等于支持。声明前至少完成：

1. 所有存储模块入口和 `StorageOperSelection` 根据传入引用读取配置，以 `conf.type` 判断提供方，以 `conf.id` 选客户端。返回适配器明确绑定该 ID；不要继续返回所有账号共用的 `self.api`。
2. 每个账号独立持有会话、扫码/授权轮询、token 刷新、锁、限流、容量和快照缓存。缓存/去重键至少含 ID，再加路径或远端 fileid；相同路径、drive_id、fileid 不能跨账号共用结果。
3. 返回 FileItem 的 storage 使用同一精确 ID，并保留 path、fileid、parent_fileid、drive_id、pickcode、children 等完整字段。不得把另一账号的回执改写成当前账号来通过校验。
4. 整理同时保存源/目标 ID；同类型不同实例按跨账号传输，不可套用同盘移动或硬链接。确认目标落盘后才清理源文件；失败/不确定回执保留人工核验信息。
5. 配置变更与停用时只收敛本实例拥有的会话，不能清空全局 SMB 连接池或兄弟账号缓存。删除后不能用旧类型重新取得另一账号。

原有 `get_module()`、旧存储链和已登记导入路径仍兼容。新代码使用 `app.sdk` 的公开入口；不要依赖 Application/Runtime/Adapter 内部模块。`plan_transfer/execute_transfer_plan` 是宿主内部计划执行合同，不是为插件新增的模块覆写端口。

## 旧插件会收到什么

| 入口 | 未声明能力 | 声明能力后 |
| --- | --- | --- |
| 存储模块方法/选择适配器 | 只处理首实例，参数与 FileItem 采用旧类型兼容视图；明确第二实例请求不会转交首项 | 使用精确 ID，按 ID 隔离实现 |
| 七类文件广播 | 复制首实例文件身份为类型；组合载荷含第二或失效实例时跳过该旧处理器 | 获得精确 ID；历史中的失效 ID 仍可能出现，插件自己检查是否可操作 |
| 原始 Storages、插件数据库、私有 worker 或宿主 monkeypatch | 不自动重写 | 仍由插件自己迁移和隔离 |

七类广播是 `TransferComplete/Failed`、`SubtitleTransferComplete/Failed`、`AudioTransferComplete/Failed` 和 `MetadataScrape`。宿主只投影该处理器工作副本，不改原事件、宿主、其他插件或 outbox 的持久载荷。链式可变回写事件不套用这套广播投影。

旧类型的“第一项”以配置顺序为准。重排影响下一次新调用，已进入回调或已固定身份的任务继续操作原账号。不要把第二实例事件统一写成类型以便旧插件接收，否则会误操作首账号。

只读本机文件的插件应保留 `storage == "local"` 保护。例如远端账号的 `/movies/demo.mkv` 即使在宿主本机恰好存在同名文件，也不能交给 `Path`、ffmpeg 或字幕扫描器。需要处理“第二远端源 → 本地目标”的插件可在完整适配后声明能力，再分别检查源和目标是否本地。

## 前端 SDK 与原生 App

Web 插件宿主保持旧默认值：

```ts
const legacy = await sdk.catalogs.storages() // 每类型首项，id 仍为类型
const accounts = await sdk.catalogs.storages({ instances: true }) // 全部 ID/name/type
const picked = await sdk.files.select({ instances: true, kind: 'file', multiple: true })
if (picked.success && picked.data) {
  await sdk.files.reorganize({ items: picked.data }) // 保留完整条目，不能只提取 path
}
```

省略 instances 的 files.select 只提供旧首类型视图；不能用它精确选择第二账号。新插件持久化 ID，并以 name 展示、type 选择图标。原始 REST `GET /storage/options` 返回全部脱敏 `id/type/name`，与 SDK 的兼容默认视图不同。SDK 详情见 [前端宿主文档](https://github.com/jxxghp/MoviePilot-Frontend/blob/v3/docs/plugin-frontend-sdk.md)。

iOS/Android/Harmony 原生音频与完整播放器的 `storage + path` 同样接受精确 ID；旧类型仍仅指首项。未知 ID 不应回落本地。原生设备桥能力与 Web 的 catalogs/files.select 是不同合同，先检查宿主实际提供的能力。

## 回归与发布

用隔离配置至少测试两个同类型账号、相同路径/fileid、自定义名称、重排、删除、并发刷新、迟到授权、跨账号复制/移动、旧类型调用，以及首/第二账号的同步/异步事件。保留旧配置扩展字段、目录、历史、检查点和回执，不在加载插件时批量重写用户历史。

版本、代际索引、更新历史与测试按仓库现有门禁同步；能力标记不是运行认证。真实网盘/SMB 凭据验收、原生设备测试与静态扫描分别说明。当前全部已知公开仓库的固定版本分析见 [2026-12-02 扫描报告](./storage-instance-audit-20261202.md)。

升级前备份一致的 CONFIG_DIR 与数据库。新增实例任务不保证能被旧单实例二进制解释；可靠降级需先停机并恢复匹配的升级前完整备份，再核对真实文件变化，不能把所有 ID 扁平化成 type。
