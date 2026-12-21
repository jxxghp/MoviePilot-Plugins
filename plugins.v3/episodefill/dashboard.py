"""使用宿主组件展示任务摘要、来源覆盖和分组队列。"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .metadata import LABELS


def button(title, key, color="primary"):
    return {
        "component": "VBtn",
        "text": title,
        "props": {"variant": "tonal", "size": "small", "color": color, "class": "ma-1"},
        "events": {
            "click": {
                "api": f"plugin/EpisodeFill/{key}",
                "method": "post",
                "params": {},
            }
        },
    }


def line(text, css="text-body-2 my-1"):
    return {"component": "div", "text": str(text), "props": {"class": css}}


def block(title, children):
    return {
        "component": "VCard",
        "props": {"variant": "outlined", "class": "mb-3 pa-4"},
        "content": [line(title, "text-subtitle-1 font-weight-bold mb-2"), *children],
    }


def panels(title, items):
    return {
        "component": "VExpansionPanels",
        "props": {"variant": "accordion", "class": "my-2"},
        "content": [
            {
                "component": "VExpansionPanel",
                "content": [
                    {"component": "VExpansionPanelTitle", "text": title},
                    {"component": "VExpansionPanelText", "content": items},
                ],
            }
        ],
    }


def view(totals, state, zone):
    now = datetime.now(ZoneInfo(zone))
    days = totals.get("days", {})
    week = [now.date() - timedelta(days=i) for i in range(6, -1, -1)]
    series = [days.get(d.isoformat(), 0) for d in week]
    counts = [
        ("今日补全", series[-1]),
        ("七天补全", sum(series)),
        ("累计补全", totals.get("total", 0)),
        ("等待重试", len(state.get("jobs", {}))),
    ]
    cols = [
        {
            "component": "VCol",
            "props": {"cols": 6, "md": 3},
            "content": [block(k, [line(v, "text-h4 text-primary")])],
        }
        for k, v in counts
    ]
    result = [{"component": "VRow", "content": cols}]
    chart = []
    for d, n in zip(week, series):
        chart.append(
            {
                "component": "div",
                "props": {"class": "d-flex align-center ga-3 my-1"},
                "content": [
                    line(d.strftime("%m/%d")),
                    {
                        "component": "VProgressLinear",
                        "props": {
                            "color": "primary",
                            "height": 7,
                            "rounded": True,
                            "modelValue": n * 100 / max(1, max(series)),
                        },
                    },
                    line(n),
                ],
            }
        )
    result.append(block("近七天 · 正式补全次数", chart))
    metrics = []
    for name, c in sorted(totals.get("sources", {}).items()):
        calls = c.get("calls", 0)
        rate = f"{c.get('hits', 0) / calls:.0%}" if calls else "—"
        metrics.append(
            line(
                f"{name} · 有数据 {rate} / 请求 {calls} · 采用 {c.get('used', 0)} 字段 · 缓存 {c.get('cache', 0)} · 异常 {c.get('errors', 0)} · 冷却跳过 {c.get('paused', 0)}"
            )
        )
    result.append(
        block(
            "资料源 · 返回非空结果的请求占比",
            metrics or [line("正式查询后显示，不包含试跑。")],
        )
    )
    groups = defaultdict(list)
    for job in state.get("jobs", {}).values():
        groups[job.get("group", "")].append(job)
    cards = []
    for key, jobs in sorted(groups.items(), key=lambda x: -len(x[1])):
        name = jobs[0].get("name") or "旧版队列 · 下次检查后分组"
        reasons = Counter(
            "等待刷新" if j.get("refresh") else j.get("reason", "待复查") for j in jobs
        )
        fields = Counter(LABELS.get(f, f) for j in jobs for f in j.get("missing", []))
        due = min(j["due"] for j in jobs)
        stamp = (
            datetime.fromtimestamp(due, now.tzinfo).strftime("%m-%d %H:%M")
            if due > now.timestamp()
            else "已到期"
        )
        parts = [
            line(" · ".join(f"{k} {v}" for k, v in (fields + reasons).items())),
            line("下次复查 " + stamp),
        ]
        if key.isdigit():
            parts.append(button("单独重试", "group/" + key + "/retry"))
            if not any(j.get("refresh") for j in jobs):
                parts.append(
                    button("忽略此剧或影片", "group/" + key + "/ignore", "warning")
                )
        cards.append(block(f"{name} · {len(jobs)} 项", parts))
    result.append(
        panels(f"待处理 · {len(groups)} 组", cards or [line("当前范围没有待处理项")])
    )
    ignored = state.get("ignored", {})
    if ignored:
        result.append(
            panels(
                "已忽略",
                [
                    button("重新启用 " + name, "group/" + k + "/resume")
                    for k, name in ignored.items()
                ],
            )
        )
    return result
