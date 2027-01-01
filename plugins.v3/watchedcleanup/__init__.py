"""MoviePilot 已看剧集清理。"""

from copy import deepcopy
from threading import Lock, Timer
from typing import Annotated
from uuid import uuid4

from app.schemas import Response
from apscheduler.triggers.cron import CronTrigger
from fastapi import Body, Depends, HTTPException
from pydantic import BaseModel, StrictBool

from . import views
from .engine import (
    PROGRESS_FAILURE,
    Cleanup,
    Journal,
    cleanup_limits,
    execution_result,
    now,
    progress_failures,
    reason,
    remeasure,
    run_errors,
)
from .evidence import automatically_managed, selection
from .moviepilot import MoviePilot
from .platform import (
    MediaServerHelper,
    MessageType,
    _PluginBase,
    get_current_active_superuser,
    logger,
    scheduler,
    settings,
)
from .storage import disk_rows, volumes


class QueueData(BaseModel):
    """Whether the one-shot request was accepted by the host."""

    queued: bool


class RunStatusData(BaseModel):
    """Read-only state shown by the plugin page."""

    running: bool
    queued: bool
    error: str = ""


class WatchedCleanup(_PluginBase):
    """定时检查触发条件，按同季观看进度推进订阅并移除符合条件的文件。"""

    plugin_name = "已看剧集清理"
    plugin_desc = "按存储或在库集数条件，依据 Plex 已看进度管理剧季，只清理媒体库视频硬链接。"
    plugin_icon = "watchedcleanup-v3.png"
    plugin_version = "1.4.0"
    plugin_author = "zyk1172"
    author_url = "https://github.com/zyk1172"
    plugin_config_prefix = "watchedcleanup_"
    plugin_order = 50
    auth_level = 1
    _config = views.DEFAULTS
    _stopped = True

    def __init__(self):
        super().__init__()
        self._run_gate = Lock()
        self._running = False
        self._manual_ticket = None
        self._manual_missing_report = False
        self._local_jobs = {}

    def init_plugin(self, config=None):
        with self._run_gate:
            self._cancel_local_jobs()
            self._manual_ticket = None
            self._manual_missing_report = False
            saved = deepcopy(config or {})
            current = {**deepcopy(views.DEFAULTS), **saved}
            # Preserve the previously authorized single threshold during upgrade.
            mode = current.pop("trigger_mode", None)
            if mode == "storage":
                current["episode_threshold"] = 0
            elif mode == "episodes":
                current["threshold"] = 0
            elif mode is not None:
                current.update(threshold=0, episode_threshold=0)
            if current.get("auto_manage_new") is not True:
                current.pop("auto_manage_since", None)
            elif not current.get("auto_manage_since"):
                current["auto_manage_since"] = now()
            check_once = current.get("once") is True
            if check_once:
                current["once"] = False
            self._config = current
            self._stopped = False
        if mode is not None or check_once or saved.get("auto_manage_since") != current.get("auto_manage_since"):
            self.update_config(current)
        self._trigger = None
        try:
            self._trigger = CronTrigger.from_crontab(self._config["cron"], timezone=settings.TZ)
        except (TypeError, ValueError, AttributeError):
            logger.warning("已看剧集清理 Cron 无效，定时任务已停用")
        if check_once and not self._schedule("preview", self.preview_once, "已看剧集清理 · 检查可清理文件", 3):
            logger.warning("已看剧集清理未能注册设置页提交的检查任务")
        if self.get_state() and self._config.get("dry_run") is False:
            try:
                history = Journal(self.get_data_path()).read("history", [])
                pending = next((report for report in history if progress_failures(report)), None)
                if pending:
                    self._schedule(
                        "progress-" + pending["id"],
                        self.recheck,
                        "已看剧集清理 · 复核订阅进度",
                        10,
                        report_id=pending["id"],
                        measure_space=False,
                    )
            except Exception as exc:
                logger.warning(f"已看剧集清理读取待复核记录失败 {reason(exc)}")

    def _cancel_local_jobs(self):
        for timer in self._local_jobs.values():
            timer.cancel()
        self._local_jobs.clear()

    def _schedule(self, job, func, name, delay, **kwargs):
        add_job = getattr(scheduler, "add_plugin_once_job", None)
        if add_job is None:

            def run():
                with self._run_gate:
                    if self._local_jobs.get(job) is not timer or self._stopped:
                        return
                    self._local_jobs.pop(job)
                func(**kwargs)

            timer = Timer(delay, run)
            timer.daemon = True
            with self._run_gate:
                if self._stopped or job in self._local_jobs:
                    return False
                self._local_jobs[job] = timer
                timer.start()
            return True
        try:
            return add_job(self.__class__.__name__, job, func, name, delay_seconds=delay, func_kwargs=kwargs)
        except Exception as exc:
            logger.warning(f"已看剧集清理调度失败 {reason(exc)}")
            return False

    def get_state(self):
        return not self._stopped and self._config.get("enabled") is True

    @staticmethod
    def get_command():
        return []

    def get_api(self):
        admin = [Depends(get_current_active_superuser)]
        return [
            {
                "path": "/run-once",
                "endpoint": self.queue_once,
                "methods": ["POST"],
                "auth": "bear",
                "dependencies": admin,
                "summary": "手动清理或检查可清理文件",
                "response_model": Response[QueueData],
            },
            {
                "path": "/run-status",
                "endpoint": self.run_status,
                "methods": ["GET"],
                "auth": "bear",
                "dependencies": admin,
                "summary": "查询清理任务状态",
                "response_model": Response[RunStatusData],
            },
        ]

    def queue_once(self, preview: Annotated[StrictBool, Body(embed=True)] = True) -> Response[QueueData]:
        """使用宿主调度器提交一次性任务。手动执行沿用已保存的清理条件和开关。"""
        with self._run_gate:
            if self._stopped or (not preview and not self.get_state()):
                raise HTTPException(409, "请先在设置中启用插件并保存")
            if self._running or self._manual_ticket:
                return Response[QueueData](success=True, message="已有任务在处理", data=QueueData(queued=False))
            ticket = uuid4().hex
            self._manual_ticket = ticket
            self._manual_missing_report = False
            is_preview = preview or self._config.get("dry_run") is not False

        name = "检查可清理文件" if is_preview else "手动清理"
        if not self._schedule(
            f"manual-{ticket}", self._run, f"已看剧集清理 · {name}", 0, manual=preview, ticket=ticket
        ):
            with self._run_gate:
                if self._manual_ticket == ticket:
                    self._manual_ticket = None
                    self._manual_missing_report = True
            logger.warning("已看剧集清理调度器未能接受手动任务")
            raise HTTPException(503, "本次任务暂未提交")
        return Response[QueueData](success=True, message="任务已提交", data=QueueData(queued=True))

    def run_status(self) -> Response[RunStatusData]:
        """Use the host response envelope, including message even when empty."""
        with self._run_gate:
            return Response[RunStatusData](
                success=True,
                data=RunStatusData(
                    running=self._running,
                    queued=bool(self._manual_ticket) and not self._running,
                    error=views.MANUAL_FAILURE if self._manual_missing_report else "",
                ),
            )

    def get_service(self):
        if not self.get_state() or not self._trigger:
            return []
        return [
            {
                "id": "WatchedCleanup.Check",
                "name": "已看剧集清理 · 检查清理条件",
                "trigger": self._trigger,
                "func": self.check,
                "kwargs": {},
            }
        ]

    def stop_service(self):
        with self._run_gate:
            self._cancel_local_jobs()
            self._stopped = True
            self._manual_ticket = None
            self._manual_missing_report = False
            self._config = deepcopy(views.DEFAULTS)

    def check(self):
        if self.get_state():
            return self._run(False)

    def preview_once(self):
        if not self._stopped:
            return self._run(True)

    def _run(self, manual, ticket=None):
        with self._run_gate:
            if self._stopped or self._running or self._manual_ticket != ticket:
                return None
            self._running = True
            config = self._config
        trigger = "manual" if ticket or manual else "scheduled"
        report = None
        try:
            report = self._execute(manual, config, trigger)
            return report
        finally:
            with self._run_gate:
                self._running = False
                if trigger == "manual" and self._config is config:
                    self._manual_missing_report = report is None
                if self._manual_ticket == ticket:
                    self._manual_ticket = None

    def _execute(self, manual, config, trigger):
        try:
            cleanup = Cleanup(
                MoviePilot(self.systemconfig),
                Journal(self.get_data_path()),
                config,
                lambda: not self._stopped and self._config is config,
            )
            report = cleanup.run(manual, trigger=trigger)
        except Exception as exc:
            message = reason(exc)
            logger.error(f"已看剧集清理未能完成 {message}")
            return None
        for message in dict.fromkeys(run_errors(report)):
            logger.warning(f"已看剧集清理 {message}")
        if report["removed"] or progress_failures(report):
            self._schedule(
                "space-" + report["id"], self.recheck, "已看剧集清理 · 空间复测", 120, report_id=report["id"]
            )
        if execution_result(report):
            logger.info(f"已看剧集清理 {views.summary(report)}")
            if config.get("notify") is True:
                lines = [views.summary(report), *views.delta_text(report)]
                lines += [
                    f"{r['name']} 起始集 {r['old']} → {r['new']}" for r in report["rows"] if r.get("committed")
                ]
                try:
                    self.post_message(
                        mtype=MessageType.Plugin, title="已看剧集清理 · 本轮结果", text="\n".join(lines)
                    )
                except Exception as exc:
                    logger.warning(f"清理结果通知发送失败 {reason(exc)}")
        return report

    def recheck(self, report_id, measure_space=True):
        """空间复测和订阅缺集复核共用报告锁。"""
        if not self.get_state():
            return
        try:
            config = self._config
            log = Journal(self.get_data_path())
            with log.exclusive():
                history = log.read("history", [])
                for report in history:
                    if report["id"] == report_id:
                        if measure_space and report["removed"]:
                            remeasure(report["disks"], "later")
                        if config.get("dry_run") is False:
                            self._retry_progress(report, config)
                        log.write("history", history)
                        break
        except Exception as exc:
            logger.warning(f"已看剧集清理结果复核失败 {reason(exc)}")

    def _retry_progress(self, report, config):
        pending = progress_failures(report)
        if not pending:
            return
        host = MoviePilot(self.systemconfig)
        configured = set(config.get("subscriptions") or [])
        current = {selection(sub): sub for sub in host.subscriptions()}
        for row, previous in pending:
            if not self.get_state() or self._config is not config:
                return
            sub = current.get(row["key"])
            if not sub or (sub.start_episode or 1) != row["new"]:
                continue
            if row["key"] not in configured and not automatically_managed(sub, config):
                continue
            try:
                host.refresh(sub)
            except Exception as exc:
                failure = PROGRESS_FAILURE + reason(exc)
                row["progress_error"] = failure
                if previous in report["errors"]:
                    report["errors"].remove(previous)
                report["errors"].append(failure)
                logger.warning(f"已看剧集清理 {sub.name} {failure}")
            else:
                if previous in report["errors"]:
                    report["errors"].remove(previous)
                row.pop("progress_error", None)
                row["progress_refreshed"] = now()
                logger.info(f"已看剧集清理 {sub.name} 订阅进度已复核")

    def get_form(self):
        servers, roots, subs = [], [], []
        try:
            host = MoviePilot(self.systemconfig)
            roots, _ = host.choices()
            subs = host.managed_subscriptions()
            servers = list(MediaServerHelper().get_services(type_filter="plex"))
        except Exception as exc:
            logger.warning(f"已看剧集清理读取设置选项失败 {reason(exc)}")
        return views.form(servers, roots, subs, self._config)

    def _data(self):
        disks, history, subs = [], [], []
        manual = None
        try:
            log = Journal(self.get_data_path())
            history = log.read("history", [])
            manual = log.read("manual-result", None)
        except Exception as exc:
            logger.warning(f"已看剧集清理读取报告失败 {reason(exc)}")
        try:
            host = MoviePilot(self.systemconfig)
            subs = host.managed_subscriptions()
            if not self._config.get("roots"):
                return disks, subs, history, manual
            roots, _ = host.directories(self._config)
            mounts, failed = volumes(roots)
            storage_limit, _ = cleanup_limits(self._config)
            disks = disk_rows(mounts, storage_limit)
            for name in failed:
                logger.warning(f"已看剧集清理目录或挂载不可用 {name}")
        except Exception as exc:
            logger.warning(f"已看剧集清理读取状态失败 {reason(exc)}")
        return disks, subs, history, manual

    def get_page(self):
        return views.page(
            self._config, *self._data(), self.run_status().data.model_dump(), self.__class__.__name__
        )

    def get_dashboard_meta(self):
        return [{"key": "storage", "name": "已看剧集清理"}]

    def get_dashboard(self, key="storage", **kwargs):
        disks, _, history, _ = self._data()
        return (
            {"cols": 12, "md": 6},
            {"title": "已看剧集清理", "refresh": 120},
            views.dashboard(disks, history),
        )
