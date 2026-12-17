from collections import deque
from threading import Event, Thread

from app.schemas.types import SystemConfigKey
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from apscheduler.triggers.cron import CronTrigger

from . import engine
from .library import directories, scopes


class EpisodeFill(_PluginBase):
    """在指定媒体库内查缺补漏，不替换已有有效资料。"""

    plugin_name = "智能元数据补全"
    plugin_desc = "按媒体库或文件夹补齐电影和电视剧分集的标题、简介及分集剧照，保留已有资料。支持试跑、NFO 备份和 Emby 单项刷新。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/EpisodeFill.png"
    plugin_version = "1.2.0"
    plugin_author = "formqi"
    author_url = "https://github.com/formqi/moviepilot-plugins"
    plugin_config_prefix = "episodefill_"
    plugin_order = 10
    user_level = 1
    defaults = {
        "enabled": False,
        "dry": True,
        "once": False,
        "target": "",
        "cron": "0 3 * * *",
        "fullcron": "",
        "days": 0,
        "limit": 0,
        "libraries": [],
        "folders": "",
        "server": "",
    }

    def options(self):
        """从当前 MP 设置读取本地目录和启用的 Emby 实例。"""
        available = directories(
            self.systemconfig.get(SystemConfigKey.Directories) or []
        )
        servers = {
            s["name"]: s["config"]
            for s in self.systemconfig.get(SystemConfigKey.MediaServers) or []
            if s.get("enabled") and s.get("type") == "emby"
        }
        return available, servers

    def init_plugin(self, config=None):
        """保存一次性请求前复位开关，防止重载触发重复执行。"""
        self.stop_service()
        self.cancel = Event()
        self.cfg = {**self.defaults, **(config or {})}
        if self.cfg["once"]:
            self.cfg["once"] = False
            self.update_config(self.cfg)
            Thread(
                target=self.execute,
                args=("manual", self.cancel, self.cfg.copy()),
                daemon=True,
            ).start()

    def get_state(self):
        """返回自动任务的启用状态。"""
        return bool(self.cfg["enabled"])

    def execute(self, kind="manual", stop=None, cfg=None):
        """冻结本次范围，手动任务不沿用近期天数。"""
        cfg = cfg or self.cfg.copy()
        stop = stop or self.cancel
        if stop.is_set():
            return
        data_dir = self.get_data_path()
        try:
            available, servers = self.options()
            roots = scopes(cfg["libraries"], cfg["folders"] or "", available)
            key = cfg["server"] or (next(iter(servers)) if len(servers) == 1 else "")
            if key not in servers:
                raise ValueError("请选择已启用的 Emby 服务")
            if kind != "manual":
                cfg["target"] = ""
            if kind != "scheduled":
                cfg["days"] = 0
            for name in ("days", "limit"):
                if not str(cfg[name] or 0).isdigit():
                    raise ValueError("天数、上限只能填非负整数")
            n = len(
                engine.run(data_dir, cfg, available, roots, servers[key], stop.is_set)
            )
            logger.info(f"智能元数据补全完成，匹配 {n} 项")
        except BlockingIOError:
            engine.record(data_dir, "已有补刮任务，跳过本次请求")
        except Exception as exc:
            msg = (
                str(exc)
                if type(exc) is ValueError and str(exc)[:1] in "请所未天检"
                else type(exc).__name__
            )
            engine.record(data_dir, "任务中断 " + msg)
            logger.error("智能元数据补全 " + msg)

    def get_service(self):
        """按宿主时区分别注册近期和全量 Cron。"""
        if not self.get_state():
            return []
        jobs = []
        for key, name, field in [
            ("scheduled", "智能元数据补全", "cron"),
            ("full", "媒体库全量检查", "fullcron"),
        ]:
            expr = (self.cfg[field] or "").strip()
            if not expr:
                continue
            try:
                trigger = CronTrigger.from_crontab(expr, timezone=settings.TZ)
            except ValueError:
                logger.error(name + " Cron 表达式错误，已跳过")
                continue
            jobs.append(
                dict(
                    id="EpisodeFill" + key,
                    name=name,
                    trigger=trigger,
                    func=self.execute,
                    kwargs={"kind": key},
                )
            )
        return jobs

    def get_form(self):
        """动态生成媒体库选择和任务设置。"""
        available, servers = self.options()

        def field(kind, key, label, **props):
            """生成绑定配置字段的表单控件。"""
            return dict(component=kind, props=dict(model=key, label=label, **props))

        def row(*cols):
            """按控件数量平分栅格。"""
            return dict(
                component="VRow",
                content=[
                    dict(
                        component="VCol",
                        props=dict(cols=12, md=12 // len(cols)),
                        content=[c],
                    )
                    for c in cols
                ],
            )

        switches = [
            field("VSwitch", k, v, color="primary")
            for k, v in [
                ("enabled", "启用定时任务"),
                ("once", "立即运行一次"),
                ("dry", "仅试跑"),
            ]
        ]
        items = [
            dict(title=f"{name} · {path}", value=path)
            for path, name in available.items()
        ]
        fields = [
            row(*switches),
            row(
                field(
                    "VSelect",
                    "server",
                    "Emby 服务",
                    items=list(servers),
                    clearable=True,
                ),
                field(
                    "VSelect",
                    "libraries",
                    "MP 媒体库",
                    items=items,
                    multiple=True,
                    chips=True,
                    clearable=True,
                ),
            ),
            row(
                field(
                    "VTextarea",
                    "folders",
                    "附加文件夹，每行一个 MP 容器内绝对路径",
                    rows=2,
                )
            ),
            row(
                field("VTextField", "cron", "定时任务 Cron（分 时 日 月 周）"),
                field("VTextField", "fullcron", "全量检查 Cron（可留空）"),
            ),
            row(
                field(
                    "VTextField",
                    "days",
                    "定时检查最近多少天（0 为全部）",
                    type="number",
                    min=0,
                ),
                field(
                    "VTextField",
                    "limit",
                    "每次最多补多少项（0 为不限）",
                    type="number",
                    min=0,
                ),
            ),
            row(
                field(
                    "VTextField",
                    "target",
                    "仅本次指定片名或剧名，可留空，多个用 | 分隔",
                )
            ),
            dict(
                component="VAlert",
                props={"type": "info", "variant": "tonal"},
                text="媒体库与文件夹取并集。只扫子目录时请清空媒体库选择。立即运行保存后自动复位，不受天数限制。仅试跑不会写入。周日用 sun。只处理 Emby 已入库且有 NFO 的本地电影和分集。",
            ),
        ]
        return [dict(component="VForm", content=fields)], {
            **self.defaults,
            "server": next(iter(servers)) if len(servers) == 1 else "",
        }

    def get_api(self):
        """不对外暴露额外接口。"""
        return []

    def get_page(self):
        """倒序展示最近六十条记录。"""
        path = self.get_data_path() / "history.log"
        lines = ["暂无记录"]
        if path.exists():
            with path.open() as f:
                lines = deque(f, 60)
        return [
            {
                "component": "div",
                "text": s.strip()
                .replace("title", "标题")
                .replace("plot", "简介")
                .replace("image", "剧照"),
            }
            for s in reversed(lines)
        ]

    def stop_service(self):
        """通知现有任务在下一项前停止。"""
        if hasattr(self, "cancel"):
            self.cancel.set()
