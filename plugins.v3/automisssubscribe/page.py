"""Vuetify JSON 页面：配置表单、缺集/订阅/日志详情页。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

# 详情页最多展示的缺集行数（完整数据可通过 /report 接口获取）
MAX_ROWS = 300
# 详情页最多展示的错误条数
MAX_ERRORS = 10
# 详情页最多展示的日志行数
MAX_LOG_LINES = 120

_ACTION_COLORS = {
    "已自动订阅": "success",
    "已存在订阅": "info",
    "订阅失败": "error",
    "未订阅": "grey",
}


def _col(content: List[dict], **props: Any) -> dict:
    """生成栅格列。"""
    return {"component": "VCol", "props": props or {"cols": 12}, "content": content}


def _row(*cols: dict) -> dict:
    """生成栅格行。"""
    return {"component": "VRow", "content": list(cols)}


def _switch(model: str, label: str, hint: str = "", md: int = 3) -> dict:
    """生成开关字段列。"""
    props: Dict[str, Any] = {"model": model, "label": label}
    if hint:
        props.update({"hint": hint, "persistent-hint": True})
    return _col([{"component": "VSwitch", "props": props}], cols=12, md=md)


def _text(model: str, label: str, hint: str = "", md: int = 4, **extra: Any) -> dict:
    """生成文本输入列。"""
    props: Dict[str, Any] = {"model": model, "label": label, **extra}
    if hint:
        props.update({"hint": hint, "persistent-hint": True})
    return _col([{"component": "VTextField", "props": props}], cols=12, md=md)


def _section(title: str) -> dict:
    """生成分组标题行。"""
    return _row(_col([{"component": "div", "props": {"class": "text-subtitle-1 font-weight-bold mt-2"}, "text": title}]))


def build_form(server_items: List[str]) -> List[dict]:
    """生成配置页面。"""
    return [
        {
            "component": "VForm",
            "content": [
                _row(
                    _switch("enabled", "启用插件"),
                    _switch("notify", "扫描完成后发送通知"),
                    _switch("onlyonce", "保存后立即扫描一次"),
                    _switch("include_specials", "检查特别篇（S00）"),
                ),
                _row(_col([{
                    "component": "VCronField",
                    "props": {
                        "model": "cron",
                        "label": "定时扫描周期",
                        "placeholder": "5 位 cron 表达式，留空不定时",
                        "hint": "按标准 crontab 解析，例如 0 4 * * * 表示每天凌晨 4 点",
                        "persistent-hint": True,
                    },
                }], cols=12, md=4)),

                _section("扫描范围（Emby 媒体库）"),
                _row(
                    _col([{
                        "component": "VSelect",
                        "props": {
                            "model": "servers",
                            "label": "Emby 服务器",
                            "items": server_items,
                            "multiple": True,
                            "chips": True,
                            "clearable": True,
                            "hint": "留空表示全部已启用且已连接的 Emby 服务器",
                            "persistent-hint": True,
                        },
                    }], cols=12, md=4),
                    _col([{
                        "component": "VCombobox",
                        "props": {
                            "model": "libraries",
                            "label": "媒体库名称",
                            "multiple": True,
                            "chips": True,
                            "clearable": True,
                            "hint": "输入后回车；留空表示全部影视库（自动跳过电影、音乐、家庭视频库）",
                            "persistent-hint": True,
                        },
                    }], cols=12, md=4),
                ),

                _section("缺集与自动订阅"),
                _row(
                    _switch("auto_subscribe", "发现缺集自动创建订阅", md=4),
                    _text("min_missing", "最少缺几集才订阅", "同一季已播集里缺的集数达到该值才处理", md=4,
                          type="number", min=1, max=999),
                    _text("max_new_per_run", "每轮最多新建订阅数", "防止一次扫描创建过多订阅", md=4,
                          type="number", min=1, max=200),
                ),
                _row(_col([{
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": (
                            "插件只做三件事：读取 Emby 媒体库剧集、对照 TMDB 已播出集数找出缺集、对缺集且未订阅的季调用 MoviePilot 原生订阅接口创建订阅。"
                            "不修改、不删除任何媒体文件；是否追剧、下载与整理仍由 MoviePilot 订阅流程负责。"
                            "缺集只与 TMDB 已播出的集比较，未播出的集不会触发订阅；无法取得 TMDB ID 或 TMDB 查询失败的剧集会记入扫描错误。"
                        ),
                    },
                }])),
            ],
        }
    ]


def _chip(text: str, color: str = "default", size: str = "small") -> dict:
    """生成标签。"""
    return {"component": "VChip", "props": {"size": size, "color": color, "variant": "tonal"}, "text": text}


def _stat_chip(label: str, value: Any, color: str = "default") -> dict:
    """生成统计标签。"""
    return {
        "component": "VChip",
        "props": {"size": "small", "color": color, "variant": "tonal", "class": "me-2 mb-1"},
        "text": f"{label} {value}",
    }


def _missing_row(row: dict) -> dict:
    """生成缺集明细表格中的一行。"""
    title = str(row.get("title") or "")
    year = str(row.get("year") or "")
    meta = " · ".join(str(part) for part in (
        year,
        f"TMDB {row.get('tmdb_id')}" if row.get("tmdb_id") else "",
        str(row.get("server") or ""),
        str(row.get("library") or ""),
    ) if part)
    season = row.get("season")
    action = str(row.get("action") or "")
    message = str(row.get("message") or "")
    cells = [
        {
            "component": "td",
            "content": [
                {"component": "div", "props": {"class": "font-weight-medium"}, "text": title},
                {"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": meta},
            ],
        },
        {
            "component": "td",
            "props": {"class": "text-no-wrap"},
            "content": [{"component": "span", "text": f"第 {season} 季" if isinstance(season, int) else str(season)}],
        },
        {
            "component": "td",
            "content": [
                {"component": "div", "text": str(row.get("missing_text") or "")},
                {
                    "component": "div",
                    "props": {"class": "text-caption text-medium-emphasis"},
                    "text": f"库内 {row.get('have', 0)} / 已播 {row.get('aired', 0)} 集",
                },
            ],
        },
        {"component": "td", "content": [{"component": "span", "text": str(row.get("state") or "")}]},
        {
            "component": "td",
            "content": [
                {"component": "span", "text": action},
                *([{"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": message}] if message else []),
            ],
        },
    ]
    return {"component": "tr", "content": cells}


def build_page(
    plugin_id: str,
    result: Optional[dict],
    progress: str,
    logs: List[str],
) -> List[dict]:
    """生成缺集详情 / 订阅状态 / 运行日志详情页。"""
    header: List[dict] = []
    if progress:
        header.append({
            "component": "VAlert",
            "props": {"type": "info", "variant": "tonal", "class": "mb-3", "text": f"正在扫描：{progress}"},
        })

    actions: dict = {
        "component": "div",
        "props": {"class": "d-flex align-center flex-wrap ga-2 mb-3"},
        "content": [
            {
                "component": "VBtn",
                "props": {"color": "primary", "prepend-icon": "mdi-magnify-scan", "disabled": bool(progress)},
                "text": "立即扫描",
                "events": {"click": {"api": f"plugin/{plugin_id}/scan", "method": "post", "params": {}}},
            },
            {
                "component": "VBtn",
                "props": {"variant": "tonal", "prepend-icon": "mdi-refresh", "disabled": bool(progress)},
                "text": "刷新状态",
                "events": {"click": {"api": f"plugin/{plugin_id}/refresh", "method": "post", "params": {}}},
            },
            {
                "component": "VBtn",
                "props": {"variant": "text", "color": "error", "prepend-icon": "mdi-delete-sweep-outline"},
                "text": "清空日志",
                "events": {"click": {"api": f"plugin/{plugin_id}/clear_log", "method": "post", "params": {}}},
            },
        ],
    }

    if result is None:
        return header + [actions, {
            "component": "VAlert",
            "props": {
                "type": "info",
                "variant": "tonal",
                "text": "还没有扫描结果。点击「立即扫描」，或等待定时任务执行；扫描完成后点击「刷新状态」查看缺集明细、订阅状态与运行日志。",
            },
        }, _logs_panel(logs)]

    stats = result.get("stats") or {}
    finished_at = str(result.get("finished_at") or "")
    duration = result.get("duration_seconds", 0)
    aborted = bool(result.get("aborted"))
    actions["content"].append({
        "component": "span",
        "props": {"class": "text-caption text-medium-emphasis"},
        "text": f"上次扫描 {finished_at}，耗时 {duration} 秒" + ("（已中止，结果不完整）" if aborted else ""),
    })

    out: List[dict] = header + [actions]

    out.append({
        "component": "div",
        "props": {"class": "d-flex align-center flex-wrap mb-2"},
        "content": [
            _stat_chip("检查剧集", stats.get("series", 0)),
            _stat_chip("缺集季数", stats.get("missing_seasons", 0), "warning"),
            _stat_chip("缺失集数", stats.get("missing_episodes", 0), "warning"),
            _stat_chip("已有订阅", stats.get("existing_subscriptions", 0), "info"),
            _stat_chip("本轮新建订阅", stats.get("new_subscriptions", 0), "success"),
            _stat_chip("订阅失败", stats.get("subscribe_failures", 0), "error"),
            *([_stat_chip("无 TMDB ID", stats.get("unmatched", 0), "grey")] if stats.get("unmatched") else []),
            *([_stat_chip("TMDB 失败", stats.get("tmdb_failed", 0), "grey")] if stats.get("tmdb_failed") else []),
        ],
    })

    for error in (result.get("errors") or [])[:MAX_ERRORS]:
        out.append({
            "component": "VAlert",
            "props": {"type": "warning", "variant": "tonal", "density": "compact", "class": "mb-2", "text": str(error)},
        })
    if len(result.get("errors") or []) > MAX_ERRORS:
        out.append({
            "component": "div",
            "props": {"class": "text-caption mb-2"},
            "text": f"另有 {len(result['errors']) - MAX_ERRORS} 条错误未显示，可通过插件 /report 接口获取。",
        })

    rows = result.get("rows") or []
    if rows:
        shown = rows[:MAX_ROWS]
        table = {
            "component": "VTable",
            "props": {"density": "compact", "hover": True},
            "content": [
                {
                    "component": "thead",
                    "content": [{
                        "component": "tr",
                        "content": [
                            {"component": "th", "text": "剧集"},
                            {"component": "th", "text": "季"},
                            {"component": "th", "text": "缺集"},
                            {"component": "th", "text": "订阅状态"},
                            {"component": "th", "text": "处理结果"},
                        ],
                    }],
                },
                {"component": "tbody", "content": [_missing_row(row) for row in shown]},
            ],
        }
        out.append({
            "component": "div",
            "props": {"class": "text-subtitle-1 font-weight-bold mt-3 mb-2"},
            "text": f"缺集明细（{len(rows)} 季）",
        })
        out.append(table)
        if len(rows) > len(shown):
            out.append({
                "component": "div",
                "props": {"class": "text-caption pa-2"},
                "text": f"仅显示前 {len(shown)} 条，共 {len(rows)} 条；完整数据可调用插件 /report 接口获取。",
            })
    else:
        out.append({
            "component": "VAlert",
            "props": {
                "type": "success" if not result.get("errors") else "warning",
                "variant": "tonal",
                "class": "mb-2",
                "text": "未发现缺集（与 TMDB 已播出集数对比）。" if not result.get("errors") else "本次扫描未得到有效缺集结果，请查看上方错误与日志。",
            },
        })

    out.append(_logs_panel(logs))
    return out


def _logs_panel(logs: List[str]) -> dict:
    """生成运行日志折叠面板。"""
    if not logs:
        return {
            "component": "VAlert",
            "props": {"type": "info", "variant": "tonal", "density": "compact", "class": "mt-3", "text": "暂无运行日志。"},
        }
    lines = list(reversed(logs))
    return {
        "component": "VExpansionPanels",
        "props": {"class": "mt-3"},
        "content": [{
            "component": "VExpansionPanel",
            "content": [
                {
                    "component": "VExpansionPanelTitle",
                    "text": f"运行日志 · 最近 {len(lines)} 条",
                },
                {
                    "component": "VExpansionPanelText",
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "text-caption text-break py-1"},
                            "text": line,
                        }
                        for line in lines
                    ],
                },
            ],
        }],
    }
