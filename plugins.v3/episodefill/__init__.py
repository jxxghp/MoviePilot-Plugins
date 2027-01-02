import time
from collections import deque
from pathlib import Path
from threading import Event, Lock, Thread
from typing import ClassVar

from app.schemas import Response
from app.schemas.types import EventType, SystemConfigKey
from app.sdk.config import settings
from app.sdk.events import eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from apscheduler.triggers.cron import CronTrigger

from . import dashboard, engine
from .library import directories, scopes
from .metadata import LABELS


class EpisodeFill(_PluginBase):
    """在指定媒体库内查缺补漏，不替换已有有效资料。"""

    plugin_name = "智能元数据补全"
    plugin_desc = "按媒体库或文件夹补齐电影和电视剧分集的标题、简介及分集剧照，保留已有资料。支持试跑、NFO 备份和 Emby 单项刷新。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/EpisodeFill.png"
    plugin_version = "1.6.0"
    plugin_author = "formqi"
    author_url = "https://github.com/formqi/moviepilot-plugins"
    plugin_config_prefix = "episodefill_"
    plugin_order = 10
    user_level = 1
    defaults: ClassVar[dict] = {
        "preset": "custom",
        "enabled": False,
        "dry": True,
        "once": False,
        "target": "",
        "mapping": "",
        "query": "",
        "filter_field": "",
        "season": "",
        "episode": "",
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
        self.cfg["libraries"] = self.cfg["libraries"] or []
        # 只有旧版已启用定时且选定范围的实例才迁移，保留明确关闭的设置。
        legacy = (
            config
            and "auto" not in config
            and config.get("enabled")
            and (config.get("libraries") or config.get("folders"))
            and "days" in config
            and config.get("cron")
        )
        if legacy:
            self.cfg["auto"] = True
        self.arrival = 0
        self.arrival_lock = Lock()
        self.transfers = {}
        self.fallback = False
        self.confirm_restore = None
        self.confirm_batch = None
        if self.cfg.get("preset") in ("recent", "all"):
            recent = self.cfg["preset"] == "recent"
            self.cfg.update(
                incremental=recent,
                auto=recent,
                days=14 if recent else 0,
                retry=True,
                preset="custom",
            )
            self.update_config(self.cfg)
        elif legacy and not (self.cfg["once"] or self.cfg["restore"]):
            self.update_config(self.cfg)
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
                cfg.update(target="", season="", episode="")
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
            if kind == "transfer" and (cfg.get("_unseen") or cfg.get("_deferred")):
                with self.arrival_lock:
                    # 达到本轮上限的文件已被 Emby 识别，不消耗未入库重试次数。
                    for path in cfg.get("_deferred", []):
                        self.transfers.setdefault(path, 0)
                    for path in cfg.get("_unseen", []):
                        tries = cfg.get("_paths", {}).get(path, 0)
                        if tries < 3:
                            self.transfers.setdefault(path, tries + 1)
                    if self.transfers and not self.arrival:
                        self.arrival = time.time() + 300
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
        if not getattr(self, "cfg", {}).get("auto") or not self.get_state():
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
        path = (
            target.get("path")
            if isinstance(target, dict)
            else getattr(target, "path", None)
        )
        typ = (
            target.get("type")
            if isinstance(target, dict)
            else getattr(target, "type", None)
        )
        with self.arrival_lock:
            if (
                path
                and Path(path).is_absolute()
                and typ != "dir"
                and len(self.transfers) < 500
            ):
                self.transfers[str(Path(path).resolve())] = 0
            else:
                self.fallback = True
            if not self.arrival:
                self.arrival = time.time() + 60 * (
                    min(120, max(1, int(delay))) if delay.isdigit() else 5
                )

    def tick(self):
        """取走已累积的文件，检查期间新入库的事件留给下一轮。"""
        with self.arrival_lock:
            ready = self.arrival and time.time() >= self.arrival
            if ready:
                paths, fallback = self.transfers, self.fallback
                self.arrival, self.transfers, self.fallback = 0, {}, False
        if ready:
            cfg = {**self.cfg, "_paths": {} if fallback else paths}
            if not self.execute("transfer", cfg=cfg):
                with self.arrival_lock:
                    self.transfers.update(paths)
                    self.fallback |= fallback
                    if not self.arrival:
                        self.arrival = time.time() + 300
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
                    "func_kwargs": {"kind": key},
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
                    "手动指定片名或剧名，多个用 | 分隔",
                ),
                field("VTextField", "season", "季号（须指定单剧，从 1 开始）"),
                field("VTextField", "episode", "集号（须指定季，留空整季）"),
            ),
            {
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal"},
                "text": "媒体库与文件夹取并集。只扫子目录时请清空媒体库选择。立即运行保存后自动复位，不受天数限制。仅试跑不会写入。周日用 sun。默认仅处理已有 NFO。创建和恢复需要关闭试跑。恢复本插件创建的文件时会撤销创建。",
            },
        ]
        # 主页面按使用顺序排列，低频选项收在高级设置。
        (
            switches_row,
            arrivals,
            retries,
            selection,
            retention,
            restore,
            library,
            folders,
            schedule,
            limits,
            target,
            notice,
        ) = fields
        basic = [switches_row, library, folders, schedule, target]
        basic.insert(
            1,
            row(
                field(
                    "VSelect",
                    "preset",
                    "保存时应用预设（不改变试跑和启用开关）",
                    items=[
                        {"title": "保留当前设置", "value": "custom"},
                        {
                            "title": "新剧优先 · 近 14 天、入库检查、增量",
                            "value": "recent",
                        },
                        {"title": "全库补全 · 定时全扫", "value": "all"},
                    ],
                )
            ),
        )
        basic.append(
            dashboard.panels(
                "匹配纠正与详情筛选",
                [
                    row(
                        field(
                            "VTextarea",
                            "mapping",
                            "Emby 剧集编号=TMDB 剧集编号，每行一组",
                            rows=2,
                        )
                    ),
                    dashboard.line(
                        "仅影响所选 Emby 的补刮查询，不修改媒体库中的编号。冲突集跳过，请先试跑。"
                    ),
                    row(
                        field(
                            "VTextField",
                            "query",
                            "详情搜索 · 作品、编号或 S02E01",
                            clearable=True,
                        ),
                        field(
                            "VSelect",
                            "filter_field",
                            "筛选缺项",
                            clearable=True,
                            items=[
                                {"title": v, "value": k}
                                for k, v in {**LABELS, "conflict": "匹配异常"}.items()
                            ],
                        ),
                    ),
                    dashboard.line(
                        "保存后重新打开详情页。筛选只影响展示和“重试筛选结果”，不改变定时任务范围。"
                    ),
                ],
            )
        )
        basic.append(
            dashboard.panels(
                "高级设置 · 字段、入库、重试与备份",
                [arrivals, retries, selection, limits, retention, restore],
            )
        )
        basic.extend([notice, dashboard.button("检测已保存的配置", "check")])
        result = {"component": "VForm", "content": basic}
        return [result], {
            **self.defaults,
            "libraries": list(available) if len(available) == 1 else [],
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

    def context(self):
        """重新校验当前服务器和范围，禁止跨范围操作。"""
        available, servers = self.options()
        roots = scopes(self.cfg["libraries"], self.cfg["folders"] or "", available)
        name = self.cfg.get("server") or (
            next(iter(servers)) if len(servers) == 1 else ""
        )
        if name not in servers:
            raise ValueError("请选择 Emby 服务")
        server = servers[name]
        queue = self.get_data_path() / (
            "queue-" + engine.scope_id(server, roots) + ".json"
        )
        return server, roots, available, queue

    def api_check(self):
        """只读核对已保存的库映射、调度规则与 TMDB 授权。"""
        try:
            server, roots, available, _ = self.context()
            for k in ("cron", "fullcron"):
                if self.cfg[k]:
                    CronTrigger.from_crontab(self.cfg[k], timezone=settings.TZ)
            folders = engine.client(server)("Library/VirtualFolders")
            mapped = list(engine.bindings(folders, available, roots))
            if {m[3] for m in mapped} != set(roots):
                return Response(
                    success=False, message="存在未映射的媒体库，请检查挂载路径"
                )
        except Exception:  # noqa: BLE001 - 对外隐藏请求异常中的认证信息
            return Response(success=False, message="请核对已保存的服务、目录与 Cron")
        try:
            ok = engine.meta.check_api(getattr(settings, "TMDB_API_KEY", ""))
        except Exception:  # noqa: BLE001 - 对外隐藏请求异常中的认证信息
            ok = False
        return Response(
            success=ok,
            message=f"Emby 已连接，{len(roots)} 个目录已匹配。"
            + ("外部资料使用 MP 代理。" if settings.PROXY else "MP 未配置代理。")
            + ("TMDB 可用" if ok else "请检查 TMDB 密钥及代理"),
        )

    def api_group(self, group: str, action: str):
        """对当前队列中的单部作品重试、忽略或解除忽略。"""
        try:
            if not group.isdigit():
                raise ValueError
            _, _, _, q = self.context()
            with engine.exclusive(self.get_data_path()):
                state = engine.read(q)
                jobs = state.get("jobs", {})
                ignored = state.setdefault("ignored", {})
                ids = [k for k, j in jobs.items() if j.get("group") == group]
                paused = state.setdefault("paused", {})
                if action == "pause" and ids:
                    paused[group] = True
                elif action == "unpause" and group in paused:
                    paused.pop(group)
                elif action == "resume" and group in ignored:
                    ignored.pop(group)
                elif not ids:
                    raise ValueError
                elif action == "ignore" and not any(
                    jobs[k].get("refresh") for k in ids
                ):
                    paused.pop(group, None)
                    ignored[group] = jobs[ids[0]].get("name") or group
                    for k in ids:
                        jobs.pop(k)
                elif action != "retry":
                    raise ValueError
                if action != "retry":
                    engine.save(q, state)
            if action == "retry":
                Thread(
                    target=self.execute,
                    args=("retry", self.cancel, {**self.cfg, "_group": group}),
                    daemon=True,
                ).start()
            return Response(
                success=True,
                message={
                    "retry": "已提交单独重试",
                    "pause": "已暂停，保留重试记录",
                    "unpause": "已继续重试",
                    "ignore": "已忽略，可在详情页恢复",
                    "resume": "已启用，下次全量检查重新评估",
                }[action],
            )
        except BlockingIOError:
            return Response(success=False, message="任务进行中，请稍后再试")
        except ValueError, OSError:
            return Response(success=False, message="范围或队列已变化，请刷新")

    def api_prepare(self, token: str):
        """只选中备份，不在详情页单击直接改写文件。"""
        if self.cfg.get("dry"):
            return Response(success=False, message="请先在设置中关闭试跑")
        if not token.isdigit() or not any(
            i["value"] == token for i in self.backup_items()
        ):
            return Response(success=False, message="备份已变化")
        self.confirm_restore = (token, time.monotonic() + 120)
        return Response(
            success=True, message="请在两分钟内重新打开详情页，核对文件并确认恢复"
        )

    def api_restore(self, token: str):
        """二次确认后调用已有的文件和身份校验流程。"""
        pair, self.confirm_restore = self.confirm_restore, None
        if (
            not pair
            or pair[0] != token
            or time.monotonic() > pair[1]
            or self.cfg.get("dry")
        ):
            return Response(success=False, message="请重新选择备份")
        Thread(
            target=self.execute,
            args=("restore", self.cancel, {**self.cfg, "backup": token}),
            daemon=True,
        ).start()
        return Response(success=True, message="已提交恢复，请查看执行记录")

    def api_single(self, ident: str):
        """单集或筛选结果按当前队列重新取交集。"""
        try:
            _, _, _, q = self.context()
            data = engine.read(q)
            jobs = data.get("jobs", {})
            if ident == "filtered":
                ids = set(
                    engine.review.filtered(
                        jobs, self.cfg.get("query"), self.cfg.get("filter_field")
                    )
                )
            else:
                ids = {ident} if ident.isdigit() and ident in jobs else set()
            ids = {i for i in ids if jobs[i].get("group") not in data.get("paused", {})}
            if not ids:
                raise ValueError
            Thread(
                target=self.execute,
                args=("retry", self.cancel, {**self.cfg, "_ids": ids}),
                daemon=True,
            ).start()
            return Response(success=True, message=f"已提交 {len(ids)} 项")
        except (ValueError, OSError):
            return Response(success=False, message="没有可重试项，请刷新")

    def batch_choices(self):
        server, roots, _, q = self.context()
        instance = engine.digest(str(server.get("host", "")).encode())[:24]
        groups = {}
        for folder, item in engine.backups(self.get_data_path()):
            batch = item.get("batch", "")
            if (
                batch.isdigit()
                and item["server"] == instance
                and any(Path(item["path"]).is_relative_to(r) for r in roots)
            ):
                groups.setdefault(batch, []).append(folder.name)
        return groups, q.name

    def api_batch(self, batch: str, action: str):
        """批量恢复前核对范围、备份清单和确认时限。"""
        try:
            if action == "verify":
                Thread(
                    target=self.execute,
                    args=("verify", self.cancel, self.cfg.copy()),
                    daemon=True,
                ).start()
                return Response(success=True, message="已提交备份检查，请查看日志")
            groups, scope = self.batch_choices()
            if self.cfg["dry"] or batch not in groups:
                raise ValueError
            choice = (batch, scope, groups[batch])
            if action == "prepare":
                self.confirm_batch = (choice, time.monotonic() + 120)
                return Response(
                    success=True, message="请重新打开详情页核对批次并确认恢复"
                )
            pending, self.confirm_batch = self.confirm_batch, None
            if (
                action != "restore"
                or not pending
                or pending[1] < time.monotonic()
                or pending[0] != choice
            ):
                raise ValueError
            Thread(
                target=self.execute,
                args=(
                    "batch",
                    self.cancel,
                    {**self.cfg, "_batch": batch, "_tokens": groups[batch]},
                ),
                daemon=True,
            ).start()
            return Response(success=True, message="已提交批次，全部预检通过后开始恢复")
        except (ValueError, OSError):
            return Response(success=False, message="请关闭试跑并重新核对批次")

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
                ("check", self.api_check, "检查配置"),
                ("single/{ident}", self.api_single, "重试单集或筛选结果"),
                ("batch/{batch}/{action}", self.api_batch, "检查备份或按批次恢复"),
                ("group/{group}/{action}", self.api_group, "单剧管理"),
                ("prepare/{token}", self.api_prepare, "预选恢复"),
                ("restore/{token}", self.api_restore, "确认恢复"),
                ("stop", self.api_stop, "停止补刮"),
                ("retry", self.api_retry, "重试缺项"),
            )
        ]

    def get_page(self):
        """显示进度、操作和逐项变更。"""
        base = self.get_data_path()
        stats = engine.read(base / "progress.json")
        result = [dashboard.task(stats)]
        try:
            _, _, _, q = self.context()
            queue = engine.read(q)
            preview = engine.read(q.with_name(q.name.replace("queue-", "preview-")))
            query = self.cfg.get("query") or ""
            field = self.cfg.get("filter_field") or ""
            queue["jobs"] = engine.review.filtered(queue.get("jobs", {}), query, field)
            result.extend(
                dashboard.audit(
                    preview if preview.get("inventory") else queue,
                    preview,
                    query,
                    field,
                )
            )
            if query or field:
                result.append(
                    dashboard.actions(
                        dashboard.line(f"筛选结果 · {len(queue['jobs'])} 项"),
                        dashboard.button("重试筛选结果", "single/filtered"),
                    )
                )
            groups, _ = self.batch_choices()
            pending = self.confirm_batch
            items = [dashboard.button("检查备份完整性", "batch/0/verify")]
            for batch, tokens in list(groups.items())[:15]:
                stamp = time.strftime(
                    "%m-%d %H:%M:%S", time.localtime(int(batch) / 1e9)
                )
                items.append(
                    dashboard.button(
                        f"{stamp} · {len(tokens)} 项", "batch/" + batch + "/prepare"
                    )
                )
                if (
                    pending
                    and pending[1] >= time.monotonic()
                    and pending[0][0] == batch
                ):
                    result.append(
                        dashboard.block(
                            f"确认恢复 {stamp} · {len(tokens)} 项",
                            [
                                dashboard.line(
                                    "、".join(
                                        Path(data["path"]).name
                                        for folder, data in engine.backups(base)
                                        if folder.name in tokens
                                    )
                                ),
                                dashboard.button(
                                    "确认整批恢复",
                                    "batch/" + batch + "/restore",
                                    "error",
                                ),
                            ],
                        )
                    )
            result.append(
                dashboard.panels("批次与备份检查", [dashboard.actions(*items)])
            )
        except ValueError, OSError:
            queue = {}
        result.extend(
            dashboard.view(engine.read(base / "totals.json"), queue, str(settings.TZ))
        )
        choices = self.backup_items()[:20]
        if choices:
            pending = self.confirm_restore
            if pending and pending[1] >= time.monotonic():
                for choice in choices:
                    if pending[0] == choice["value"]:
                        result.append(
                            dashboard.block(
                                "核对后恢复 · " + choice["title"],
                                [
                                    dashboard.button(
                                        "确认恢复", "restore/" + pending[0], "error"
                                    )
                                ],
                            )
                        )
            result.append(
                dashboard.panels(
                    "最近备份 · 选择后需二次确认",
                    [
                        dashboard.button(i["title"], "prepare/" + i["value"])
                        for i in choices
                    ],
                )
            )
        result.append(
            dashboard.actions(
                {
                    "component": "VBtn",
                    "props": {
                        "href": "https://github.com/formqi/moviepilot-plugins#readme",
                        "target": "_blank",
                        "variant": "text",
                    },
                    "text": "使用说明与更新记录",
                },
            )
        )
        path = base / "history.log"
        if path.exists():
            with path.open(encoding="utf-8", errors="replace") as stream:
                entries = [
                    dashboard.line(item.strip(), "text-body-2 py-2 text-break")
                    for item in reversed(deque(stream, 60))
                ]
                if entries:
                    result.insert(
                        -1,
                        dashboard.panels(f"运行日志 · 最近 {len(entries)} 条", entries),
                    )
        return result

    def stop_service(self):
        """通知现有任务在下一项前停止。"""
        if hasattr(self, "cancel"):
            self.cancel.set()
