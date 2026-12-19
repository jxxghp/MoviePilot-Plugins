import time
from collections import deque
from pathlib import Path
from threading import Event, Thread
from typing import ClassVar

from app.schemas import Response
from app.schemas.types import EventType, SystemConfigKey
from app.sdk.config import settings
from app.sdk.events import eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from apscheduler.triggers.cron import CronTrigger

from . import engine
from .library import directories, scopes
from .metadata import LABELS


class EpisodeFill(_PluginBase):
    """在指定媒体库内查缺补漏，不替换已有有效资料。"""

    plugin_name = "智能元数据补全"
    plugin_desc = "按媒体库或文件夹补齐电影和电视剧分集的标题、简介及分集剧照，保留已有资料。支持试跑、NFO 备份和 Emby 单项刷新。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/EpisodeFill.png"
    plugin_version = "1.3.0"
    plugin_author = "formqi"
    author_url = "https://github.com/formqi/moviepilot-plugins"
    plugin_config_prefix = "episodefill_"
    plugin_order = 10
    user_level = 1
    defaults: ClassVar[dict] = {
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
        "fields": ["title", "plot", "image"],
        "auto": False,
        "delay": 5,
        "incremental": True,
        "retry": True,
        "create": False,
        "notify": False,
        "workers": 2,
        "retention": 0,
        "backup": "",
        "restore": False,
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
        self.arrival = 0
        if self.cfg["once"] or self.cfg["restore"]:
            kind = "restore" if self.cfg["restore"] else "manual"
            self.cfg["restore"] = False
            self.cfg["once"] = False
            self.update_config(self.cfg)
            Thread(
                target=self.execute,
                args=(kind, self.cancel, self.cfg.copy()),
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
            cfg["zone"] = settings.TZ
            cfg["kind"] = kind
            cfg["_key"] = getattr(settings, "TMDB_API_KEY", "")
            for name in ("days", "limit", "retention"):
                if not str(cfg[name] or 0).isdigit():
                    raise ValueError("天数、上限只能填非负整数")
            if str(cfg["workers"]) not in ("1", "2"):
                raise ValueError("请选择有效并发数")
            if kind == "due" and (
                cfg["dry"]
                or not engine.due(data_dir, engine.scope_id(servers[key], roots))
            ):
                return
            n = len(
                engine.run(data_dir, cfg, available, roots, servers[key], stop.is_set)
            )
            logger.info(f"智能元数据补全完成，匹配 {n} 项")
            if cfg["notify"] and not stop.is_set():
                self.post_message(
                    title="智能元数据补全",
                    text=engine.summary(engine.read(data_dir / "progress.json")),
                )
            return True
        except BlockingIOError:
            engine.record(data_dir, "已有补刮任务，跳过本次请求")
        except Exception as exc:  # noqa: BLE001 - 隔离宿主任务，错误消息不输出凭据
            msg = (
                str(exc)
                if type(exc) is ValueError and str(exc)[:1] in "请所未天检"
                else type(exc).__name__
            )
            engine.record(data_dir, "任务中断 " + msg)
            logger.error("智能元数据补全 " + msg)

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer(self, event):
        """集中处理连续入库事件，等待媒体服务器完成识别。"""
        if (
            not getattr(self, "cfg", {}).get("auto")
            or not self.get_state()
            or self.arrival
        ):
            return
        transfer = (event.event_data or {}).get("transferinfo")
        target = (
            transfer.get("target_item")
            if isinstance(transfer, dict)
            else getattr(transfer, "target_item", None)
        )
        storage = (
            target.get("storage")
            if isinstance(target, dict)
            else getattr(target, "storage", None)
        )
        if storage and storage != "local":
            return
        delay = str(self.cfg.get("delay") or 5)
        self.arrival = time.time() + 60 * (
            min(120, max(1, int(delay))) if delay.isdigit() else 5
        )

    def tick(self):
        """一分钟合并检查，冲突时保留入库请求。"""
        if self.arrival and time.time() >= self.arrival:
            previous = self.arrival
            self.arrival = 0
            if not self.execute("transfer") and not self.arrival:
                self.arrival = max(previous, time.time() + 300)
        if self.cfg["retry"] and not self.cfg["dry"]:
            self.execute("due")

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
                {
                    "id": "EpisodeFill" + key,
                    "name": name,
                    "trigger": trigger,
                    "func": self.execute,
                    "kwargs": {"kind": key},
                }
            )
        if self.cfg["auto"] or self.cfg["retry"] and not self.cfg["dry"]:
            jobs.append(
                {
                    "id": "EpisodeFillQueue",
                    "name": "入库与补刮重试",
                    "trigger": CronTrigger(minute="*", timezone=settings.TZ),
                    "func": self.tick,
                    "kwargs": {},
                }
            )
        return jobs

    def get_form(self):
        """动态生成媒体库选择和任务设置。"""
        available, servers = self.options()

        def field(kind, key, label, **props):
            """生成绑定配置字段的表单控件。"""
            return {"component": kind, "props": dict(model=key, label=label, **props)}

        def row(*cols):
            """按控件数量平分栅格。"""
            return {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 12 // len(cols)},
                        "content": [c],
                    }
                    for c in cols
                ],
            }

        switches = [
            field("VSwitch", k, v, color="primary")
            for k, v in [
                ("enabled", "启用定时任务"),
                ("once", "立即运行一次"),
                ("dry", "仅试跑"),
            ]
        ]
        items = [
            {"title": f"{name} · {path}", "value": path}
            for path, name in available.items()
        ]
        fields = [
            row(*switches),
            row(
                field("VSwitch", "auto", "整理完成后检查"),
                field(
                    "VTextField",
                    "delay",
                    "入库延迟（分钟）",
                    type="number",
                    min=1,
                    max=120,
                ),
                field("VSwitch", "incremental", "增量检查"),
            ),
            row(
                field("VSwitch", "retry", "自动重试"),
                field("VSwitch", "notify", "完成通知"),
                field("VSwitch", "create", "创建缺失的 NFO"),
            ),
            row(
                field(
                    "VSelect",
                    "fields",
                    "补刮字段",
                    items=[{"title": v, "value": k} for k, v in LABELS.items()],
                    multiple=True,
                    chips=True,
                ),
                field("VSelect", "workers", "备用来源并发数", items=[1, 2]),
            ),
            row(
                field(
                    "VTextField",
                    "retention",
                    "备份保留天数（0 不清理）",
                    type="number",
                    min=0,
                )
            ),
            row(
                field(
                    "VSelect",
                    "backup",
                    "恢复备份",
                    items=self.backup_items(),
                    clearable=True,
                ),
                field("VSwitch", "restore", "确认恢复一次"),
            ),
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
            {
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal"},
                "text": "媒体库与文件夹取并集。只扫子目录时请清空媒体库选择。立即运行保存后自动复位，不受天数限制。仅试跑不会写入。周日用 sun。默认仅处理已有 NFO。创建和恢复需要关闭试跑。恢复本插件创建的文件时会撤销创建。",
            },
        ]
        return [{"component": "VForm", "content": fields}], {
            **self.defaults,
            "server": next(iter(servers)) if len(servers) == 1 else "",
        }

    def backup_items(self):
        """显示带校验摘要的可恢复备份。"""
        items = []
        for folder, data in engine.backups(self.get_data_path()):
            name = Path(data["path"]).name
            stamp = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(folder.stat().st_mtime)
            )
            items.append({"title": f"{stamp} · {name}", "value": folder.name})
            if len(items) >= 200:
                break
        return items

    def api_stop(self):
        """当前任务协作停止，不影响下次定时任务。"""
        self.cancel.set()
        self.cancel = Event()
        return Response(success=True, message="已请求停止")

    def api_retry(self):
        """仅重试当前库失败或缺资料的条目。"""
        Thread(
            target=self.execute,
            args=("retry", self.cancel, self.cfg.copy()),
            daemon=True,
        ).start()
        return Response(success=True, message="已提交重试")

    def get_api(self):
        return [
            {
                "path": "/" + key,
                "endpoint": fn,
                "methods": ["POST"],
                "auth": "bear",
                "summary": name,
                "response_model": Response,
            }
            for key, fn, name in (
                ("stop", self.api_stop, "停止补刮"),
                ("retry", self.api_retry, "重试缺项"),
            )
        ]

    def get_page(self):
        """显示进度、操作和逐项变更。"""
        base = self.get_data_path()
        stats = engine.read(base / "progress.json")
        msg = engine.summary(stats)
        if stats.get("eta") is not None:
            msg += (
                f" · 进度 {stats['done']}/{stats['total']} · 预计剩余 {stats['eta']} 秒"
            )
        result = [
            {
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal"},
                "text": msg,
            }
        ]
        if stats.get("total"):
            result.append(
                {
                    "component": "VProgressLinear",
                    "props": {
                        "modelValue": 100 * stats.get("done", 0) / stats["total"],
                        "color": "primary",
                    },
                }
            )
        result.append(
            {
                "component": "div",
                "content": [
                    {
                        "component": "VBtn",
                        "text": title,
                        "props": {"variant": "tonal", "color": color},
                        "events": {
                            "click": {
                                "api": f"plugin/{self.__class__.__name__}/{key}",
                                "method": "post",
                                "params": {},
                            }
                        },
                    }
                    for key, title, color in (
                        ("stop", "停止任务", "warning"),
                        ("retry", "重试缺项", "primary"),
                    )
                ],
            }
        )
        path = base / "history.log"
        if path.exists():
            with path.open(encoding="utf-8", errors="replace") as stream:
                result.extend(
                    {"component": "div", "text": line.strip()}
                    for line in reversed(deque(stream, 60))
                )
        return result

    def stop_service(self):
        """通知现有任务在下一项前停止。"""
        if hasattr(self, "cancel"):
            self.cancel.set()
