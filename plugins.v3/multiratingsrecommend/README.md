# 全平台低分保护（MultiRatingsRecommend）

统一接管 MoviePilot V3 的推荐、搜索、识别详情与工作流评分，减少不同来源评分不一致及豆瓣风控风险。

> 当前版本：`v3.3.1`（要求 MoviePilot `>=3.0.0`）

## 核心规则

- **主评分**：同时存在豆瓣与 TMDB 评分时取较低分；缺失时依次回退 IMDb、Bangumi。
- **详情评分串**：固定顺序展示 `TMDB / 豆瓣 / IMDb / Bangumi`，不向简介文本写入评分提示文案。
- **音乐直通**：自动跳过音乐类型与音乐元数据来源请求，避免误改音乐实体。
- **工作流稳定性闸门**：在「过滤媒体关键词」工作流动作中，同时校验最低投票人数与上映最短天数；上映日期缺失时自动降级为仅判断投票人数。

## MoviePilot V3 增强能力

- **仪表板**：键名 `overview`，展示 IMDb 索引条数、列表缓存、豆瓣配额/熔断与 OMDb 状态（60 秒自动刷新，不含密钥）。
- **移动端桌面小组件**：键名 `overview`，提供 4 项核心指标与 3 项运行摘要。
- **插件自有数据库**：将豆瓣本地评分缓存与网页兜底未命中冷却状态保存到插件隔离数据库表（支持 SQLite 与 PostgreSQL），单行增量更新并自动一次性迁移旧版数据；IMDb 大规模评分数据集保留本地 SQLite 文件原子重建。
- **AI Agent 工具（仅管理员可用）**：
  - `multi_ratings_status`：只读查询运行状态、熔断配额与可选诊断摘要（敏感字段与 URL 凭据自动脱敏）
  - `multi_ratings_rebuild_imdb`：后台重建本地 IMDb 评分索引
  - `multi_ratings_unblock_omdb`：手动解除 OMDb 熔断并清空 IMDb 评分内存缓存

## 快速使用

1. 安装并启用插件「全平台低分保护」。
2. 按需配置 IMDb 数据来源（推荐使用本地 `title.ratings.tsv(.gz)` 数据集）。
3. 推荐在工作流中使用标准链路：`获取媒体 -> 过滤媒体 -> 调用插件(过滤媒体关键词) -> 添加订阅`。
4. 在「调用插件」节点留空参数时，自动使用下方配置的默认值。

## 配置说明

| 配置项（表单标签） | 字段 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 启用插件 | `enable` | `true` | 插件总开关 |
| 参与豆瓣评分 | `enable_douban` | `true` | 是否使用豆瓣评分参与计算 |
| 参与 IMDb 评分 | `enable_imdb` | `true` | 是否使用 IMDb 评分参与回退 |
| 启用外部豆瓣详情 API 兜底 | `enable_external_douban` | `false` | 宿主豆瓣接口失败时尝试外部详情 API |
| 外部豆瓣详情 URL 模板 | `external_douban_url_template` | 空 | 支持变量：`{douban_id}` `{media_type}` `{title}` `{year}` |
| 豆瓣网页 Cookie（可选） | `douban_web_cookie` | 空 | 用于豆瓣网页评分兜底（遇到 `error code:004` 时填写登录态 Cookie） |
| 启用豆瓣网页评分兜底 | `enable_douban_web_fallback` | `true` | 是否允许网页兜底查询豆瓣评分 |
| 仅详情页触发豆瓣网页兜底 | `douban_web_fallback_detail_only` | `true` | 减少列表请求触发风控 |
| 豆瓣网页兜底每日请求上限（0=不限） | `douban_web_daily_limit` | `100` | 建议 50~200，降低风控风险 |
| IMDb 数据来源 | `imdb_source` | `auto` | 可选：`auto`（本地数据集优先，OMDb 回退（推荐））、`dataset`（仅本地数据集）、`omdb`（仅 OMDb） |
| IMDb title.ratings.tsv(.gz) 路径 | `imdb_ratings_path` | 空 | 本地 IMDb 评分数据集文件路径 |
| OMDb API Key | `omdb_api_key` | 空 | 使用 OMDb 回退或仅 OMDb 模式时填写 |
| 每次列表接口最大补分条数 | `max_items` | `30` | 限制列表单次补分数量（1~50） |
| 列表补分单条超时秒数 | `list_enrich_timeout` | `6` | 超时自动降级为原始评分（1~20） |
| 详情补分超时秒数 | `item_enrich_timeout` | `8` | 超时自动降级为原始详情（1~30） |
| 启用推荐分类服务端缓存 | `enable_list_result_cache` | `true` | 缓存已补分的推荐分类列表 |
| 推荐分类缓存 TTL 秒数 | `list_cache_ttl_seconds` | `900` | 列表缓存有效时长（60~86400） |
| 启动时预热推荐分类缓存 | `prewarm_list_cache_on_startup` | `true` | 插件启动后异步预热推荐分类 |
| 启动预热分类数量 | `prewarm_list_methods_limit` | `12` | 预热分类个数（1~12） |
| 启用补分诊断记录 | `enable_diagnostics` | `false` | 记录最近补分过程供状态与诊断查看 |
| 工作流自动过滤兜底（仅旧版前端无调用插件节点时开启） | `workflow_auto_filter_enable` | `false` | 仅旧版前端兜底使用，新版建议保持关闭 |
| 工作流过滤默认排除关键词（调用插件节点留空时使用） | `workflow_auto_exclude` | 含 `LGBT`/`Dolby`/`HDR10+` 等默认正则 | 支持正则表达式 |
| 工作流评分稳定闸门默认值：最低投票人数 | `workflow_auto_min_vote_count` | `100` | 仅放行投票人数大于该值的条目 |
| 工作流评分稳定闸门默认值：上映最短天数 | `workflow_auto_min_days_since_release` | `14` | 仅放行上映天数大于该值的条目 |

## 插件 API

鉴权方式支持 `X-API-KEY` 请求头或查询参数 `apikey`，统一返回 `{ "success": bool, "message": str, "data": ... }` 包络：

- `GET /api/v1/plugin/MultiRatingsRecommend/imdb/status`：查看 IMDb 索引、豆瓣/OMDb 熔断与缓存状态
- `POST /api/v1/plugin/MultiRatingsRecommend/imdb/rebuild`：后台重建本地 IMDb 评分索引
- `POST /api/v1/plugin/MultiRatingsRecommend/imdb/unblock`：手动解除 OMDb 熔断并清空 IMDb 内存缓存

## 隐私与安全说明

- 请勿将真实 OMDb API Key 或豆瓣 Cookie 写入公开文档或截图。
- 仪表板、桌面小组件与 AI Agent 工具输出会自动过滤密钥与 URL 中的敏感凭据参数。
