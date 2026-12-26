"""原生 Vuetify 配置、详情和仪表板。动态文本从不作为 HTML 输出。"""

from json import dumps

from .engine import execution_result, run_errors
from .evidence import completed, selection

MANUAL_FAILURE = "本轮未完成，请查看插件日志"

DEFAULTS = {
    "enabled": False,
    "dry_run": True,
    "notify": True,
    "once": False,
    "server": "",
    "user": "",
    "trigger_mode": "storage",
    "threshold": 90,
    "episode_threshold": 20,
    "cron": "0 * * * *",
    "mapping": "",
    "roots": [],
    "subscriptions": [],
    "subscription_filter": "",
}


def size(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(value) < 1024:
            return f"{value:.1f} {unit}" if unit != "B" else f"{value} B"
        value /= 1024
    return f"{value:.1f} EiB"


def node(component, text="", children=(), **props):
    return {"component": component, "props": props, "content": list(children), "text": str(text)}


def label(text, css="text-body-2"):
    return node("div", text, **{"class": css, "style": "overflow-wrap:anywhere"})


def title(text, *, level="h3", css="text-subtitle-1 font-weight-bold"):
    return node(level, text, **{"class": css, "style": "overflow-wrap:anywhere"})


def alert(text, kind="info", **props):
    return node(
        "VAlert",
        type=kind,
        variant="tonal",
        density="compact",
        children=[
            node(
                "VSheet",
                text,
                tag="span",
                style="background:transparent;color:rgb(var(--v-theme-on-surface))",
                **{"class": "no-blur"},
            ),
        ],
        **props,
    )


def sub_item(sub):
    status = "已完成" if completed(sub) else f"从第 {sub.start_episode or 1} 集开始"
    props = {"subtitle": f"{status} · 共 {sub.total_episode or '未知'} 集"}
    if sub.poster and sub.poster.startswith(("https://", "http://")):
        props["prependAvatar"] = sub.poster
    return {"title": f"{sub.name}  S{sub.season:02}", "value": selection(sub), "props": props}


def form_label(text, css="text-body-2"):
    return node("VSheet", text, tag="span", color="transparent", **{"class": f"no-blur d-block {css}"})


def subscription_picker(subs):
    """使用宿主的多选按钮组，把现有订阅标识原样写回配置。"""
    if not subs:
        return [form_label("暂无可管理的剧季。", "text-body-2 text-medium-emphasis")]

    cards = []
    for sub in subs:
        item = sub_item(sub)
        poster = item["props"].get("prependAvatar")
        thumbnail = (
            node("VImg", src=poster, cover=True, width=32, height=44, alt="", **{"aria-hidden": True})
            if poster
            else node("VIcon", "mdi-television", size=19, **{"aria-hidden": True})
        )
        thumb = node(
            "VSheet",
            tag="span",
            children=[thumbnail],
            **{
                "class": "no-blur rounded d-flex align-center justify-center bg-surface-variant",
                "style": "width:32px;height:44px;flex:none;overflow:hidden",
            },
        )
        status = "已完成" if completed(sub) else f"从 E{sub.start_episode or 1:02} 开始"
        progress = f"S{sub.season:02} · {status}"
        # FormRender 将 show 作为表达式处理。搜索文本以 JSON 字符串字面量插入。
        search_text = dumps(f"{sub.name.lower()} s{sub.season:02} 第{sub.season}季 {status.lower()}")
        visible = f'{search_text}.includes(String(subscription_filter || "").trim().toLowerCase())'
        selected = f'(subscriptions || []).includes("{item["value"]}")'
        cards.append(
            node(
                "VBtn",
                value=item["value"],
                type="button",
                variant="tonal",
                color="primary",
                border=True,
                height=64,
                minWidth=0,
                show=visible,
                title=f"{item['title']} · {item['props']['subtitle']}",
                **{"class": "rounded-lg text-none", "aria-pressed": f"{{{{ {selected} }}}}"},
                children=[
                    node(
                        "VSheet",
                        tag="span",
                        color="transparent",
                        children=[
                            thumb,
                            node(
                                "VSheet",
                                tag="span",
                                color="transparent",
                                children=[
                                    form_label(sub.name, "text-body-2 font-weight-medium text-truncate"),
                                    form_label(progress, "text-caption text-medium-emphasis text-truncate"),
                                ],
                                style="min-width:0",
                                **{"class": "no-blur"},
                            ),
                            node(
                                "VIcon",
                                icon=f'{{{{ {selected} ? "mdi-check-circle" : "mdi-circle-outline" }}}}',
                                size=16,
                                **{"class": "ms-auto flex-shrink-0", "aria-hidden": True},
                            ),
                        ],
                        **{
                            "class": "no-blur d-flex align-center ga-2 text-left px-2",
                            "style": "position:absolute;inset:0",
                        },
                    )
                ],
            )
        )
    return [
        node(
            "VTextField",
            model="subscription_filter",
            label="搜索剧名或季号",
            clearable=True,
            density="compact",
            prependInnerIcon="mdi-magnify",
            hideDetails=True,
            **{"class": "mb-3"},
        ),
        node(
            "VBtnToggle",
            model="subscriptions",
            multiple=True,
            children=cards,
            **{
                "role": "group",
                "aria-label": "选择要管理的剧季",
                "style": "display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,176px),1fr));"
                "gap:8px;height:auto;overflow:visible",
            },
        ),
        form_label("点击卡片勾选或取消，保存后生效。", "text-caption text-medium-emphasis mt-2"),
    ]


def form(servers, roots, subs):
    def field(kind, key, name, **props):
        return node(kind, model=key, label=name, density="compact", **props)

    def toggle(key, name):
        return field("VSwitch", key, name)

    def grid(*children):
        return node(
            "VRow", children=[node("VCol", children=[child], cols=12, sm=6) for child in children], dense=True
        )

    def section(name, icon, *children):
        return node(
            "VCard",
            variant="flat",
            color="transparent",
            border=True,
            **{"class": "no-blur pa-3 d-flex flex-column ga-2"},
            children=[
                node(
                    "VSheet",
                    color="transparent",
                    **{"class": "no-blur d-flex align-center ga-2 mb-1"},
                    children=[
                        node("VIcon", f"mdi-{icon}", size=18, color="primary"),
                        form_label(name, "text-subtitle-2 font-weight-bold"),
                    ],
                ),
                *children,
            ],
        )

    enabled = node(
        "VBtnToggle",
        model="enabled",
        mandatory=True,
        density="comfortable",
        variant="tonal",
        color="primary",
        border=True,
        **{"role": "group", "aria-label": "插件状态"},
        children=[
            node(
                "VBtn",
                caption,
                value=value,
                type="button",
                prependIcon=icon,
                **{"aria-pressed": f"{{{{ enabled === {dumps(value)} }}}}"},
            )
            for caption, value, icon in [
                ("停用插件", False, "mdi-pause-circle-outline"),
                ("启用插件", True, "mdi-check-circle-outline"),
            ]
        ],
    )
    trigger_tabs = node(
        "VTabs",
        model="trigger_mode",
        density="compact",
        height=36,
        **{"aria-label": "清理触发条件", "class": "mb-1"},
        children=[
            node(
                "VTab",
                "按存储使用率",
                value="storage",
                id="cleanup-trigger-storage",
                **{"aria-controls": "cleanup-limit-storage"},
            ),
            node(
                "VTab",
                "按订阅在库集数",
                value="episodes",
                id="cleanup-trigger-episodes",
                **{"aria-controls": "cleanup-limit-episodes"},
            ),
        ],
    )

    volume_picker = field(
        "VSelect",
        "roots",
        "媒体库目录",
        items=sorted(roots),
        multiple=True,
        chips=True,
        closableChips=True,
        clearable=True,
        noDataText="没有可选项",
    )
    limits = node(
        "VWindow",
        model="trigger_mode",
        touch=False,
        **{"class": "px-1 pt-2 mx-n1 mt-n2"},
        children=[
            node(
                "VWindowItem",
                value="storage",
                id="cleanup-limit-storage",
                role="tabpanel",
                **{"aria-labelledby": "cleanup-trigger-storage"},
                children=[
                    field(
                        "VTextField",
                        "threshold",
                        "存储使用率超过",
                        type="number",
                        min=1,
                        max=99,
                        suffix="%",
                    ),
                ],
            ),
            node(
                "VWindowItem",
                value="episodes",
                id="cleanup-limit-episodes",
                role="tabpanel",
                **{"aria-labelledby": "cleanup-trigger-episodes"},
                children=[
                    field(
                        "VTextField",
                        "episode_threshold",
                        "单个订阅在库超过",
                        type="number",
                        min=1,
                        max=99999,
                        suffix="集",
                        hint="按在订起始集或完成历史的剧集范围统计，同一集的不同版本只计一次。",
                        persistentHint=True,
                    ),
                ],
            ),
        ],
    )
    sections = [
        section(
            "运行方式",
            "power",
            grid(enabled, toggle("dry_run", "仅检查（保留订阅和文件）")),
            alert(
                "正式清理会直接移除库内视频。存储允许时请继续做种，启用前请核对其他插件的删除联动。",
                "warning",
                show="enabled === true && dry_run === false",
            ),
        ),
        section(
            "定时检查",
            "clock-outline",
            trigger_tabs,
            grid(field("VTextField", "cron", "检查时间（五段 Cron）", placeholder="0 * * * *"), limits),
        ),
        section(
            "媒体库与 Plex",
            "folder-play-outline",
            volume_picker,
            grid(
                field("VSelect", "server", "Plex 服务器", items=sorted(servers)),
                field("VTextField", "user", "Plex 用户名或账号 ID", placeholder="留空使用 MP 连接账号"),
            ),
            field(
                "VTextarea",
                "mapping",
                "路径映射（可选，每行一组）",
                rows=1,
                autoGrow=True,
                placeholder="/plex/剧集 => /media/剧集",
                hint="左侧填 Plex 路径，右侧填 MoviePilot 容器路径。路径相同时留空。",
                persistentHint=True,
            ),
        ),
        section("管理剧季", "television-guide", *subscription_picker(subs)),
        section(
            "通知与首次检查",
            "bell-outline",
            grid(toggle("notify", "发送清理结果通知"), toggle("once", "保存后检查可清理文件")),
            form_label(
                "首次使用建议保留「仅检查」，保存后到插件详情页核对结果。", "text-caption text-medium-emphasis"
            ),
        ),
    ]
    return [node("VForm", children=sections, **{"class": "d-flex flex-column ga-3"})], dict(DEFAULTS)


def summary(report):
    if report["preview"]:
        return f"检查 · 可清理 {report['planned']} 集 · 文件合计 {size(report['estimate'])}"
    if report["removed"]:
        return f"执行 · 已移除 {report['removed']} 集 · 文件合计 {size(report['bytes'])}"
    return "执行 · 已推进订阅起始集"


def delta_text(report):
    messages = []
    for disk in report["disks"]:
        if "delta" in disk:
            change = f"可用空间变化 {size(disk['delta'])}"
            if "later" in disk:
                change += f"　复测 {size(disk['later'])}"
            messages.append(" · ".join(disk["roots"]) + "　" + change)
    return messages


def chip(text, icon, color="primary"):
    return node(
        "VChip",
        text,
        prependIcon=f"mdi-{icon}",
        size="small",
        color=color,
        variant="tonal",
    )


def row_layout(*children):
    return node("div", children=children, **{"class": "d-flex flex-wrap align-center ga-2"})


def card_grid(children, width=165):
    return node(
        "div",
        children=children,
        style=f"display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,{width}px),1fr));gap:8px",
    )


def action_button(text, icon, api, *, method="GET", params=None, **props):
    button = node("VBtn", text, prependIcon=f"mdi-{icon}", size="small", minHeight=36, **props)
    button["events"] = {"click": {"api": api, "method": method, "params": params or {}}}
    return button


def controls(config, state, plugin_id):
    enabled = config.get("enabled") is True
    preview = config.get("dry_run") is not False
    busy = state["queued"] or state["running"]
    endpoint = f"plugin/{plugin_id}"
    activity = (
        chip("执行中", "progress-clock")
        if state["running"]
        else chip("已提交", "clock-outline")
        if state["queued"]
        else chip("插件已停用", "pause-circle-outline", "secondary")
        if not enabled
        else chip("已启用", "check-circle-outline", "success")
    )
    trigger_mode = config.get("trigger_mode", "storage")
    condition = {
        "storage": f"存储使用率超过 {config['threshold']}% 时触发",
        "episodes": f"单个订阅在库超过 {config['episode_threshold']} 集时触发",
    }.get(trigger_mode, "")
    if preview:
        condition = f"仅检查 · {condition}" if condition else "仅检查"
    return node(
        "VCard",
        variant="flat",
        color="transparent",
        border=True,
        **{
            "class": "no-blur pa-3",
            "style": "border-radius:var(--app-surface-radius,12px)",
        },
        children=[
            node(
                "div",
                **{"class": "d-flex flex-wrap align-center justify-space-between ga-2"},
                children=[
                    row_layout(
                        node("span", role="status", children=[activity]),
                        label(condition, "text-caption text-medium-emphasis"),
                    ),
                    row_layout(
                        action_button(
                            "手动执行",
                            "play",
                            f"{endpoint}/run-once",
                            method="POST",
                            params={"preview": False},
                            color="primary",
                            variant="flat",
                            title="按当前清理条件运行一次",
                            disabled=busy or not enabled,
                        ),
                        action_button(
                            "检查可清理文件",
                            "file-search-outline",
                            f"{endpoint}/run-once",
                            method="POST",
                            params={"preview": True},
                            color="primary",
                            variant="tonal",
                            title="检查所选媒体库，保留订阅和文件",
                            disabled=busy,
                        ),
                        action_button(
                            "刷新结果",
                            "refresh",
                            f"{endpoint}/run-status",
                            variant="text",
                            **{"aria-label": "刷新结果"},
                        ),
                    ),
                ],
            ),
            *(
                [
                    node(
                        "VProgressLinear",
                        indeterminate=True,
                        rounded=True,
                        color="primary",
                        height=4,
                        **{"class": "mt-3", "aria-label": "清理任务进度"},
                    ),
                ]
                if busy
                else []
            ),
        ],
    )


def overview_disk(disk, *, show_paths=False):
    color = "warning" if disk["over"] else "primary"
    names = " · ".join(root.rstrip("/").rsplit("/", 1)[-1] or root for root in disk["roots"])
    return node(
        "div",
        **{"class": "py-2", "title": " · ".join(disk["roots"])},
        children=[
            row_layout(
                node("VIcon", "mdi-harddisk", size=16, color=color),
                label(names, "text-body-2 font-weight-medium"),
                label(f"{disk['percent']:.1f}%", "text-body-2 font-weight-bold"),
                *([label("已超阈值", "text-caption font-weight-medium")] if disk["over"] else []),
            ),
            node(
                "VProgressLinear",
                modelValue=disk["percent"],
                height=4,
                rounded=True,
                color=color,
                **{"class": "my-1", "aria-label": f"{names}存储使用率"},
            ),
            label(f"可用 {size(disk['free'])} / {size(disk['total'])}", "text-caption text-medium-emphasis"),
            *([label(" · ".join(disk["roots"]), "text-caption text-medium-emphasis")] if show_paths else []),
        ],
    )


def volume_summary(volumes):
    if not volumes:
        return [label("暂无可用的媒体库容量数据。", "text-body-2 text-medium-emphasis")]
    ordered = sorted(volumes, key=lambda disk: (-disk["percent"], disk["roots"]))
    content = [overview_disk(ordered[0])]
    if len(ordered) > 1:
        content.append(
            panels(
                [
                    panel(
                        label(f"其他 {len(ordered) - 1} 个存储卷"),
                        [overview_disk(disk) for disk in ordered[1:]],
                    )
                ]
            )
        )
    return content


def panel(heading, content):
    return node(
        "VExpansionPanel",
        children=[
            node("VExpansionPanelTitle", children=[heading], **{"class": "py-2"}),
            node("VExpansionPanelText", children=content),
        ],
    )


def panels(children):
    return node(
        "VExpansionPanels",
        children=children,
        variant="accordion",
        **{"class": "border rounded-lg"},
    )


def signed_size(value):
    return ("+" if value > 0 else "") + size(value)


def episode_row(item):
    first, last = item["first"], item["last"]
    episode = f"E{first:02}" if first == last else f"E{first:02}–E{last:02}"
    fields = [
        label(episode, "text-body-2 font-weight-bold"),
        label(size(item["size"]), "text-caption"),
    ]
    if item["links"] > 1:
        fields.append(chip("硬链接", "link-variant", "secondary"))
    return node(
        "div",
        children=[row_layout(*fields), label(item["path"], "text-caption text-medium-emphasis")],
        **{"class": "py-2"},
    )


def series_panel(report, row):
    preview = report["preview"]
    files = [
        item
        for item in row["files"]
        if item["status"] != "已看且库文件缺失" and (preview or item["status"] == "已移除")
    ]
    episodes = {n for item in files for n in range(item["first"], item["last"] + 1)}
    items = [label(row["name"], "text-body-2 font-weight-medium")]
    if row.get("completed"):
        items.append(chip("已完成订阅", "check-circle-outline", "secondary"))
    if episodes:
        items.append(
            chip(f"{'可清理' if preview else '移除'} {len(episodes)} 集", "television-play", "secondary")
        )
    if row.get("watched_through") and preview:
        items.append(label(f"已看至 E{row['watched_through']:02}", "text-caption"))
    if (row.get("committed") or preview) and row["new"] != row["old"]:
        action = "已推进" if row.get("committed") else "计划"
        items.append(label(f"{action} E{row['old']:02} → E{row['new']:02}", "text-caption"))
    if row.get("retained_torrent"):
        items.append(chip("整包保留", "package-variant-closed", "secondary"))
    if files:
        return panel(row_layout(*items), [episode_row(item) for item in files])
    return row_layout(*items)


def report_details(report):
    rows = [
        series_panel(report, row)
        for row in report["rows"]
        if row.get("committed") or (report["preview"] and (row["files"] or row.get("retained_torrent")))
    ]
    folded = [row for row in rows if row["component"] == "VExpansionPanel"]
    return [
        *([panels(folded)] if folded else []),
        *[row for row in rows if row["component"] != "VExpansionPanel"],
    ]


def report_caption(report):
    trigger = {"manual": "手动", "scheduled": "定时"}.get(report.get("trigger"))
    return " · ".join(part for part in (report["time"], trigger) if part)


def report_heading(report):
    episodes = report["removed"]
    if episodes:
        status = chip(f"移除 {episodes} 集", "check-circle-outline", "success")
    else:
        status = chip("已推进订阅", "arrow-right-circle-outline", "secondary")
    return row_layout(status, label(report_caption(report), "text-caption text-medium-emphasis"))


def subscription_card(sub):
    status = "已完成" if completed(sub) else f"起订 E{sub.start_episode or 1:02}"
    poster = sub.poster if sub.poster and sub.poster.startswith(("https://", "http://")) else None
    thumbnail = (
        node("VImg", src=poster, cover=True, width=30, height=40, alt="")
        if poster
        else node("VIcon", "mdi-television", size=18, color="primary")
    )
    return node(
        "VCard",
        variant="tonal",
        hover=True,
        border=True,
        rounded="lg",
        **{
            "class": "no-blur",
            "aria-label": sub.name,
            "style": "border-radius:var(--app-control-radius,10px)",
        },
        children=[
            node(
                "VCardText",
                **{"class": "d-flex align-center ga-2 pa-2", "style": "min-height:56px"},
                children=[
                    node(
                        "div",
                        children=[thumbnail],
                        **{
                            "class": "rounded d-flex align-center justify-center overflow-hidden bg-surface-variant",
                            "style": "width:30px;height:40px;flex:none",
                            "aria-hidden": True,
                        },
                    ),
                    node(
                        "div",
                        title=sub.name,
                        **{"style": "min-width:0"},
                        children=[
                            label(sub.name, "text-body-2 font-weight-medium text-truncate"),
                            label(
                                f"S{sub.season:02} · {status}",
                                "text-caption text-medium-emphasis",
                            ),
                        ],
                    ),
                ],
            ),
        ],
    )


def record_list(history):
    if not history:
        return [label("暂无清理或起订集推进记录", "text-body-2 text-medium-emphasis")]
    records = []
    for report in history[:6]:
        result = []
        if report["removed"]:
            result.append(label(f"文件 {size(report['bytes'])}", "text-caption"))
            deltas = [disk.get("later", disk.get("delta")) for disk in report["disks"]]
            if samples := [value for value in deltas if value is not None]:
                result.append(label(f"可用空间 {signed_size(sum(samples))}", "text-caption"))
        records.append(panel(report_heading(report), [row_layout(*result), *report_details(report)]))
    return [panels(records)]


def manual_feedback(manual, history, state):
    """Show the latest manual outcome without including diagnostic details."""
    if state["running"] or state["queued"]:
        return []
    if state.get("error"):
        return [alert(MANUAL_FAILURE, "warning", role="status")]
    if not manual or (history and manual["time"] < history[0]["time"]):
        return []
    feedback = [alert(MANUAL_FAILURE, "warning", role="status")] if run_errors(manual) else []
    if execution_result(manual):
        return feedback
    caption = label(report_caption(manual), "text-caption text-medium-emphasis")
    if manual["preview"] and manual["planned"]:
        text = f"检查可清理 {manual['planned']} 集"
    elif manual["preview"] and any(row.get("retained_torrent") for row in manual["rows"]):
        text = "检查结果 · 整包保留"
    elif not feedback:
        return [row_layout(label("本轮无清理结果"), caption)]
    else:
        return feedback
    return [*feedback, panels([panel(row_layout(label(text), caption), report_details(manual))])]


def page(config, volumes, subs, history, manual, state, plugin_id):
    selected_keys = set(config.get("subscriptions") or ())
    selected = [subscription_card(sub) for sub in subs if selection(sub) in selected_keys]
    history = [report for report in history if execution_result(report)]
    return [
        node(
            "div",
            **{"class": "d-flex flex-column ga-3"},
            children=[
                controls(config, state, plugin_id),
                *manual_feedback(manual, history, state),
                node(
                    "section",
                    children=[
                        title("管理中的订阅", css="text-subtitle-2 mb-2"),
                        card_grid(selected, 145)
                        if selected
                        else label("在设置中选择要管理的剧季", "text-body-2 text-medium-emphasis"),
                    ],
                ),
                node(
                    "section",
                    children=[
                        title("媒体库存储", css="text-subtitle-2"),
                        *volume_summary(volumes),
                    ],
                ),
                node(
                    "section",
                    children=[
                        title("执行记录", css="text-subtitle-2 mb-2"),
                        *record_list(history),
                    ],
                ),
            ],
        )
    ]


def dashboard(volumes, history):
    latest = next((report for report in history if execution_result(report)), None)
    return [
        node(
            "div",
            children=[
                *volume_summary(volumes),
                *([node("VDivider"), report_heading(latest)] if latest else []),
            ],
            **{"class": "d-flex flex-column ga-2"},
        )
    ]
