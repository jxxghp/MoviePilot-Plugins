# 缺集自动订阅（MoviePilot V3 插件）

扫描 Emby 媒体库中的剧集，对照 TMDB 已播出集数找出缺集；对「有缺集且 MoviePilot 里还没有订阅」的季，自动调用 MoviePilot 原生订阅接口创建订阅。插件详情页展示：**缺集明细、订阅状态、运行日志**。

- 插件 ID：`AutoMissSubscribe`
- 插件目录：`plugins.v3/automisssubscribe/`（**必须是插件 ID 的全小写**：`AutoMissSubscribe`.lower() = `automisssubscribe`）
- 版本：1.0.0
- 作者：uaena112
- 适用：MoviePilot V3 / V3 Lite（`app.sdk.plugin._PluginBase` 契约）
- 无第三方 Python 依赖

## 一、它做什么

1. 读取 MoviePilot 中已启用且已连接的 **Emby 媒体服务器**的影视库（跳过电影、音乐、家庭视频等库）。
2. 逐部剧读取 Emby 单集列表，并用剧集的 TMDB ID 读取 TMDB 各季集数与**播出日期**。
3. 只比较**已播出**的集：Emby 库内缺少的集即判定为缺集（支持多集文件 `IndexNumberEnd`；默认不检查特别篇 S00）。
4. 按 `(TMDB ID, 季号)` 匹配 MoviePilot 现有订阅；未订阅且达到「最少缺几集」时，自动创建订阅。
5. 详情页显示统计标签、缺集明细表、运行日志（最近 120 条，可清空）。

## 二、安装

1. 在 MoviePilot V3 内置插件市场中搜索「缺集自动订阅」点击安装（安装完成后需重启或刷新插件列表）。
2. 启用插件并按需配置 Emby 服务器、媒体库、定时周期后保存配置。
3. 在详情页点「立即扫描」，几秒后点「刷新状态」查看缺集明细与运行日志。

### 发布机制

- 本插件为 MoviePilot V3 专用实现，索引位于 `package.v3.json`（`release: true`、`system_version: ">=3.0.0"`），源码位于 `plugins.v3/automisssubscribe/`。
- 官方仓库的 Release 工作流会自动创建 Tag `AutoMissSubscribe_v1.0.0` 并上传资产 `automisssubscribe_v1.0.0.zip`（资产名 = 插件目录小写 + `_版本.zip`，zip 根为插件文件）。
- MoviePilot 优先从 Release 安装，失败时回退到仓库内 `plugins.v3/automisssubscribe/` 文件列表安装。

## 三、配置项

| 配置 | 说明 | 默认 |
| --- | --- | --- |
| 启用插件 | 总开关 | 关 |
| 扫描完成后发送通知 | 扫描结束通过 MoviePilot 通知渠道发摘要 | 开 |
| 保存后立即扫描一次 | 保存配置时立刻扫描一次 | 关 |
| 检查特别篇（S00） | 是否检查 TMDB 第 0 季 | 关 |
| 定时扫描周期 | 5 位 cron，留空不定时 | `0 4 * * *` |
| Emby 服务器 | 留空表示全部已启用的 Emby 服务器 | 空 |
| 媒体库名称 | 留空表示全部影视库 | 空 |
| 发现缺集自动创建订阅 | 关闭后只报告缺集 | 开 |
| 最少缺几集才订阅 | 同一季缺集数达到该值才处理 | 1 |
| 每轮最多新建订阅数 | 超出标注「已达上限，未订阅」 | 20 |

## 四、接口

`/api/v1/plugin/AutoMissSubscribe/...`：`POST /scan`、`POST /refresh`、`POST /clear_log`、`GET /report`。
数据目录：`config/plugins/automisssubscribe/`（`result.json`、`history.log`、`tmdb_cache.json`）。
