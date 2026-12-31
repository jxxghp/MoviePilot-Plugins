# Subtitle Agent Bridge（SubtitleAgentBridge）

对接外部 `moviepilot-subtitle-agent` 服务，在 MoviePilot V3 整理入库后自动检索并下载字幕，同时支持批量查漏补字幕、定时扫描与验证码网页回填。

> 当前版本：`v1.2.1`（要求 MoviePilot `>=3.0.0`）

## 前置条件

- 需要自行部署可访问的外部 `moviepilot-subtitle-agent` 服务，并在插件配置中填写其地址。
- 自动字幕下载仅针对本地存储实例生效；远端网盘或未知存储类型会安全跳过。
- 自动跳过音乐类型入库事件，避免误处理音频文件。

## MoviePilot V3 增强能力

- **仪表板**：键名 `overview`，展示运行状态、最近成功/失败数、待处理验证码数量、定时补字幕计划与近期任务摘要（60 秒自动刷新，不含密钥或 `web_token`）。
- **移动端桌面小组件**：键名 `overview`，提供 4 项核心指标与最多 6 条待验证/近期任务摘要。
- **声明式通知类型**：支持在 V3 通知模板设置页自定义并预览 `subtitle_downloaded`（字幕下载结果）、`subtitle_captcha_required`（验证码/人工处理提醒）、`subtitle_backfill_summary`（目录补字幕汇总）。
- **插件自有数据库**：将手动下载/回填/导入任务与待处理验证码队列保存在插件隔离数据库表（支持 SQLite 与 PostgreSQL），启动时自动一次性迁移旧版未过期记录并在事务提交后清理旧键。
- **AI Agent 工具（仅管理员可用）**：
  - `subtitle_agent_status`：只读查询运行状态、待验证队列及指定任务状态（敏感字段与 URL 凭据自动脱敏）
  - `subtitle_agent_download`：异步提交字幕搜索下载任务
  - `subtitle_agent_backfill`：扫描目录并补齐缺失字幕（默认 `dry_run=true`，单次上限 200 个文件）

## 常用交互命令

- `/sub help`：查看命令说明
- `/sub status [任务ID]`：查看运行状态或指定手动任务进度
- `/substatus [任务ID]`：查询字幕任务状态
- `/sub cap`：查看待处理验证码任务
- `/sub scan [数量]`：触发目录查漏补字幕
- `/sub import [任务ID]`：从手动收件箱导入字幕文件或压缩包（支持 `zip` / `rar` / `7z`）
- `/subcap 任务ID 验证码`：提交验证码并继续下载字幕

## 配置说明

