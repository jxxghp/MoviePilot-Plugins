"""使用宿主组件展示任务摘要、来源覆盖和分组队列。"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .metadata import LABELS


def actions(*items):
    """按钮间留出固定空隙，窄屏自动换行。"""
    return {
        "component": "div",
        "props": {"class": "d-flex flex-wrap align-center ga-3 my-4"},
        "content": list(items),
    }


def button(title, key, color="primary", *, size="small"):
    return {
        "component": "VBtn",
        "text": title,
        "props": {
            "variant": "tonal",
            "size": size,
            "color": color,
            "class": "ma-1",
        },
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
        "props": {"variant": "outlined", "class": "mb-4 pa-4 rounded-lg"},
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


def row(*cells, css="d-flex align-center justify-space-between flex-wrap ga-2"):
    return {"component": "div", "props": {"class": css}, "content": list(cells)}


def bar(value, color="primary"):
    return {
        "component": "VProgressLinear",
        "props": {
            "modelValue": value,
            "color": color,
            "height": 6,
            "rounded": True,
            "class": "my-2",
        },
    }


def task(stats):
    phase = stats.get("phase", "暂无记录")
    active = phase in ("检查中", "补全中")
    kind = {
        "full": "全量检查",
        "scheduled": "定时检查",
        "transfer": "入库检查",
        "due": "自动重试",
        "retry": "手动重试",
        "manual": "手动检查",
        "restore": "备份恢复",
    }.get(stats.get("kind"), "补全任务")
    tone = (
        "error"
        if phase == "任务中断"
        else "primary"
        if active
        else "success"
        if phase == "已结束"
        else "medium-emphasis"
    )
    content = [
        row(
            line(kind, "text-h6 font-weight-bold"),
            line(phase, "font-weight-bold text-" + tone),
        )
    ]
    if stats:
        content.append(
            row(
                line(stats.get("day", ""), "text-caption text-medium-emphasis"),
                line(
                    "本次待重试 " + str(stats.get("pending", 0)),
                    "text-caption text-medium-emphasis",
                ),
            )
        )
        content.append(
            row(
                *[
                    {
                        "component": "div",
                        "content": [
                            line(
                                f"{stats.get(key, 0):,}",
                                "text-h6 font-weight-bold "
                                + (
                                    "text-error"
                                    if key == "failed" and stats.get(key)
                                    else ""
                                ),
                            ),
                            line(label, "text-caption text-medium-emphasis"),
                        ],
                    }
                    for key, label in (
                        ("scanned", "扫描"),
                        ("matched", "匹配"),
                        ("skipped", "跳过"),
                        ("cached", "复用检查"),
                        ("failed", "失败"),
                    )
                ],
                css="d-flex justify-space-between flex-wrap ga-3 my-3",
            )
        )
    if active and stats.get("total"):
        done, total = stats.get("done", 0), stats["total"]
        eta = stats.get("eta")
        content.extend(
            [
                row(
                    line(f"已处理 {done} / {total}"),
                    line(f"预计还需 {eta} 秒" if eta is not None else "估算中"),
                ),
                bar(100 * done / total),
            ]
        )
    primary = (
        button("停止任务", "stop", "warning", size="default")
        if active
        else button("重试缺项", "retry", size="default")
    )
    content.append(
        actions(primary, button("检测配置", "check", "secondary", size="default"))
    )
    return {
        "component": "VCard",
        "props": {"variant": "outlined", "class": "rounded-lg px-4 pt-4 mb-4"},
        "content": content,
    }


def view(totals, state, zone):
    now = datetime.now(ZoneInfo(zone))
    days = totals.get("days", {})
    week = [now.date() - timedelta(days=i) for i in range(6, -1, -1)]
    series = [days.get(d.isoformat(), 0) for d in week]
    counts = [
        ("今日补全", series[-1], "primary"),
        ("近七天", sum(series), "primary"),
        ("累计补全", totals.get("total", 0), "success"),
        ("当前待重试", len(state.get("jobs", {})), "warning"),
    ]
    cols = [
        {
            "component": "VCol",
            "props": {"cols": 6, "md": 3},
            "content": [
                {
                    "component": "VCard",
                    "props": {
                        "variant": "tonal",
                        "color": color,
                        "class": "pa-4 rounded-lg",
                    },
                    "content": [
                        line(label, "text-body-2 mb-1"),
                        line(f"{n:,}", "text-h5 font-weight-bold"),
                    ],
                }
            ],
        }
        for label, n, color in counts
    ]
    result = [
        {
            "component": "VRow",
            "props": {"class": "mb-1", "dense": True},
            "content": cols,
        }
    ]
    chart = []
    for d, n in zip(week, series):
        chart.append(
            row(
                line(
                    "今天" if d == week[-1] else d.strftime("%m/%d"),
                    "text-caption text-no-wrap",
                ),
                {
                    "component": "div",
                    "props": {"class": "flex-grow-1"},
                    "content": [
                        bar(
                            n * 100 / max(1, max(series)),
                            "primary" if d == week[-1] else "info",
                        )
                    ],
                },
                line(n, "text-body-2 font-weight-medium"),
                css="d-flex align-center ga-3 my-1",
            )
        )
    attempts = totals.get("attempts", 0)
    complete = totals.get("complete", 0)
    rate = f"{complete / attempts:.1%}" if attempts else "—"
    quality = [
        line(rate, "text-h4 text-success font-weight-bold"),
        bar(100 * complete / attempts if attempts else 0, "success"),
        line(
            f"全部补齐 {complete} 次，尝试 {attempts} 次"
            if attempts
            else "等待首次正式补全"
        ),
        line(
            "从 1.5 起统计，重试计入尝试次数。试跑和单独刷新不计入。",
            "text-caption text-medium-emphasis mt-2",
        ),
    ]
    result.append(
        {
            "component": "VRow",
            "props": {"dense": True},
            "content": [
                {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 6},
                    "content": [block(title, items)],
                }
                for title, items in [
                    ("近七天补全趋势", chart),
                    ("全部缺项补齐率", quality),
                ]
            ],
        }
    )
    metrics = []
    for name, c in sorted(
        totals.get("sources", {}).items(),
        key=lambda x: (-x[1].get("written", 0), -x[1].get("calls", 0), x[0]),
    ):
        calls, hits = c.get("calls", 0), c.get("hits", 0)
        rate = 100 * hits / calls if calls else 0
        metrics.append(
            {
                "component": "div",
                "props": {"class": "mb-4"},
                "content": [
                    row(
                        line(name, "font-weight-medium"),
                        line(
                            f"已提交 {c.get('written', 0)} 个字段",
                            "text-primary text-body-2",
                        ),
                    ),
                    bar(rate),
                    row(
                        line(
                            f"有结果 {hits} / {calls}（{rate:.0f}%）"
                            if calls
                            else "无外部查询",
                            "text-caption",
                        ),
                        line(
                            f"缓存 {c.get('cache', 0)} · 异常 {c.get('errors', 0)} · 冷却 {c.get('paused', 0)}",
                            "text-caption text-error"
                            if c.get("errors")
                            else "text-caption text-medium-emphasis",
                        ),
                    ),
                ],
            }
        )
    sources = panels(
        f"资料源表现 · {len(metrics)} 个来源",
        [
            line(
                "按已提交字段数排序，提交量从 1.5 起统计。横条表示查询有结果的比例。",
                "text-caption text-medium-emphasis mb-4",
            ),
            *metrics,
        ]
        if metrics
        else [line("正式查询后显示")],
    )
    groups = defaultdict(list)
    causes = Counter()
    for ident, job in state.get("jobs", {}).items():
        groups[job.get("group", "")].append({**job, "id": ident})
        causes["等待刷新" if job.get("refresh") else job.get("reason", "待复查")] += 1
    if causes:
        result.append(
            block(
                "待重试原因",
                [
                    row(line(k), line(f"{v} 项", "font-weight-medium text-warning"))
                    for k, v in causes.most_common()
                ],
            )
        )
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
            line("Emby #" + key + " · 下次复查 " + stamp),
        ]
        detail = defaultdict(list)
        for j in sorted(
            jobs, key=lambda j: (j.get("season") or 0, j.get("episode") or 0)
        ):
            s, e = j.get("season"), j.get("episode")
            tag = (
                f"S{s:02}E{e:02}"
                if isinstance(s, int) and isinstance(e, int)
                else "#" + j["id"]
            )
            fields = (
                "、".join(LABELS.get(f, f) for f in j.get("missing", [])) or "待核对"
            )
            detail[(fields, j.get("reason") or "待复查")].append(tag)
        parts.append(
            panels(
                "查看缺项明细",
                [
                    line(f"{f} · {r} ｜ " + "、".join(tags))
                    for (f, r), tags in detail.items()
                ],
            )
        )
        if key.isdigit():
            if key in state.get("paused", {}):
                parts.append(button("继续重试", "group/" + key + "/unpause"))
                cards.append(block(f"{name} · 已暂停", parts))
                continue
            singles = [
                button(f"S{j['season']:02}E{j['episode']:02}", "single/" + j["id"])
                for j in jobs
                if j["id"].isdigit()
                and isinstance(j.get("episode"), int)
                and isinstance(j.get("season"), int)
            ]
            if singles:
                parts.append(panels("按集重试", [actions(*singles)]))
            buttons = [
                button("单独重试", "group/" + key + "/retry"),
                button("暂停重试", "group/" + key + "/pause", "secondary"),
            ]
            if not any(j.get("refresh") for j in jobs):
                buttons.append(
                    button("忽略此剧或影片", "group/" + key + "/ignore", "warning")
                )
            parts.append(actions(*buttons))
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
    result.append(sources)
    return result


def audit(data, preview, query, field):
    """将 Emby 在库字段统计和最近一次试跑分开展示。"""
    inv = data.get("inventory", {})
    result = []
    if inv:
        total = sum(v["total"] for v in inv.values())
        missing = sum(v["missing"] for v in inv.values())
        pct = round(100 * (total - missing) / max(1, total), 1)
        cards = []
        for key, v in sorted(inv.items(), key=lambda t: -t[1]["missing"]):
            if query and query.casefold() not in (v["name"] + " " + key).casefold():
                continue
            if field in LABELS and not v["fields"].get(field):
                continue
            if not v["missing"] and not query:
                continue
            cards.append(
                line(
                    f"{v['name']} · #{key} · 共 {v['total']} 项 ｜ "
                    + " · ".join(
                        f"{label} {v['fields'].get(k, 0)}"
                        for k, label in LABELS.items()
                    )
                )
            )
        result.append(
            block(
                "Emby 资料完整度",
                [
                    line(f"{pct}% · {total - missing} / {total} 项四个字段齐全"),
                    bar(pct),
                    line(
                        "最近一次全库扫描时的在库数据，含标题、简介、图片、日期。以下统计为各字段缺项数。"
                    ),
                    panels(
                        f"作品明细 · {len(cards)}",
                        cards[:120]
                        + (
                            [line("仅显示前 120 组，可在设置里搜索")]
                            if len(cards) > 120
                            else []
                        ),
                    ),
                ],
            )
        )
    issues = list(data.get("duplicates", [])) + list(preview.get("issues", {}).values())
    issues = [line(v) for v in issues if not query or query.casefold() in v.casefold()]
    result.append(
        panels(f"匹配异常 · {len(issues)}", issues[:100] or [line("当前没有匹配异常")])
    )
    changes = [
        line(t)
        for t in reversed(preview.get("changes", []))
        if not query or query.casefold() in t.casefold()
    ]
    if changes:
        result.append(
            panels(
                ("试跑预览" if preview.get("dry") else "最近提交") + " · 修改前后",
                changes,
            )
        )
    return result