| 配置项（表单标签） | 字段 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 启用插件 | `enabled` | `false` | 插件总开关 |
| 覆盖已有字幕 | `overwrite` | `false` | 入库触发下载时是否覆盖同目录已有字幕 |
| 发送结果通知 | `notify` | `true` | 下载结果与验证码提醒是否发送通知 |
| 网页回填基地址(可选) | `web_base_url` | 空 | 用于生成验证码网页回填链接的公网/内网访问地址，例如 `http://<moviepilot-host>:5010` |
| 手动字幕收件箱目录 | `manual_subtitle_inbox_dir` | 空 | 手动导入字幕/压缩包的读取目录 |
| 收件箱最近时间窗口(分钟) | `manual_subtitle_recent_minutes` | `180` | 仅检索该时间窗口内的新增文件（5~10080） |
| 定时任务覆盖已有字幕 | `periodic_overwrite` | `false` | 建议保持关闭，避免重复覆盖 |
| 启用定期自动补字幕 | `periodic_enabled` | `false` | 定时扫描「仅扫描目录(刮削后)」并补齐缺失字幕 |
| 执行方式 | `periodic_mode` | `interval` | 可选：`interval`（每隔 N 小时（推荐））、`daily`（每天固定时间） |
| 循环间隔(小时) | `periodic_interval_hours` | `24` | `interval` 模式下生效（1~168） |
| 每日执行时间(HH:MM) | `periodic_daily_time` | `03:30` | `daily` 模式下生效 |
| 单次最多扫描文件数 | `periodic_max_files` | `200` | 单轮定时扫描文件上限（1~2000） |
| 扫描子目录(递归) | `periodic_recursive` | `true` | 是否递归扫描子目录 |
| 自动校正字幕时间轴 | `auto_timing_sync` | `true` | 同目录存在参考字幕时自动估算并平移偏移 |
| 自动校时最大偏移(秒) | `auto_timing_max_offset_seconds` | `120` | 自动校时允许的最大偏移秒数（10~600） |
| 仅扫描目录(刮削后) | `include_paths` | 空 | 逗号分隔的刮削后媒体库目录列表 |
| 回填排除目录 | `exclude_paths` | 空 | 逗号分隔的排除目录列表 |
| 自动跳过中文纪录片 | `auto_skip_cjk_documentary` | `true` | 自动识别并跳过中文纪录片 |
| 内封字幕跳过策略 | `embedded_subtitle_skip_mode` | `chinese` | 可选：`chinese`（仅内封中文字幕才跳过（推荐））、`any`（任意内封字幕都跳过（旧行为））、`off`（不因内封字幕跳过） |
| 手动跳过媒体关键词 | `manual_skip_keywords` | 空 | 命中关键词时跳过自动字幕搜索 |
| 标题别名映射 | `title_aliases` | 空 | 示例：`短剧开始啦=コントが始まる; 黄石：法警小队=Marshals` |
| 回填排除关键词 | `exclude_keywords` | `整理前,刷流,strm,stream,downloads,download,incoming,temp,cache` | 路径命中任一关键词时跳过 |
| Subtitle Agent 地址 | `host` | `http://127.0.0.1:8178` | 外部 `moviepilot-subtitle-agent` 服务地址 |
| 搜索接口路径 | `search_path` | `/api/v1/moviepilot/subtitles/search` | 字幕搜索接口路径 |
| 字幕语言 | `languages` | `zh-cn,zh-tw` | 期望下载的字幕语言标签列表 |
| 单文件候选数量 | `limit` | `5` | 每次检索返回的候选字幕数量 |
| HTTP超时(秒) | `timeout` | `60` | 请求外部字幕代理服务的超时秒数（最低 60） |

## 插件 API

所有接口均为 `GET` 请求（通过查询参数传参）。除 `/captcha_web` 支持通过通知中的 `token` 匿名打开（或凭 API Key + `task_id` 打开，返回 `no-store` 与 `no-referrer` 安全响应头且不暴露 `API_TOKEN`）外，其余接口均声明 `apikey` 鉴权（支持 `X-API-KEY` 请求头或 `?apikey=<API_TOKEN>`）：

- `GET /api/v1/plugin/SubtitleAgentBridge/download_subtitle`：同步提交字幕下载
- `GET /api/v1/plugin/SubtitleAgentBridge/download_subtitle_async`：异步提交字幕下载
- `GET /api/v1/plugin/SubtitleAgentBridge/job_status`：查询手动任务状态
- `GET /api/v1/plugin/SubtitleAgentBridge/notify_status`：发送插件状态通知
- `GET /api/v1/plugin/SubtitleAgentBridge/submit_captcha`：提交验证码
- `GET /api/v1/plugin/SubtitleAgentBridge/captcha_web`：验证码网页回填页面
- `GET /api/v1/plugin/SubtitleAgentBridge/backfill_directory`：目录查漏补字幕（支持 `dry_run`）
- `GET /api/v1/plugin/SubtitleAgentBridge/debug_subtitle_presence`：检测指定视频文件是否已有字幕

## 隐私与安全说明

- 文档中的主机地址、`apikey` 与路径均为占位符示例，请勿将真实凭据写入公开文档或截图。
- 仪表板、桌面小组件与 AI Agent 工具输出会自动脱敏密钥、`web_token` 及 URL 中的敏感凭据参数。
