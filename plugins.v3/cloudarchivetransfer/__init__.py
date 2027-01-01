"""115 网盘秒传助手插件：定时扫描源目录，把电影与剧集按秒传策略搬运到 115 网盘目标目录。"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.util import astimezone
from fastapi import Body

from app.chain.storage import StorageChain
from app.chain.transfer import TransferChain
from app.schemas import TransferInfo
from app.schemas.types import ContentType, EventType, MediaSource, MediaType, MessageType
from app.sdk.channel import Message
from app.sdk.config import settings
from app.sdk.events import eventmanager
from app.sdk.logging import logger
from app.sdk.media import MediaInfo
from app.sdk.network import RequestUtils
from app.sdk.plugin import _PluginBase
from app.sdk.scheduler import add_plugin_once_job, remove_plugin_once_job
from app.sdk.services import ServiceConfigHelper, StorageHelper

TMDB_PATTERN = re.compile(r"\{tmdb[=_-]?(\d+)\}", re.IGNORECASE)
VIDEO_EXTS = frozenset(ext.lower() for ext in (getattr(settings, "RMT_MEDIAEXT", None) or [])) | {
    ".mkv",
    ".mp4",
    ".avi",
    ".ts",
    ".mov",
}
# 支持秒传预检的目标存储类型（宿主 115 实现提供 open/upload/init 接口）
U115_STORAGE_TYPE = "u115"
# 运行日志保留条数上限，页面按需读取最近若干条
LOG_LIMIT = 300
# 秒传预检并发度：预检只读文件 + 调用一次初始化接口，并发可以显著缩短整批耗时
RAPID_BATCH = 4
# 页面「上传队列」最多展示的文件数，避免大库把状态撑爆
TASK_FILE_LIMIT = 300
# 运行中状态落盘节流间隔（秒），任务结束时会强制落盘
STATE_SAVE_INTERVAL = 2.0
# 手动中断后自动任务（定时扫描 / 整理完成事件）的静默时长（秒），期间只有手动操作才会再启动任务
AUTO_SUPPRESS_SECONDS = 900
# TMDB 季信息缓存时长与失败退避时长（秒）
SEASON_CACHE_TTL = 6 * 3600
SEASON_FAIL_BACKOFF = 600
# 单次预检最多检查的文件数，避免超大目录把页面请求拖死
PRECHECK_FILE_LIMIT = 200
# 手动浏览/上传时向下展开目录的最大层数
UNIT_DEPTH_LIMIT = 2
# 安装标记：写在插件数据里，用于识别「卸载重装」（宿主会保留配置但清掉插件数据）
INSTALL_MARKER_KEY = "install_marker"
# 旧版本配置键：改为页面操作或常开策略后不再保留
LEGACY_KEYS = (
    "backfill",
    "extra_exts",
    "rapid_check",
    "rapid_mode",
    "rapid_retry_cron",
    "run_now",
    "run_pending_now",
)


def _default_block_exts() -> Tuple[str, ...]:
    """返回默认禁传后缀：图片与 nfo 默认不上传，可在配置里改写或清空。"""
    return ("jpg", "jpeg", "png", "nfo", "webp")


def _parse_exts(text: str, fallback: Optional[Sequence[str]] = None) -> List[str]:
    """
    把逗号或换行分隔的后缀文本解析为规范化列表。

    :param text: 配置文本，支持逗号、中文逗号或换行分隔
    :param fallback: 解析结果为空时使用的回退值；省略或为空表示允许结果为空列表
    """
    raw = str(text or "").replace("\n", ",").replace("，", ",").split(",")
    items = []
    for entry in raw:
        value = entry.strip().lstrip(".").lower()
        if value and value not in items:
            items.append(value)
    return items or (list(fallback) if fallback else [])


class CloudArchiveTransfer(_PluginBase):
    """定时扫描源目录，把电影与剧集按「可秒传才上传」的策略搬运到 115 网盘。"""

    plugin_name = "115 网盘秒传助手"
    plugin_desc = (
        "定时扫描源目录新增的电影与剧集，读取 TMDB 判断季是否完结，再按电影/已完结季/未完结季的勾选把文件搬到 115 网盘目标目录。"
        "上传前先调用秒传预检：能秒传才上传，不能秒传的文件中断并记入待重试队列，按间隔自动复查补传；"
        "待重试列表可按 TMDB 整项重试，也可展开到单季、单集重试或强制上传。支持手动选择源目录内的目录/文件走同一套预检与上传流程、"
        "禁传后缀黑名单、强制上传并可随时中断、自定义 TMDB API Key。"
    )
    plugin_icon = "clouddisk.png"
    plugin_color = "#1565C0"
    plugin_version = "2.1.2"
    plugin_author = "local"
    author_url = ""
    plugin_config_prefix = "cloudarchivetransfer_"
    plugin_order = 45
    auth_level = 2

    defaults: Dict[str, Any] = {
        "enabled": False,
        "source_path": "/media/link",
        "target_storage": "u115",
        "target_path": "/CMS/待整理/",
        "enable_movie": True,
        "enable_tv_completed": True,
        "enable_tv_incomplete": False,
        "schedules": "0 3 * * *",
        "block_exts": "jpg, jpeg, png, nfo, webp",
        "retry_interval_minutes": 10,
        "tmdb_api_key": "",
        "notify": True,
    }

    def __init__(self) -> None:
        """初始化配置、任务互斥锁与中断信号。"""
        super().__init__()
        self._cfg: Dict[str, Any] = dict(self.defaults)
        self._task_lock = threading.Lock()
        self._stop = threading.Event()
        self._task: Dict[str, Any] = {}
        self._task_seq = 0
        # 排队任务：前一个任务结束（或宿主重启前的页面连续操作）后按顺序执行
        self._queue: List[Dict[str, Any]] = []
        self._queue_lock = threading.Lock()
        self._queue_seq = 0
        # 当前任务的上传队列明细（按目录分组），只放内存，随任务重置
        self._task_files: List[Dict[str, Any]] = []
        self._task_truncated = False
        self._last_state_save = 0.0
        self._suppress_until = 0.0
        self._season_cache: Dict[Any, Tuple[float, Optional[Dict[str, Any]]]] = {}

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """
        读取插件配置；旧版本的秒传策略/立即运行开关统一丢弃。

        升级或重装都不会自动覆盖本地配置：卸载重装时宿主会保留配置但清掉插件数据，
        这里用安装标记识别出这种情况，把旧配置暂存起来由页面确认「是否读取」，在确认前按默认值运行。
        """
        self.stop_service()
        if not self.get_data(INSTALL_MARKER_KEY):
            leftover = dict(config) if self._has_leftover_config(config) else {}
            try:
                self.save_data(
                    INSTALL_MARKER_KEY, {"version": self.plugin_version, "time": self._now()},
                )
            except Exception as exc:  # noqa: BLE001 - 标记写入失败只记录
                logger.debug(f"115 网盘秒传助手 写入安装标记失败：{exc}")
            if leftover:
                state = self._load_state()
                state["pending_config"] = leftover
                self._save_state(state)
                config = None
                logger.warning(
                    "115 网盘秒传助手 检测到上次安装保留的配置，已暂存待确认："
                    "可在插件详情页选择「恢复配置」或「保持默认」"
                )
        self._cfg = self._normalize_config(config)
        logger.info(
            f"115 网盘秒传助手 配置已加载，启用状态：{self._cfg['enabled']}，"
            f"秒传重试间隔：{self._cfg['retry_interval_minutes']} 分钟"
        )
        self._sync_baseline_on_config()

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return bool(self._cfg.get("enabled"))

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """插件不提供远程命令。"""
        return []

    @staticmethod
    def get_render_mode() -> Tuple[str, str]:
        """声明使用 Vue 联邦组件渲染配置页与详情页。"""
        return "vue", "dist/assets"

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """Vue 配置组件只需要拿到当前配置模型。"""
        return [], dict(self._cfg)

    def get_page(self) -> List[dict]:
        """Vue 详情组件自行通过插件 API 获取数据。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """注册 Vue 页面使用的插件接口。"""
        return [
            {
                "path": "/overview",
                "endpoint": self.api_overview,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "读取概览、任务进度、调度与日志",
            },
            {
                "path": "/pending",
                "endpoint": self.api_pending,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "读取待重试队列（按 TMDB 条目聚合）",
            },
            {
                "path": "/browse",
                "endpoint": self.api_browse,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "浏览源目录内的目录与文件",
            },
            {
                "path": "/precheck",
                "endpoint": self.api_precheck,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "预检所选路径能否秒传",
            },
            {
                "path": "/upload",
                "endpoint": self.api_upload,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "上传所选目录或文件",
            },
            {
                "path": "/scan",
                "endpoint": self.api_scan,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即扫描源目录",
            },
            {
                "path": "/retry",
                "endpoint": self.api_retry,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "重试或强制上传待重试条目",
            },
            {
                "path": "/pending/remove",
                "endpoint": self.api_pending_remove,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "把条目移出待重试队列",
            },
            {
                "path": "/pending/clear",
                "endpoint": self.api_pending_clear,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "清空待重试队列",
            },
            {
                "path": "/baseline/rebuild",
                "endpoint": self.api_baseline_rebuild,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "把当前源目录内容重建为增量基线",
            },
            {
                "path": "/logs/clear",
                "endpoint": self.api_logs_clear,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "清空运行日志",
            },
            {
                "path": "/task/stop",
                "endpoint": self.api_task_stop,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "中断当前任务",
            },
            {
                "path": "/notify/test",
                "endpoint": self.api_notify_test,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "发送模拟入库通知",
            },
            {
                "path": "/reset",
                "endpoint": self.api_reset,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "清空插件配置与运行状态",
            },
            {
                "path": "/config/restore",
                "endpoint": self.api_config_restore,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "恢复上一轮安装保留的配置",
            },
            {
                "path": "/config/discard",
                "endpoint": self.api_config_discard,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "忽略上一轮安装保留的配置",
            },
        ]

    def stop_service(self) -> None:
        """停止插件时清理待执行的一次性任务。"""
        for job_id in ("CloudArchiveTransferDebounce",):
            try:
                remove_plugin_once_job(self.__class__.__name__, job_id)
            except Exception as exc:  # noqa: BLE001 - 清理失败只记录
                logger.debug(f"115 网盘秒传助手 清理一次性任务 {job_id} 失败：{exc}")

    def get_service(self) -> List[Dict[str, Any]]:
        """注册定时扫描与秒传重试两个宿主定时服务。"""
        if not self.get_state():
            return []
        jobs: List[Dict[str, Any]] = []
        for entry in self._schedule_entries():
            if entry["error"]:
                logger.warning(f"115 网盘秒传助手 忽略无效 Cron：{entry['expr']}（{entry['error']}）")
                continue
            name = entry["label"] or entry["expr"]
            jobs.append(
                {
                    "id": f"CloudArchiveTransferSchedule{entry['index']}",
                    "name": f"115 网盘秒传助手 · {name}",
                    "trigger": entry["trigger"],
                    "func": self._scheduled_scan,
                    "func_kwargs": {"trigger": f"定时 {entry['expr']}"},
                }
            )
        minutes = int(self._cfg.get("retry_interval_minutes") or 10)
        jobs.append(
            {
                "id": "CloudArchiveTransferRapidRetry",
                "name": f"115 网盘秒传助手 · 秒传重试（每 {minutes} 分钟）",
                "trigger": IntervalTrigger(minutes=minutes, timezone=settings.TZ),
                "func": self._scheduled_retry,
                "func_kwargs": {"trigger": f"每 {minutes} 分钟"},
            }
        )
        return jobs

    # ====================== 触发与调度 ======================

    def _schedule_entries(self) -> List[Dict[str, Any]]:
        """解析多行 Cron 配置，返回表达式、标签、触发器与校验错误。"""
        entries: List[Dict[str, Any]] = []
        text = str(self._cfg.get("schedules") or "")
        for index, raw in enumerate(text.splitlines()):
            line = raw.strip()
            if not line:
                continue
            label = ""
            if "#" in line:
                line, label = line.split("#", 1)
                line, label = line.strip(), label.strip()
            if not line:
                continue
            entry: Dict[str, Any] = {
                "index": index,
                "expr": line,
                "label": label,
                "trigger": None,
                "error": "",
            }
            if len(line.split()) != 5:
                entry["error"] = "需要 5 段：分 时 日 月 周"
            else:
                try:
                    entry["trigger"] = CronTrigger.from_crontab(line, timezone=settings.TZ)
                except ValueError:
                    entry["error"] = "表达式无效：需 5 段，分 0-59、时 0-23、日 1-31、月 1-12、周 0-6"
            entries.append(entry)
        return entries

    @staticmethod
    def _next_runs(trigger: CronTrigger, count: int = 3) -> List[str]:
        """计算某个 Cron 触发器接下来的若干次实际执行时间。"""
        result: List[str] = []
        now = datetime.now(astimezone(settings.TZ))
        previous = None
        for _ in range(count):
            fire = trigger.get_next_fire_time(previous, now)
            if fire is None:
                break
            result.append(fire.strftime("%Y-%m-%d %H:%M %a"))
            previous = fire
            now = fire + timedelta(seconds=1)
        return result

    def _auto_suppressed(self) -> bool:
        """手动中断后的静默期内不启动自动任务，避免「中断了却还在传」。"""
        return time.monotonic() < getattr(self, "_suppress_until", 0.0)

    def _scheduled_scan(self, trigger: str = "定时") -> None:
        """定时触发扫描；已有任务在跑或刚被手动中断时跳过本次。"""
        if not self.get_state():
            return
        if self._auto_suppressed():
            logger.info("115 网盘秒传助手 刚被手动中断，跳过本次自动扫描")
            return
        if self._launch(
            "scan", f"定时扫描（{trigger}）", False, lambda: self._scan_body(trigger),
            queue_allowed=False,
        ) == "busy":
            logger.info("115 网盘秒传助手 已有任务在运行，跳过本次定时扫描")

    def _scheduled_retry(self, trigger: str = "秒传重试") -> None:
        """定时复查待重试队列，可秒传的自动补传。"""
        if not self.get_state():
            return
        if self._auto_suppressed():
            logger.debug("115 网盘秒传助手 刚被手动中断，跳过本次自动复查")
            return
        keys = self._pending_keys()
        if not keys:
            return
        if self._launch(
            "retry",
            f"秒传重试（{trigger}）",
            False,
            lambda: self._retry_body(keys, [], False, trigger=trigger),
            queue_allowed=False,
        ) == "busy":
            logger.debug("115 网盘秒传助手 已有任务在运行，跳过本次秒传重试")

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Any) -> None:
        """整理完成后去抖触发一次增量扫描。"""
        if not self.get_state():
            return
        data = getattr(event, "event_data", None) or {}
        transfer = data.get("transferinfo") if isinstance(data, dict) else None
        target = None
        if isinstance(transfer, dict):
            target = transfer.get("target_item") or transfer.get("target")
        elif transfer is not None:
            target = getattr(transfer, "target_item", None) or getattr(transfer, "target", None)
        path = None
        if isinstance(target, dict):
            path = target.get("path")
        elif target is not None:
            path = getattr(target, "path", None)
        source_root = str(self._cfg.get("source_path") or "").rstrip("/")
        if path and source_root and not str(path).startswith(source_root):
            return
        if self._auto_suppressed():
            logger.info("115 网盘秒传助手 刚被手动中断，跳过整理后的自动扫描")
            return
        add_plugin_once_job(
            self.__class__.__name__,
            "CloudArchiveTransferDebounce",
            self._scheduled_scan,
            "115 网盘秒传助手 整理后检查",
            delay_seconds=120,
            func_kwargs={"trigger": "整理完成事件"},
        )

    # ====================== 任务框架 ======================

    def _launch(
        self,
        kind: str,
        label: str,
        force: bool,
        target: Callable[[], None],
        queue_allowed: bool = True,
    ) -> str:
        """
        启动任务；已有任务在运行时按需排队，排队任务在当前任务结束后依次执行。

        :param kind: 任务类型（scan/retry/manual）
        :param label: 展示给页面的任务名称
        :param force: 是否为强制上传（跳过秒传预检）
        :param target: 实际执行的任务体
        :param queue_allowed: 忙时是否排队；定时任务传 False 保持「忙则跳过」
        :return: started / queued:N / busy
        """
        with self._queue_lock:
            if not self._task_lock.locked() and not self._queue:
                self._start_task(kind, label, force, target)
                return "started"
            if not queue_allowed:
                return "busy"
            self._queue_seq += 1
            self._queue.append(
                {
                    "id": self._queue_seq,
                    "kind": kind,
                    "label": label,
                    "force": force,
                    "target": target,
                }
            )
            position = len(self._queue)
            logger.info(f"115 网盘秒传助手 {label} 已加入执行队列，排第 {position} 位")
            return f"queued:{position}"

    def _start_task(
        self, kind: str, label: str, force: bool, target: Callable[[], None]
    ) -> None:
        """真正启动一个任务线程（调用方需保证当前没有运行中的任务）。"""
        if not self._task_lock.acquire(blocking=False):
            return
        self._stop.clear()
        self._task_seq += 1
        self._task_files = []
        self._task_truncated = False
        self._task = {
            "id": self._task_seq,
            "kind": kind,
            "label": label,
            "force": bool(force),
            "running": True,
            "stopping": False,
            "started": self._now(),
            "finished": "",
            "total": 0,
            "processed": 0,
            "uploaded": 0,
            "held": 0,
            "failed": 0,
            "current": "",
            "current_size": 0,
            # 当前步骤（如「秒传预检」「上传文件」）与开始时间，页面据此显示 loading 与耗时
            "stage": "准备中",
            "item": "",
            "current_started": 0.0,
            "started_mono": time.monotonic(),
            "note": "",
        }

        def _runner() -> None:
            """执行任务体，结束后统一释放互斥锁、落状态并取出下一个排队任务。"""
            try:
                target()
            except Exception as exc:  # noqa: BLE001 - 任务失败只记录，不向线程外抛出
                logger.error(f"115 网盘秒传助手 {label} 失败：{exc}")
                self._task_add(failed=1)
                self._task_set(note=f"任务异常：{exc}")
            finally:
                self._task_set(
                    running=False, stopping=False, current="", current_size=0,
                    stage="", current_started=0.0, finished=self._now(),
                )
                self._stop.clear()
                self._task_lock.release()
                self._drain_queue()

        threading.Thread(target=_runner, daemon=True, name=f"CloudArchiveTransfer-{kind}").start()

    def _drain_queue(self) -> None:
        """当前任务结束后按入队顺序启动下一个任务。"""
        with self._queue_lock:
            if self._task_lock.locked() or not self._queue:
                return
            item = self._queue.pop(0)
        logger.info(f"115 网盘秒传助手 开始执行排队任务：{item['label']}")
        self._start_task(item["kind"], item["label"], item["force"], item["target"])

    def _task_set(self, **kwargs: Any) -> None:
        """更新当前任务字段。"""
        if isinstance(self._task, dict):
            self._task.update(kwargs)

    def _task_current(self, stage: str, item: str = "", name: str = "", size: int = 0) -> None:
        """
        记录「现在正在做什么」，页面据此显示阶段、当前文件、loading 与耗时。

        :param stage: 阶段文字，如「秒传预检」「上传文件」
        :param item: 当前条目（片名或剧名 + 季）
        :param name: 当前文件名，为空表示还没进入具体文件
        :param size: 当前文件大小（字节）
        """
        if not isinstance(self._task, dict):
            return
        self._task.update(
            {
                "stage": stage,
                "item": item or self._task.get("item") or "",
                "current": name,
                "current_size": int(size or 0),
                "current_started": time.monotonic(),
            }
        )

    @staticmethod
    def _file_size(path: Path) -> int:
        """读取文件大小，取不到时按 0 处理（只用于展示）。"""
        try:
            return path.stat().st_size
        except OSError:
            return 0

    @staticmethod
    def _task_item_label(meta: Dict[str, Any]) -> str:
        """把条目元信息拼成页面显示的「当前条目」文字。"""
        title = str(meta.get("title") or Path(str(meta.get("folder") or "")).name or "")
        season = meta.get("season")
        if season is None:
            return title
        return f"{title} S{int(season):02d}"

    def _task_add(self, processed: int = 0, uploaded: int = 0, held: int = 0, failed: int = 0) -> None:
        """累加当前任务的计数。"""
        if not isinstance(self._task, dict):
            return
        for key, value in (
            ("processed", processed),
            ("uploaded", uploaded),
            ("held", held),
            ("failed", failed),
        ):
            if value:
                self._task[key] = int(self._task.get(key) or 0) + value

    def _task_snapshot(self) -> Dict[str, Any]:
        """返回当前任务快照（含排队情况），供页面轮询展示进度。"""
        task = dict(self._task) if isinstance(self._task, dict) else {}
        task["busy"] = self._task_lock.locked()
        task["files"] = [dict(group) for group in getattr(self, "_task_files", [])]
        task["files_truncated"] = bool(getattr(self, "_task_truncated", False))
        # 已运行时长与当前文件耗时：页面用它做本地秒级跳动，避免只有 3 秒一次的轮询像卡死
        now = time.monotonic()
        running = bool(task.get("running"))
        started_mono = task.pop("started_mono", 0) or 0
        current_started = task.pop("current_started", 0) or 0
        task["elapsed"] = int(max(0.0, now - started_mono)) if running and started_mono else 0
        task["current_elapsed"] = (
            int(max(0.0, now - current_started)) if running and current_started else 0
        )
        with self._queue_lock:
            task["queued"] = len(self._queue)
            task["queue"] = [str(item.get("label") or "") for item in self._queue]
        return task

    def _stop_requested(self) -> bool:
        """检查是否收到中断指令，并把任务标记为正在停止。"""
        if not self._stop.is_set():
            return False
        self._task_set(stopping=True)
        return True

    # ====================== 扫描与搬运 ======================

    def _baseline_snapshot(self, root: Path) -> Dict[str, int]:
        """记录源目录当前全部文件（相对路径 → 字节数），作为「存量」基线。"""
        files: Dict[str, int] = {}
        for current, dirs, names in os.walk(root):
            dirs[:] = [name for name in dirs if not name.startswith(".")]
            base = Path(current)
            for name in names:
                if name.startswith("."):
                    continue
                path = base / name
                try:
                    files[path.relative_to(root).as_posix()] = path.stat().st_size
                except OSError:
                    continue
        return files

    def _ensure_baseline(self, state: Dict[str, Any], root: Path) -> Tuple[Dict[str, int], bool]:
        """
        取得增量基线，缺失或源目录变化时按当前内容重建。

        :return: (基线文件表, 是否本次新建)
        """
        source = str(root)
        baseline = state.get("baseline") if isinstance(state.get("baseline"), dict) else {}
        files = baseline.get("files")
        if baseline.get("source") == source and isinstance(files, dict) and files:
            return {str(key): int(value or 0) for key, value in files.items()}, False
        snapshot = self._baseline_snapshot(root)
        state["baseline"] = {"source": source, "time": self._now(), "files": snapshot}
        return snapshot, True

    def _sync_baseline_on_config(self) -> None:
        """
        配置生效（保存/启用）时立刻同步增量基线。

        首次配置或源目录变化就按当前内容重建基线，保证「保存后立即运行」也只处理之后的新增；
        源目录未变化时保留原基线，避免每次保存设置都把期间的增量吞掉。
        """
        source = str(self._cfg.get("source_path") or "").strip()
        if not source:
            return
        root = Path(source).expanduser()
        if not root.is_dir():
            return
        state = self._load_state()
        files, created = self._ensure_baseline(state, root)
        if not created:
            return
        self._record(
            state, "基线", str(root), True,
            f"配置生效，已记录现有 {len(files)} 个文件，之后只处理新增内容",
        )
        self._save_state(state)
        logger.info(
            f"115 网盘秒传助手 配置生效，已建立增量基线（{len(files)} 个文件），存量不参与搬运"
        )

    def _is_new_file(self, file: Path) -> bool:
        """只有基线之后才出现的文件才算新增，存量文件不参与搬运。"""
        root = getattr(self, "_baseline_root", None)
        if root is None:
            return True
        try:
            relative = file.relative_to(root).as_posix()
        except ValueError:
            return True
        return relative not in getattr(self, "_baseline_files", {})

    def _scan_body(self, trigger: str) -> None:
        """扫描源目录并搬运新增内容，统计结果写入 state.last_run。"""
        started = self._now()
        state = self._load_state()
        stats: Dict[str, int] = {"scanned": 0, "copied": 0, "held": 0, "failed": 0, "skipped": 0}
        root = Path(str(self._cfg.get("source_path") or "")).expanduser()
        try:
            if not root.is_dir():
                raise ValueError(f"源目录不存在：{root}")
            # 先给出「正在遍历」的反馈：大库目录遍历本身就要一会儿
            self._task_current("遍历源目录", str(root))
            movies = self._discover_movies(root) if self._cfg.get("enable_movie") else []
            seasons = (
                self._discover_seasons(root)
                if (self._cfg.get("enable_tv_completed") or self._cfg.get("enable_tv_incomplete"))
                else []
            )
            baseline_files, created = self._ensure_baseline(state, root)
            self._baseline_root = root
            self._baseline_files = baseline_files
            if created:
                self._save_state(state)
                self._record(
                    state, "基线", str(root), True,
                    f"已记录现有 {len(baseline_files)} 个文件，之后只处理新增内容",
                )
                state["last_run"] = {
                    "time": started, "trigger": trigger, **stats, "baseline": len(baseline_files),
                }
                self._save_state(state)
                logger.info(
                    f"115 网盘秒传助手 已建立增量基线（{len(baseline_files)} 个文件），"
                    "本次只记录存量、不上传"
                )
                return
            self._task_set(total=self._estimate_scan_files(movies, seasons))
            self._task_current("比对增量基线", str(root))
            notifications: Dict[str, Dict[str, Any]] = {}
            for movie in movies:
                if self._stop_requested():
                    break
                self._process_movie(state, stats, movie, notifications)
                self._save_state(state)
            for season in seasons:
                if self._stop_requested():
                    break
                self._process_season(state, stats, season, notifications)
                self._save_state(state)
            state["last_run"] = {"time": started, "trigger": trigger, **stats}
            self._save_state(state)
            self._send_notifications(notifications)
            logger.info(
                "115 网盘秒传助手 扫描完成：" + ", ".join(f"{key}={value}" for key, value in stats.items())
            )
        except Exception as exc:  # noqa: BLE001 - 单次失败不终止后续调度
            stats["failed"] += 1
            state["last_run"] = {"time": started, "trigger": trigger, "error": str(exc), **stats}
            self._record(state, "扫描", trigger, False, f"扫描中断：{exc}")
            self._save_state(state)
            logger.error(f"115 网盘秒传助手 扫描失败：{exc}")

    def _estimate_scan_files(
        self, movies: Sequence[Dict[str, Any]], seasons: Sequence[Dict[str, Any]]
    ) -> int:
        """统计本次扫描真正要处理的增量文件数，让页面进度条按实际工作量推进。"""
        total = 0
        for movie in movies:
            for file in self._uploadable_files(Path(movie["path"])):
                if self._is_new_file(file):
                    total += 1
        for season in seasons:
            episodes = season.get("episodes") or {}
            for paths in episodes.values():
                for file in paths:
                    if self._is_new_file(file):
                        total += 1
        return total

    def _process_movie(
        self,
        state: Dict[str, Any],
        stats: Dict[str, Any],
        movie: Dict[str, Any],
        notifications: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        """处理单个电影目录：按文件记录已上传版本，多版本与新增版本都会补传。"""
        key = self._movie_key(movie)
        title = self._display_name(movie["name"])
        folder = Path(movie["path"])
        stats["scanned"] += 1
        self._task_current("检查电影条目", title)
        files = self._uploadable_files(folder)
        if not files:
            stats["skipped"] += 1
            return
        record = self._done_record(state, key, "电影", title)
        uploaded = self._record_files(record)
        missing = [
            file for file in files if file.name not in uploaded and self._is_new_file(file)
        ]
        if not missing:
            stats["skipped"] += 1
            return
        target_dir = self._target_dir()
        if not target_dir:
            stats["failed"] += 1
            self._record(state, "电影", title, False, "无法获取目标目录")
            return
        meta = {
            "key": key,
            "kind": "movie",
            "tmdb": str(movie["tmdb"]),
            "title": title,
            "season": None,
            "folder": str(folder),
        }
        # 电影目录里常有多个版本：各版本独立，一个不可秒传不影响其它版本
        ok_names, failed_names, held = self._handle_files(
            state, target_dir, missing, meta, abort_on_miss=False,
        )
        if ok_names:
            uploaded.update(ok_names)
            self._set_record_files(record, uploaded)
            record["time"] = self._now()
            self._notify_uploads(notifications, meta, ok_names, missing)
        record["completed"] = {file.name for file in files}.issubset(uploaded)
        self._count_stats(stats, ok_names, failed_names, held)
        if held:
            self._record(
                state, "电影", title, True,
                f"暂缓 {len(held)} 个文件（暂不可秒传，已记入待重试）：{self._preview(held)}",
            )
        elif ok_names and not failed_names:
            self._record(state, "电影", title, True, f"已上传 {len(ok_names)} 个文件到目标网盘目录")
        if failed_names:
            self._record(state, "电影", title, False, f"{len(failed_names)} 个文件上传失败")

    def _process_season(
        self,
        state: Dict[str, Any],
        stats: Dict[str, Any],
        season: Dict[str, Any],
        notifications: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        """按完结状态处理单季电视剧，支持同一集多版本与后续新增版本。"""
        key = self._season_key(season)
        series_title = self._display_name(season["series_name"])
        title = f"{series_title} S{season['season']:02d}"
        folder = Path(season["path"])
        episodes: Dict[int, List[Path]] = season["episodes"]
        local_numbers = set(episodes)
        stats["scanned"] += 1
        self._task_current("检查剧集季", title)
        record = self._done_record(state, key, "电视剧", title)
        if not record.get("files"):
            record["files"] = sorted(self._legacy_season_files(record, folder, episodes))
        uploaded = self._record_files(record)
        meta = {
            "key": key,
            "kind": "tv",
            "tmdb": str(season["tmdb"]),
            "title": series_title,
            "season": int(season["season"]),
            "folder": str(folder),
        }

        # 没有新增文件就直接跳过：不再为全库每个季目录查询 TMDB（扫描只遍历目录，不发网络请求）
        new_files = [
            file for paths in episodes.values() for file in paths
            if file.name not in uploaded and self._is_new_file(file)
        ]
        if not new_files:
            stats["skipped"] += 1
            return

        # 已完结季：不再查 TMDB，只补传后续新增的文件（例如新加入的版本）
        if record.get("completed"):
            if not self._cfg.get("enable_tv_completed"):
                stats["skipped"] += 1
                return
            missing = [
                file for file in self._uploadable_files(folder)
                if file.name not in uploaded and self._is_new_file(file)
            ]
            if not missing:
                stats["skipped"] += 1
                return
            self._upload_unit(
                state, stats, key, title, folder, meta, record, missing, uploaded,
                complete_season=True, numbers=local_numbers, notifications=notifications,
            )
            return

        self._task_current("读取 TMDB 季信息", title)
        status = self._season_status(season["tmdb"], season["season"])
        if status is None:
            stats["failed"] += 1
            self._record(state, "电视剧", title, False, "读取 TMDB 季信息失败，稍后重试")
            return
        complete = bool(status["complete"]) and status["total"] > 0 and len(local_numbers) >= status["total"]
        if complete:
            if not self._cfg.get("enable_tv_completed"):
                stats["skipped"] += 1
                return
            files = self._uploadable_files(folder)
            missing = [
                file for file in files if file.name not in uploaded and self._is_new_file(file)
            ]
            if not missing:
                self._finish_season(state, key, title, local_numbers)
                stats["skipped"] += 1
                return
            self._upload_unit(
                state, stats, key, title, folder, meta, record, missing, uploaded,
                complete_season=True, numbers=local_numbers, notifications=notifications,
            )
            return
        if not self._cfg.get("enable_tv_incomplete"):
            stats["skipped"] += 1
            return
        self._sync_season_episodes(record, episodes, uploaded)
        self._upload_unit(
            state, stats, key, title, folder, meta, record, new_files, uploaded,
            episodes=episodes, complete_season=False, notifications=notifications,
        )

    def _upload_unit(
        self,
        state: Dict[str, Any],
        stats: Dict[str, Any],
        key: str,
        title: str,
        folder: Path,
        meta: Dict[str, Any],
        record: Dict[str, Any],
        files: Sequence[Path],
        uploaded: set,
        episodes: Optional[Dict[int, List[Path]]] = None,
        numbers: Optional[set] = None,
        complete_season: bool = False,
        notifications: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        """上传某一季缺失的文件，并刷新文件级记录与完结状态。"""
        target_dir = self._target_dir()
        if not target_dir:
            stats["failed"] += 1
            self._record(state, "电视剧", title, False, "无法获取目标目录")
            return
        ok_names, failed_names, held = self._handle_files(state, target_dir, files, meta)
        if ok_names:
            uploaded.update(ok_names)
            self._set_record_files(record, uploaded)
            record["time"] = self._now()
            self._notify_uploads(notifications, meta, ok_names, files)
        if complete_season:
            all_files = self._uploadable_files(folder)
            if all(file.name in uploaded for file in all_files):
                self._finish_season(state, key, title, numbers or set(episodes or {}))
        elif episodes is not None:
            self._sync_season_episodes(record, episodes, uploaded)
        self._count_stats(stats, ok_names, failed_names, held)
        if held:
            self._record(
                state, "电视剧", title, True,
                f"暂缓 {len(held)} 个文件（暂不可秒传，已记入待重试）：{self._preview(held)}",
            )
        elif ok_names and not failed_names:
            self._record(state, "电视剧", title, True, f"已上传 {len(ok_names)} 个文件")
        if failed_names:
            self._record(state, "电视剧", title, False, f"{len(failed_names)} 个文件上传失败")

    @staticmethod
    def _count_stats(
        stats: Dict[str, Any],
        ok_names: Sequence[str],
        failed_names: Sequence[str],
        held: Sequence[str],
    ) -> None:
        """按条目结果累计扫描统计。"""
        if ok_names and not failed_names:
            stats["copied"] = int(stats.get("copied") or 0) + 1
        if failed_names:
            stats["failed"] = int(stats.get("failed") or 0) + 1
        if held:
            stats["held"] = int(stats.get("held") or 0) + len(held)

    @staticmethod
    def _preview(names: Sequence[str], limit: int = 3) -> str:
        """取前若干个文件名用于日志摘要。"""
        items = [str(name) for name in names]
        text = "、".join(items[:limit])
        if len(items) > limit:
            text = f"{text} 等 {len(items)} 个"
        return text or "-"

    @staticmethod
    def _sync_season_episodes(
        record: Dict[str, Any],
        episodes: Dict[int, List[Path]],
        uploaded: set,
    ) -> None:
        """按已上传文件刷新记录中的完整集号列表。"""
        record["episodes"] = sorted(
            number
            for number, paths in episodes.items()
            if paths and all(path.name in uploaded for path in paths)
        )

    def _legacy_season_files(
        self,
        record: Dict[str, Any],
        folder: Path,
        episodes: Dict[int, List[Path]],
    ) -> List[str]:
        """兼容没有 files 清单的旧版记录，推断已上传的文件名。"""
        if record.get("completed"):
            return [file.name for file in self._uploadable_files(folder)]
        copied = set()
        for value in record.get("episodes") or []:
            try:
                copied.add(int(value))
            except (TypeError, ValueError):
                continue
        names: List[str] = []
        for number, paths in episodes.items():
            if number in copied and paths:
                names.append(paths[0].name)
        return names

    def _finish_season(self, state: Dict[str, Any], key: str, title: str, numbers: Iterable[int]) -> None:
        """把整季标记为已搬运完成。"""
        record = self._done_record(state, key, "电视剧", title)
        record.update(
            {
                "time": self._now(),
                "type": "电视剧",
                "title": title,
                "target": str(self._cfg.get("target_path") or ""),
                "completed": True,
                "episodes": sorted(int(number) for number in numbers),
            }
        )

    # ====================== 逐文件上传 ======================

    def _handle_files(
        self,
        state: Dict[str, Any],
        target_dir: Any,
        files: Sequence[Path],
        meta: Dict[str, Any],
        force: bool = False,
        abort_on_miss: bool = True,
    ) -> Tuple[List[str], List[str], List[str]]:
        """
        按秒传策略逐文件上传。

        - 默认（force=False）：先预检是否可秒传；不可秒传时：
          abort_on_miss=True（剧集）= 整条中断，命中文件与剩余文件一起入队；
          abort_on_miss=False（电影多版本）= 只中断该文件，同目录其它版本继续上传
        - force=True：跳过预检直接上传（强制上传），仍可被「中断任务」随时打断

        :param state: 插件状态，用于维护待重试队列
        :param target_dir: 目标目录项
        :param files: 待上传文件
        :param meta: 条目信息（key/kind/tmdb/title/season/folder）
        :param force: 是否强制上传
        :param abort_on_miss: 预检未命中时是否中断整个条目（剧集）还是只中断该文件（电影多版本）
        :return: (成功文件名, 失败文件名, 暂缓文件名)
        """
        ok_names: List[str] = []
        failed_names: List[str] = []
        held: List[str] = []
        pending_files = list(files)
        group = self._task_group(meta, pending_files)
        item_label = self._task_item_label(meta)
        stopped = False
        # 分批并发预检：批内并发，批间保留「遇到不可秒传立即中断」的语义
        for start in range(0, len(pending_files), RAPID_BATCH):
            if self._stop_requested():
                logger.info("115 网盘秒传助手 收到中断指令，停止预检后续文件")
                self._task_set(note="已被手动中断")
                stopped = True
                break
            batch = pending_files[start:start + RAPID_BATCH]
            if not force:
                # 预检整批并发，先把这一批标成「预检中」，让页面能看到正在检查哪些文件
                for item in batch:
                    self._task_file_update(group, item.name, "precheck", "秒传预检中")
                self._task_current(
                    f"秒传预检 {start + 1}-{start + len(batch)}/{len(pending_files)}",
                    item_label, batch[0].name, self._file_size(batch[0]),
                )
            verdicts = {} if force else self._rapid_batch(batch, target_dir)
            for offset, file in enumerate(batch):
                index = start + offset
                if self._stop_requested():
                    logger.info("115 网盘秒传助手 收到中断指令，停止处理后续文件")
                    self._task_set(note="已被手动中断")
                    stopped = True
                    break
                self._task_current(
                    f"上传文件 {index + 1}/{len(pending_files)}",
                    item_label, file.name, self._file_size(file),
                )
                self._task_file_update(group, file.name, "upload", "上传中")
                if not force:
                    verdict = verdicts.get(file.name) or {"state": "unknown", "reason": "未预检"}
                    state_name = str(verdict.get("state") or "unknown")
                    if state_name == "miss":
                        if not abort_on_miss:
                            # 多版本电影：不同版本各自独立，一个不可秒传不影响其它版本
                            self._pending_add(state, meta, file, "暂不可秒传")
                            held.append(file.name)
                            self._task_add(held=1, processed=1)
                            self._task_file_update(group, file.name, "held", "不可秒传，已入队")
                            self._save_state_throttled(state, force=True)
                            continue
                        self._pending_add(state, meta, file, "暂不可秒传，本条目已中断")
                        rest = pending_files[index + 1:]
                        for rest_file in rest:
                            self._pending_add(state, meta, rest_file, "条目已中断，等待重试")
                        held.extend([file.name] + [item.name for item in rest])
                        self._task_add(held=1 + len(rest), processed=1 + len(rest))
                        self._task_set(note="不可秒传，已中断该条目并记入待重试")
                        self._task_file_update(group, file.name, "held", "不可秒传，整条中断")
                        for rest_file in rest:
                            self._task_file_update(group, rest_file.name, "held", "条目已中断")
                        self._save_state_throttled(state, force=True)
                        stopped = True
                        break
                    if state_name in ("off", "unavailable", "unknown"):
                        logger.debug(
                            f"115 网盘秒传助手 {file.name} 秒传预检无结论：{verdict.get('reason')}，直接上传"
                        )
                if self._upload_file(file, target_dir):
                    ok_names.append(file.name)
                    self._pending_drop(state, str(meta.get("key") or ""), [file.name])
                    self._task_add(uploaded=1, processed=1)
                    self._task_file_update(group, file.name, "ok")
                else:
                    failed_names.append(file.name)
                    self._task_add(failed=1, processed=1)
                    self._task_file_update(group, file.name, "fail", "上传失败")
                self._save_state_throttled(state)
            if stopped:
                break
        self._save_state(state)
        return ok_names, failed_names, held

    def _rapid_batch(
        self, files: Sequence[Path], target_dir: Any
    ) -> Dict[str, Dict[str, Any]]:
        """并发预检一小批文件，返回「文件名 → 预检结论」。"""
        if len(files) == 1:
            return {files[0].name: self._rapid_status(files[0], target_dir)}
        result: Dict[str, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=min(RAPID_BATCH, len(files))) as pool:
            futures = {pool.submit(self._rapid_status, file, target_dir): file for file in files}
            for future, file in futures.items():
                try:
                    result[file.name] = future.result()
                except Exception as exc:  # noqa: BLE001 - 单个文件预检异常不影响整批
                    result[file.name] = {"state": "unknown", "reason": f"预检异常：{exc}"}
        return result

    def _task_group(
        self, meta: Dict[str, Any], files: Sequence[Path]
    ) -> Optional[Dict[str, Any]]:
        """为当前条目建立一条队列分组，供页面按目录查看上传进度。"""
        if not hasattr(self, "_task_files"):
            self._task_files = []
        if not hasattr(self, "_task_truncated"):
            self._task_truncated = False
        tracked = sum(len(group["files"]) for group in self._task_files)
        if tracked >= TASK_FILE_LIMIT:
            self._task_truncated = True
            return None
        folder = str(meta.get("folder") or "")
        group: Dict[str, Any] = {
            "title": str(meta.get("title") or Path(folder).name or ""),
            "kind": str(meta.get("kind") or ""),
            "folder": folder,
            "size": 0,
            "files": [],
        }
        total_size = 0
        for file in files:
            if tracked + len(group["files"]) >= TASK_FILE_LIMIT:
                self._task_truncated = True
                break
            size = self._file_size(file)
            total_size += size
            group["files"].append(
                {"name": file.name, "size": size, "state": "wait", "reason": ""}
            )
        group["size"] = total_size
        self._task_files.append(group)
        return group

    @staticmethod
    def _task_file_update(
        group: Optional[Dict[str, Any]], name: str, state: str, reason: str = ""
    ) -> None:
        """更新队列里单个文件的状态（wait/precheck/upload/ok/held/fail）。"""
        if not group:
            return
        for item in group["files"]:
            if item["name"] == name:
                item["state"] = state
                item["reason"] = reason
                return

    def _upload_file(self, path: Path, target_dir: Any) -> bool:
        """
        把单个本地文件上传到目标目录，115 内部会先尝试秒传。

        本地存储的 upload 会在复制成功后删除源文件；目标是本地存储时先复制出临时副本再上传，
        保证插件始终是「复制到目标」而不是「搬走源文件」。
        """
        upload_path = path
        temp_dir: Optional[Path] = None
        if self._target_type() == "local":
            try:
                temp_dir = Path(tempfile.mkdtemp(prefix="cloudarchive_"))
                upload_path = temp_dir / path.name
                shutil.copy2(path, upload_path)
            except Exception as exc:  # noqa: BLE001 - 复制副本失败按上传失败处理
                logger.warning(f"115 网盘秒传助手 {path.name} 准备上传副本失败：{exc}")
                if temp_dir is not None:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                return False
        try:
            return bool(StorageChain().upload_file(fileitem=target_dir, path=upload_path))
        except Exception as exc:  # noqa: BLE001 - 单文件上传异常转为失败
            logger.warning(f"115 网盘秒传助手 {path.name} 上传异常：{exc}")
            return False
        finally:
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)

    def _rapid_status(self, path: Path, target_dir: Optional[Any] = None) -> Dict[str, Any]:
        """
        只调用 115 上传初始化接口判断文件能否秒传，不产生任何上传数据。

        :param path: 待检查的本地文件
        :param target_dir: 已取得的目标目录项；为空时按配置查询
        :return: {"state": hit/miss/off/unavailable/unknown, "reason": ...}
        """
        pan = self._rapid_pan()
        if pan is None:
            return {"state": "unavailable", "reason": "目标存储不支持秒传预检"}
        try:
            size = path.stat().st_size
            folder = target_dir or self._target_dir()
            if not folder or not folder.fileid:
                return {"state": "unknown", "reason": "无法获取目标目录标识"}
            file_sha1, file_preid = pan._calc_upload_sha1(path)
            self._share_rapid_hashes(pan, path, file_sha1, file_preid)
            payload = {
                "file_name": path.name,
                "file_size": size,
                "target": f"U_1_{folder.fileid}",
                "fileid": file_sha1,
                "preid": file_preid,
            }
            data = self._rapid_init(pan, payload)
            if data is None:
                return {"state": "unknown", "reason": "上传初始化接口无有效响应"}
            if data.get("status") == 2:
                return {"state": "hit", "reason": "", "size": size}
            # 115 对部分文件要求先做区间内容校验（code 700/701），校验通过同样可能是秒传
            if data.get("code") in (700, 701) and data.get("sign_check"):
                payload.update(
                    {
                        "pick_code": data.get("pick_code"),
                        "sign_key": data.get("sign_key"),
                        "sign_val": self._rapid_sign_value(path, str(data.get("sign_check"))),
                    }
                )
                confirm = self._rapid_init(pan, payload)
                if confirm is not None and confirm.get("status") == 2:
                    return {"state": "hit", "reason": "", "size": size}
        except Exception as exc:  # noqa: BLE001 - 预检失败不影响后续流程
            return {"state": "unknown", "reason": f"预检异常：{exc}"}
        return {"state": "miss", "reason": "115 云端没有相同内容的文件，需真实上传"}

    @staticmethod
    def _share_rapid_hashes(pan: Any, path: Path, file_sha1: str, file_preid: str) -> None:
        """把预检算出的摘要写进 115 上传缓存，正式上传时不必再整文件读一遍。"""
        try:
            from app.modules.filemanager.storages.u115 import U115UploadFileIdentity

            identity = U115UploadFileIdentity.of(path)
            if U115UploadFileIdentity.of(path) == identity:
                pan._upload_state().save_hashes(identity, file_sha1, file_preid)
        except Exception as exc:  # noqa: BLE001 - 宿主缓存不可用时退回原流程
            logger.debug(f"115 网盘秒传助手 复用预检摘要失败：{exc}")

    @staticmethod
    def _rapid_init(pan: Any, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """调用 115 上传初始化接口，成功时返回 data 字段，接口异常返回 None。"""
        resp = pan._request_api("POST", "/open/upload/init", data=payload)
        if not isinstance(resp, dict) or not resp.get("state"):
            return None
        data = resp.get("data")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _rapid_sign_value(path: Path, sign_check: str) -> str:
        """按 115 指定的闭区间字节范围计算内容摘要，用于二次校验。"""
        start_text, _, end_text = sign_check.partition("-")
        start = int(start_text)
        end = int(end_text)
        with open(path, "rb") as handle:
            handle.seek(start)
            chunk = handle.read(end - start + 1)
        return hashlib.sha1(chunk).hexdigest().upper()

    def _rapid_probe(self) -> Dict[str, Any]:
        """报告秒传预检能力，便于页面判断「未命中」结论是否可信。"""
        if self._target_type() != U115_STORAGE_TYPE:
            return {"available": False, "reason": "目标存储不是 115，预检不可用，文件会直接上传"}
        if self._rapid_pan() is None:
            return {"available": False, "reason": "115 上传模块不可用，文件会直接上传"}
        return {"available": True, "reason": "上传前会先用 115 初始化接口判断能否秒传"}

    def _rapid_pan(self) -> Optional[Any]:
        """按目标存储实例取得支持秒传预检的 115 客户端，其他存储返回 None。"""
        storage_id = self._target_storage_id()
        if not storage_id or self._target_type() != U115_STORAGE_TYPE:
            return None
        try:
            from app.modules.filemanager.storages.u115 import U115Pan

            return U115Pan(storage_id)
        except Exception as exc:  # noqa: BLE001 - 模块不可用时自动降级
            logger.debug(f"115 网盘秒传助手 加载 115 上传模块失败，跳过预检：{exc}")
            return None

    # ====================== 目标存储 ======================

    def _target_storage_id(self) -> str:
        """把配置的目标存储解析为稳定实例 ID。"""
        configured = str(self._cfg.get("target_storage") or "").strip()
        if not configured:
            return ""
        try:
            return StorageHelper().get_storage_id(configured)
        except Exception as exc:  # noqa: BLE001 - 解析失败时回退原值
            logger.debug(f"115 网盘秒传助手 目标存储解析失败，使用原值：{exc}")
            return configured

    def _target_dir(self) -> Optional[Any]:
        """取得目标目录项，缺失时由存储实现创建。"""
        storage_id = self._target_storage_id()
        if not storage_id:
            return None
        try:
            return StorageChain().get_folder(
                storage=storage_id, path=Path(str(self._cfg.get("target_path") or ""))
            )
        except Exception as exc:  # noqa: BLE001 - 目标目录读取失败按不可用处理
            logger.warning(f"115 网盘秒传助手 获取目标目录失败：{exc}")
            return None

    def _target_type(self) -> str:
        """返回目标存储的提供方类型（如 u115、local），未知时返回空串。"""
        storage_id = self._target_storage_id()
        if not storage_id:
            return ""
        try:
            conf = StorageHelper().get_storage(storage_id)
        except Exception as exc:  # noqa: BLE001 - 配置读取失败按未知处理
            logger.debug(f"115 网盘秒传助手 读取目标存储类型失败：{exc}")
            return ""
        return (conf.type or "").lower() if conf else ""

    def _blocked_exts(self) -> set:
        """返回当前配置的禁传后缀集合；配置为空表示不禁止任何后缀。"""
        return set(_parse_exts(str(self._cfg.get("block_exts") or "")))

    def _uploadable_files(self, folder: Path) -> List[Path]:
        """
        列出目录内待上传文件：除隐藏文件与「禁传后缀」之外的全部文件。

        禁传后缀来自插件配置（默认 jpg/jpeg/png/nfo/webp），清空配置即可全部上传。
        """
        blocked = self._blocked_exts()
        try:
            files = sorted(folder.iterdir(), key=lambda item: item.name)
        except OSError:
            return []
        result: List[Path] = []
        for file in files:
            if not file.is_file() or file.name.startswith("."):
                continue
            if file.suffix.lower().lstrip(".") in blocked:
                continue
            result.append(file)
        return result

    @staticmethod
    def _entry_mtime(item: Path) -> float:
        """
        取条目的最后修改时间。

        目录自身的时间只在直接子项增删时变化，剧集新集落在季目录里不会更新父目录，
        因此目录再比较一次一级子目录的时间，取其中最新值。
        """
        try:
            latest = item.stat().st_mtime
        except OSError:
            return 0.0
        if not item.is_dir():
            return latest
        try:
            for child in item.iterdir():
                if not child.is_dir() or child.name.startswith("."):
                    continue
                try:
                    latest = max(latest, child.stat().st_mtime)
                except OSError:
                    continue
        except OSError:
            return latest
        return latest

    def _count_uploadable_files(self, folder: Path) -> int:
        """递归统计目录下的可上传文件数（跳过隐藏项与禁传后缀），用于目录列表展示。"""
        blocked = self._blocked_exts()
        count = 0
        for _, dirs, names in os.walk(folder):
            dirs[:] = [name for name in dirs if not name.startswith(".")]
            for name in names:
                if name.startswith("."):
                    continue
                suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                if suffix in blocked:
                    continue
                count += 1
        return count

    # ====================== 待重试队列 ======================

    def _pending_keys(self) -> List[str]:
        """返回待重试队列里的条目键。"""
        return list((self._load_state().get("pending") or {}).keys())

    def _pending_add(self, state: Dict[str, Any], meta: Dict[str, Any], file: Path, reason: str) -> None:
        """把无法秒传的文件记入待重试队列，并保留条目信息便于页面展开。"""
        key = str(meta.get("key") or "")
        if not key:
            return
        pending = state.setdefault("pending", {})
        entry = pending.get(key)
        if not isinstance(entry, dict):
            entry = {"files": {}}
            pending[key] = entry
        entry["kind"] = str(meta.get("kind") or entry.get("kind") or "manual")
        entry["tmdb"] = str(meta.get("tmdb") or entry.get("tmdb") or "")
        entry["title"] = str(meta.get("title") or entry.get("title") or "")
        season = meta.get("season")
        entry["season"] = int(season) if isinstance(season, int) else entry.get("season")
        if meta.get("folder"):
            entry["folder"] = str(meta["folder"])
        entry.setdefault("folder", "")
        files = entry.get("files") if isinstance(entry.get("files"), dict) else {}
        try:
            size = file.stat().st_size
        except OSError:
            size = 0
        files[file.name] = {
            "time": self._now(),
            "size": size,
            "episode": self._episode_number(file.name),
            "reason": reason,
        }
        entry["files"] = files

    def _pending_drop(self, state: Dict[str, Any], key: str, names: Sequence[str]) -> None:
        """从待重试队列移除指定文件；条目空了就整条移除。names 为空表示移除整条。"""
        pending = state.get("pending") or {}
        entry = pending.get(key)
        if not isinstance(entry, dict):
            return
        files = entry.get("files") if isinstance(entry.get("files"), dict) else {}
        if names:
            for name in names:
                files.pop(str(name), None)
        else:
            files = {}
        if files:
            entry["files"] = files
        else:
            pending.pop(key, None)

    def _pending_groups(self, state: Dict[str, Any]) -> List[Dict[str, Any]]:
        """把待重试队列按 TMDB 条目聚合，供页面「条目 → 季 → 集」展开。"""
        groups: Dict[str, Dict[str, Any]] = {}
        for key, raw in (state.get("pending") or {}).items():
            if not isinstance(raw, dict):
                continue
            files = raw.get("files") if isinstance(raw.get("files"), dict) else {}
            if not files:
                continue
            info = self._key_meta(key)
            kind = str(raw.get("kind") or info["kind"] or "manual")
            tmdb = str(raw.get("tmdb") or info["tmdb"] or "")
            season = raw.get("season")
            if not isinstance(season, int):
                season = info["season"]
            group_key = f"{kind}:{tmdb}" if tmdb and kind in ("movie", "tv") else key
            group = groups.get(group_key)
            if group is None:
                group = {
                    "group": group_key,
                    "kind": kind,
                    "tmdb": tmdb,
                    "title": self._entry_title(key, raw, info),
                    "total_files": 0,
                    "total_size": 0,
                    "latest": "",
                    "entries": [],
                }
                groups[group_key] = group
            rows: List[Dict[str, Any]] = []
            for name, detail in files.items():
                detail = detail if isinstance(detail, dict) else {}
                size = int(detail.get("size") or 0)
                episode = detail.get("episode")
                if episode is None:
                    episode = self._episode_number(str(name))
                row = {
                    "name": str(name),
                    "episode": int(episode) if isinstance(episode, int) else None,
                    "size": size,
                    "time": str(detail.get("time") or ""),
                    "reason": str(detail.get("reason") or ""),
                }
                rows.append(row)
                group["total_files"] += 1
                group["total_size"] += size
                if row["time"] > group["latest"]:
                    group["latest"] = row["time"]
            rows.sort(key=lambda item: (item["episode"] if item["episode"] is not None else 9999, item["name"]))
            group["entries"].append(
                {
                    "key": str(key),
                    "season": int(season) if isinstance(season, int) else None,
                    "season_label": f"S{int(season):02d}" if isinstance(season, int) else "",
                    "folder": str(raw.get("folder") or ""),
                    "files": rows,
                }
            )
        result = list(groups.values())
        for group in result:
            group["entries"].sort(
                key=lambda item: (item["season"] if isinstance(item["season"], int) else 0),
            )
            if group["kind"] != "tv":
                continue
            labels = [entry["season_label"] for entry in group["entries"] if entry["season_label"]]
            if len(labels) == 1:
                group["title"] = f"{group['title']} {labels[0]}"
            elif labels:
                group["title"] = f"{group['title']}（{len(labels)} 季）"
        result.sort(key=lambda item: (item["latest"], item["title"]), reverse=True)
        return result

    def _entry_title(self, key: str, entry: Dict[str, Any], info: Dict[str, Any]) -> str:
        """解析条目展示名：剧集优先用剧名，缺剧名时按季目录或源目录发现结果补齐。"""
        kind = str(entry.get("kind") or info["kind"] or "manual")
        title = str(entry.get("title") or "").strip()
        if kind != "tv":
            return title or str(info["title"] or "") or self._display_key(key)
        if not title or title.upper().startswith("TMDB "):
            series = self._series_name(key, entry)
            if series:
                return series
        return title or str(info["title"] or "") or self._display_key(key)

    def _series_name(self, key: str, entry: Dict[str, Any]) -> str:
        """从记录的季目录或源目录扫描结果里取剧集名。"""
        folder = str(entry.get("folder") or "")
        if folder:
            name = Path(folder).parent.name
            if name:
                return self._display_name(name)
        root = self._source_root()
        if root.is_dir():
            for season in self._discover_seasons(root):
                if self._season_key(season) == key:
                    return self._display_name(season["series_name"])
        return ""


    @staticmethod
    def _migrate_pending(pending: Any) -> Dict[str, Dict[str, Any]]:
        """兼容旧版待重试结构：旧版按「文件名 → 信息」存文件，这里统一包成条目结构。"""
        result: Dict[str, Dict[str, Any]] = {}
        if not isinstance(pending, dict):
            return result
        for key, raw in pending.items():
            if not isinstance(raw, dict):
                continue
            if isinstance(raw.get("files"), dict):
                entry = dict(raw)
                entry["files"] = {
                    str(name): (detail if isinstance(detail, dict) else {})
                    for name, detail in raw["files"].items()
                }
            else:
                info = CloudArchiveTransfer._key_meta(str(key))
                entry = {
                    "kind": info["kind"],
                    "tmdb": info["tmdb"],
                    "title": info["title"],
                    "season": info["season"],
                    "folder": "",
                    "files": {
                        str(name): (detail if isinstance(detail, dict) else {})
                        for name, detail in raw.items()
                    },
                }
            if not entry["files"]:
                continue
            info = CloudArchiveTransfer._key_meta(str(key))
            if not entry.get("kind"):
                entry["kind"] = info["kind"]
            entry.setdefault("tmdb", info["tmdb"])
            entry.setdefault("title", info["title"])
            entry.setdefault("season", info["season"])
            entry.setdefault("folder", "")
            result[str(key)] = entry
        return result

    def _locate_pending_path(self, key: str, entry: Dict[str, Any], name: str) -> Optional[Path]:
        """定位待重试文件：优先用记录的目录，其次按去重键重新发现。"""
        folder = str(entry.get("folder") or "")
        if folder:
            candidate = Path(folder) / name
            if candidate.is_file():
                return candidate
        if key.startswith("manual:"):
            candidate = Path(key.split(":", 1)[1]) / name
            return candidate if candidate.is_file() else None
        root = Path(str(self._cfg.get("source_path") or "")).expanduser()
        if not root.is_dir():
            return None
        if key.startswith("movie:"):
            for movie in self._discover_movies(root):
                if self._movie_key(movie) == key:
                    candidate = Path(movie["path"]) / name
                    if candidate.is_file():
                        return candidate
            return None
        if key.startswith("tv:"):
            for season in self._discover_seasons(root):
                if self._season_key(season) == key:
                    candidate = Path(season["path"]) / name
                    if candidate.is_file():
                        return candidate
            return None
        return None

    def _new_files_in_folder(
        self,
        state: Dict[str, Any],
        key: str,
        entry: Dict[str, Any],
        known: Sequence[str],
    ) -> List[str]:
        """
        扫描条目目录，返回既不在已搬运记录、也不在待重试清单里的新文件。

        多版本电影常被补进同一个目录，重试整项时用这个结果顺带感知目录变化。
        """
        folder = str(entry.get("folder") or "")
        if not folder:
            return []
        path = Path(folder)
        if not path.is_dir():
            return []
        record = (state.get("done") or {}).get(key)
        uploaded = self._record_files(record) if isinstance(record, dict) else set()
        seen = {str(name) for name in known} | uploaded
        return [
            file.name for file in self._uploadable_files(path)
            if file.name not in seen and self._is_new_file(file)
        ]

    # ====================== 重试与强制上传 ======================

    def _retry_body(
        self,
        keys: Sequence[str],
        files: Sequence[str],
        force: bool,
        trigger: str = "秒传重试",
    ) -> None:
        """
        重试待重试队列：默认只上传已可秒传的文件，force=True 时跳过预检直接上传。

        :param keys: 待重试条目键，可包含多个季或整组 TMDB 条目
        :param files: 限定文件名；为空表示处理条目下的全部文件
        :param force: 是否强制上传
        :param trigger: 触发来源，用于日志
        """
        state = self._load_state()
        self._task_current("整理待重试队列")
        pending = state.get("pending") or {}
        wanted = {str(name) for name in files if str(name)}
        targets: List[Tuple[str, Dict[str, Any], List[str]]] = []
        for key in keys:
            entry = pending.get(key)
            if not isinstance(entry, dict):
                continue
            entry_files = entry.get("files") if isinstance(entry.get("files"), dict) else {}
            names = [name for name in entry_files if not wanted or name in wanted]
            if names and not wanted:
                # 整项/整季重试时顺带感知目录变化：同一目录后来新增的版本也会一起处理
                names.extend(self._new_files_in_folder(state, str(key), entry, names))
            if names:
                targets.append((str(key), entry, names))
        total = sum(len(names) for _, _, names in targets)
        self._task_set(total=total)
        if not total:
            self._record(state, "重试", trigger, True, "没有可处理的待重试文件")
            self._save_state(state)
            return
        target_dir = self._target_dir()
        if not target_dir:
            self._record(state, "重试", trigger, False, "无法获取目标目录")
            self._task_add(failed=1)
            self._save_state(state)
            return
        notifications: Dict[str, Dict[str, Any]] = {}
        for key, entry, names in targets:
            if self._stop_requested():
                break
            meta = {
                "key": key,
                "kind": str(entry.get("kind") or "manual"),
                "tmdb": str(entry.get("tmdb") or ""),
                "title": str(entry.get("title") or self._display_key(key)),
                "season": entry.get("season") if isinstance(entry.get("season"), int) else None,
                "folder": str(entry.get("folder") or ""),
            }
            paths: List[Path] = []
            for name in names:
                path = self._locate_pending_path(key, entry, name)
                if path is None:
                    self._pending_drop(state, key, [name])
                    self._record(state, "重试", name, False, "源文件已不存在，已移出待重试队列")
                    continue
                paths.append(path)
            if not paths:
                self._save_state(state)
                continue
            ok_names, failed_names, held = self._handle_files(
                state, target_dir, paths, meta, force=force,
                abort_on_miss=str(meta["kind"]) == "tv",
            )
            self._task_add(processed=len(paths))
            if ok_names:
                record = self._done_record(state, key, self._kind_label(meta["kind"]), meta["title"])
                uploaded = self._record_files(record)
                uploaded.update(ok_names)
                self._set_record_files(record, uploaded)
                record["time"] = self._now()
                self._notify_uploads(notifications, meta, ok_names, paths)
                self._record(
                    state, "重试", meta["title"], True,
                    f"{'强制' if force else '秒传'}上传成功 {len(ok_names)} 个文件",
                )
            if held:
                self._record(
                    state, "重试", meta["title"], True,
                    f"仍有 {len(held)} 个文件暂不可秒传，继续留在队列：{self._preview(held)}",
                )
            if failed_names:
                self._record(state, "重试", meta["title"], False, f"{len(failed_names)} 个文件上传失败")
            self._save_state(state)
        self._save_state(state)
        self._send_notifications(notifications)

    def _manual_body(self, paths: Sequence[Path], force: bool) -> None:
        """把用户手动选择的目录或文件按同一套秒传策略上传。"""
        state = self._load_state()
        self._task_current("收集待上传文件")
        units: List[Dict[str, Any]] = []
        for path in paths:
            units.extend(self._collect_units(path))
        total = sum(len(unit["files"]) for unit in units)
        self._task_set(total=total)
        if not total:
            self._record(state, "手动上传", "所选路径", False, "没有可上传的文件（可能全部命中禁传后缀）")
            self._save_state(state)
            return
        target_dir = self._target_dir()
        if not target_dir:
            self._record(state, "手动上传", "所选路径", False, "无法获取目标目录")
            self._task_add(failed=1)
            self._save_state(state)
            return
        notifications: Dict[str, Dict[str, Any]] = {}
        for unit in units:
            if self._stop_requested():
                break
            meta = unit["meta"]
            record = self._done_record(
                state, str(meta["key"]), self._kind_label(str(meta["kind"])), str(meta["title"]),
            )
            ok_names, failed_names, held = self._handle_files(
                state, target_dir, unit["files"], meta, force=force,
                abort_on_miss=str(meta["kind"]) == "tv",
            )
            self._task_add(processed=len(unit["files"]))
            if ok_names:
                uploaded = self._record_files(record)
                uploaded.update(ok_names)
                self._set_record_files(record, uploaded)
                record["time"] = self._now()
                self._notify_uploads(notifications, meta, ok_names, unit["files"])
            if held:
                self._record(
                    state, "手动上传", str(meta["title"]), True,
                    f"暂缓 {len(held)} 个文件（暂不可秒传，已记入待重试）：{self._preview(held)}",
                )
            elif ok_names and not failed_names:
                self._record(
                    state, "手动上传", str(meta["title"]), True,
                    f"{'强制' if force else '秒传'}上传成功 {len(ok_names)} 个文件",
                )
            if failed_names:
                self._record(
                    state, "手动上传", str(meta["title"]), False, f"{len(failed_names)} 个文件上传失败",
                )
            self._save_state(state)
        self._save_state(state)
        self._send_notifications(notifications)

    # ====================== 路径展开与浏览 ======================

    def _collect_units(self, path: Path, depth: int = 0) -> List[Dict[str, Any]]:
        """把用户选择的路径展开成上传单元：电影目录、季目录、普通目录或单文件。"""
        if path.is_file():
            return [self._file_unit(path)]
        if not path.is_dir():
            return []
        match = TMDB_PATTERN.search(path.name) or TMDB_PATTERN.search(path.parent.name)
        tmdb = match.group(1) if match else ""
        season_dirs = [
            child for child in self._subdirs(path) if self._season_number(child.name) is not None
        ]
        if tmdb and season_dirs:
            return [self._season_unit(child, tmdb, series=path) for child in season_dirs]
        files = self._uploadable_files(path)
        if files:
            return [self._folder_unit(path, files, tmdb)]
        if depth >= UNIT_DEPTH_LIMIT:
            return []
        units: List[Dict[str, Any]] = []
        for child in self._subdirs(path):
            units.extend(self._collect_units(child, depth + 1))
        return units

    def _folder_unit(self, folder: Path, files: Sequence[Path], tmdb: str) -> Dict[str, Any]:
        """把一个目录展开成电影单元或剧集单元（按文件名推断是否按集存放）。"""
        season_number = self._season_number(folder.name)
        numbers = {number for number in (self._episode_number(file.name) for file in files) if number}
        looks_like_tv = season_number is not None or (numbers and len(numbers) * 2 >= len(files))
        if looks_like_tv:
            return self._season_unit(
                folder, tmdb, season=season_number if season_number is not None else 1,
                series=folder.parent,
            )
        return self._movie_unit(folder, files, tmdb)

    def _season_unit(
        self,
        season_dir: Path,
        tmdb: str,
        season: Optional[int] = None,
        series: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """构造一个季上传单元。"""
        number = season if season is not None else self._season_number(season_dir.name)
        number = int(number) if number is not None else 1
        series_dir = series or season_dir.parent
        files = self._uploadable_files(season_dir)
        if tmdb:
            key = f"tv:{tmdb}:S{number}"
            kind = "tv"
            title = self._display_name(series_dir.name)
        else:
            key = f"manual:{season_dir}"
            kind = "manual"
            title = self._display_name(season_dir.name)
        return {
            "files": files,
            "meta": {
                "key": key,
                "kind": kind,
                "tmdb": tmdb,
                "title": title,
                "season": number,
                "folder": str(season_dir),
            },
        }

    def _movie_unit(self, folder: Path, files: Sequence[Path], tmdb: str) -> Dict[str, Any]:
        """构造一个电影（或普通目录）上传单元。"""
        if tmdb:
            key = f"movie:{tmdb}:{folder.name}"
            kind = "movie"
        else:
            key = f"manual:{folder}"
            kind = "manual"
        return {
            "files": list(files),
            "meta": {
                "key": key,
                "kind": kind,
                "tmdb": tmdb,
                "title": self._display_name(folder.name),
                "season": None,
                "folder": str(folder),
            },
        }

    def _file_unit(self, file: Path) -> Dict[str, Any]:
        """构造单文件上传单元，尽量从上层层级推断 TMDB、季与集。"""
        folder = file.parent
        season_number = self._season_number(folder.name)
        tmdb = ""
        match = TMDB_PATTERN.search(folder.name) or TMDB_PATTERN.search(folder.parent.name)
        if match:
            tmdb = match.group(1)
        if tmdb and season_number is not None:
            key = f"tv:{tmdb}:S{int(season_number)}"
            kind = "tv"
            title = self._display_name(folder.parent.name)
        elif tmdb:
            key = f"movie:{tmdb}:{folder.name}"
            kind = "movie"
            title = self._display_name(folder.name)
        else:
            key = f"manual:{folder}"
            kind = "manual"
            title = self._display_name(folder.name)
        return {
            "files": [file],
            "meta": {
                "key": key,
                "kind": kind,
                "tmdb": tmdb,
                "title": title,
                "season": int(season_number) if season_number is not None else None,
                "folder": str(folder),
            },
        }

    def _source_root(self) -> Path:
        """返回配置的源目录（展开 ~，不校验存在性）。"""
        return Path(str(self._cfg.get("source_path") or "")).expanduser()

    def _resolve_source_path(self, value: Any) -> Optional[Path]:
        """把页面传入的相对/绝对路径解析到源目录范围内；越界或不存在时返回 None。"""
        root = self._source_root()
        try:
            root = root.resolve()
        except OSError:
            return None
        raw = Path(str(value or "")).expanduser()
        candidate = raw if raw.is_absolute() else root / raw
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            return None
        return resolved if resolved.exists() else None

    def _browse_entry(self, item: Path, root: Path) -> Dict[str, Any]:
        """把目录项整理成页面可渲染的浏览条目。"""
        is_dir = item.is_dir()
        entry: Dict[str, Any] = {
            "name": item.name,
            "path": item.relative_to(root).as_posix() if item != root else "",
            "type": "dir" if is_dir else "file",
            "mtime": self._entry_mtime(item),
        }
        if is_dir:
            match = TMDB_PATTERN.search(item.name)
            entry["tmdb"] = match.group(1) if match else ""
            entry["season"] = self._season_number(item.name)
            children = self._subdirs(item)
            entry["season_dirs"] = sum(
                1 for child in children if self._season_number(child.name) is not None
            )
            try:
                entry["file_count"] = self._count_uploadable_files(item)
            except OSError:
                entry["file_count"] = 0
        else:
            try:
                entry["size"] = item.stat().st_size
            except OSError:
                entry["size"] = 0
            entry["episode"] = self._episode_number(item.name)
            entry["blocked"] = item.suffix.lower().lstrip(".") in self._blocked_exts()
            entry["video"] = item.suffix.lower() in VIDEO_EXTS
        return entry

    # ====================== TMDB 季信息 ======================

    def _season_status(self, tmdb_id: str, season_number: int) -> Optional[Dict[str, Any]]:
        """读取 TMDB 季信息，判断该季是否已完结。"""
        detail = self._tmdb_season_detail(tmdb_id, season_number)
        if not isinstance(detail, dict):
            return None
        episodes = detail.get("episodes")
        if not isinstance(episodes, list):
            return None
        total = 0
        aired = 0
        today = datetime.now(astimezone(settings.TZ)).date()
        for episode in episodes:
            if not isinstance(episode, dict):
                continue
            try:
                number = int(episode.get("episode_number") or 0)
            except (TypeError, ValueError):
                continue
            if number <= 0:
                continue
            total += 1
            air_date = str(episode.get("air_date") or "").strip()
            if not air_date:
                continue
            try:
                if datetime.strptime(air_date, "%Y-%m-%d").date() <= today:
                    aired += 1
            except ValueError:
                continue
        return {"total": total, "aired": aired, "complete": total > 0 and aired >= total}

    def _tmdb_season_detail(self, tmdb_id: str, season_number: int) -> Optional[Dict[str, Any]]:
        """
        读取 TMDB 季详情：配置了自定义 API Key 时直连 TMDB，否则沿用宿主查询。

        :param tmdb_id: TMDB 电视剧标识
        :param season_number: 季号
        :return: 季详情字典；查询失败时返回 None
        """
        api_key = str(self._cfg.get("tmdb_api_key") or "").strip()
        key = (str(tmdb_id), int(season_number))
        cache = getattr(self, "_season_cache", None)
        if cache is None:
            cache = self._season_cache = {}
        now = time.monotonic()
        cached = cache.get(key)
        if cached and now < cached[0]:
            return cached[1]

        detail: Optional[Dict[str, Any]] = None
        if api_key:
            detail = self._fetch_tmdb_season(tmdb_id, season_number, api_key)
            if not isinstance(detail, dict):
                logger.warning(
                    f"115 网盘秒传助手 使用自定义 TMDB API Key 查询 {tmdb_id} S{season_number} 失败，回退宿主 TMDB 查询"
                )
        if not isinstance(detail, dict):
            try:
                detail = self.chain.tmdb_info(int(tmdb_id), MediaType.TV, season_number) or {}
            except Exception as exc:  # noqa: BLE001 - 外部查询失败按未知处理
                logger.warning(f"115 网盘秒传助手 查询 TMDB {tmdb_id} S{season_number} 失败：{exc}")
                detail = None
        # 成功结果缓存较久，失败只短暂退避，避免反复失败刷屏与触发限流
        ttl = SEASON_CACHE_TTL if isinstance(detail, dict) and detail else SEASON_FAIL_BACKOFF
        cache[key] = (now + ttl, detail)
        return detail

    @staticmethod
    def _fetch_tmdb_season(
        tmdb_id: str,
        season_number: int,
        api_key: str,
    ) -> Optional[Dict[str, Any]]:
        """
        使用指定 API Key 请求 TMDB 季详情接口。

        :param tmdb_id: TMDB 电视剧标识
        :param season_number: 季号
        :param api_key: 自定义 TMDB API Key
        :return: 响应字典；请求或解析失败时返回 None
        """
        domain = str(getattr(settings, "TMDB_API_DOMAIN", "") or "api.themoviedb.org").strip()
        domain = domain.removeprefix("https://").removeprefix("http://").rstrip("/")
        url = f"https://{domain}/3/tv/{int(tmdb_id)}/season/{int(season_number)}"
        try:
            response = RequestUtils(
                ua=settings.NORMAL_USER_AGENT,
                proxies=settings.PROXY,
                timeout=10,
                verify=True,
                content_type="application/json",
            ).get_res(url, params={"api_key": api_key})
        except Exception as exc:  # noqa: BLE001 - 异常信息不含密钥
            logger.warning(
                f"115 网盘秒传助手 请求 TMDB {tmdb_id} S{season_number} 失败：{type(exc).__name__}"
            )
            return None
        if response is None:
            logger.warning(f"115 网盘秒传助手 请求 TMDB {tmdb_id} S{season_number} 失败：无响应")
            return None
        if response.status_code != 200:
            logger.warning(
                f"115 网盘秒传助手 请求 TMDB {tmdb_id} S{season_number} 失败：HTTP {response.status_code}"
            )
            return None
        try:
            detail = response.json()
        except ValueError:
            logger.warning(f"115 网盘秒传助手 解析 TMDB {tmdb_id} S{season_number} 响应失败")
            return None
        return detail if isinstance(detail, dict) else None

    # ====================== 目录发现 ======================

    @staticmethod
    def _subdirs(path: Path) -> List[Path]:
        """列出目录的一级子目录。"""
        try:
            return sorted(
                (item for item in path.iterdir() if item.is_dir() and not item.name.startswith(".")),
                key=lambda item: item.name,
            )
        except OSError:
            return []

    def _discover_movies(self, root: Path) -> List[Dict[str, Any]]:
        """发现源目录下带 TMDB 标记的电影目录。"""
        movie_root = root / "电影"
        if not movie_root.is_dir():
            return []
        entries: List[Dict[str, Any]] = []
        for child in self._subdirs(movie_root):
            candidates = [child] if TMDB_PATTERN.search(child.name) else self._subdirs(child)
            for item in candidates:
                match = TMDB_PATTERN.search(item.name)
                if not match:
                    continue
                entries.append({"path": item, "name": item.name, "tmdb": match.group(1)})
        return entries

    def _discover_seasons(self, root: Path) -> List[Dict[str, Any]]:
        """发现源目录下的电视剧季目录及本地集数。"""
        tv_root = root / "电视剧"
        if not tv_root.is_dir():
            return []
        entries: List[Dict[str, Any]] = []
        for child in self._subdirs(tv_root):
            series_dirs = [child] if TMDB_PATTERN.search(child.name) else self._subdirs(child)
            for series in series_dirs:
                match = TMDB_PATTERN.search(series.name)
                if not match:
                    continue
                tmdb_id = match.group(1)
                for season_dir in self._subdirs(series):
                    season_number = self._season_number(season_dir.name)
                    if season_number is None:
                        continue
                    episodes = self._episode_files(season_dir)
                    if not episodes:
                        continue
                    entries.append(
                        {
                            "path": season_dir,
                            "season": season_number,
                            "tmdb": tmdb_id,
                            "series_name": series.name,
                            "episodes": episodes,
                        }
                    )
        return entries

    @staticmethod
    def _season_number(name: str) -> Optional[int]:
        """从季目录名提取季号。"""
        match = re.search(r"Season\s*0*(\d{1,2})", name, re.IGNORECASE)
        if not match:
            match = re.search(r"(?<![A-Za-z0-9])S0*(\d{1,2})(?![0-9])", name, re.IGNORECASE)
        return int(match.group(1)) if match else None

    @staticmethod
    def _episode_number(name: str) -> Optional[int]:
        """从文件名提取集号。"""
        match = re.search(r"S\d{1,2}E0*(\d{1,3})", name, re.IGNORECASE)
        if not match:
            match = re.search(r"第\s*0*(\d{1,3})\s*[集话話]", name)
        return int(match.group(1)) if match else None

    def _episode_files(self, season_dir: Path) -> Dict[int, List[Path]]:
        """列出季目录中按集号索引的全部视频文件（同一集多版本全部保留）。"""
        result: Dict[int, List[Path]] = {}
        try:
            files = sorted(season_dir.iterdir(), key=lambda item: item.name)
        except OSError:
            return result
        for file in files:
            if not file.is_file() or file.name.startswith("."):
                continue
            if file.suffix.lower() not in VIDEO_EXTS:
                continue
            number = self._episode_number(file.name)
            if number is None:
                continue
            result.setdefault(number, []).append(file)
        return result

    # ====================== 状态与记录 ======================

    @staticmethod
    def _now() -> str:
        """返回宿主时区的当前时间字符串。"""
        return datetime.now(astimezone(settings.TZ)).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _clamp_minutes(value: Any, default: int = 10) -> int:
        """把重试间隔规整到 1~1440 分钟。"""
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            return default
        return max(1, min(1440, minutes))

    def _normalize_config(self, config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """把传入配置合并到默认值上并统一类型；旧版本键与未知键直接丢弃。"""
        merged: Dict[str, Any] = dict(self.defaults)
        if config:
            for key, value in config.items():
                if value is None or key in LEGACY_KEYS or key not in self.defaults:
                    continue
                merged[key] = value
        for key in ("enabled", "enable_movie", "enable_tv_completed", "enable_tv_incomplete", "notify"):
            merged[key] = bool(merged.get(key))
        merged["block_exts"] = ",".join(_parse_exts(str(merged.get("block_exts") or "")))
        merged["tmdb_api_key"] = str(merged.get("tmdb_api_key") or "").strip()
        merged["retry_interval_minutes"] = self._clamp_minutes(merged.get("retry_interval_minutes"))
        for key in ("source_path", "target_storage", "target_path", "schedules"):
            merged[key] = str(merged.get(key) or "")
        return merged

    def _baseline_summary(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """返回增量基线摘要，页面据此展示「从什么时候开始算新增」。"""
        baseline = state.get("baseline") if isinstance(state.get("baseline"), dict) else {}
        files = baseline.get("files") if isinstance(baseline.get("files"), dict) else {}
        source = str(baseline.get("source") or "")
        current = str(Path(str(self._cfg.get("source_path") or "")).expanduser())
        return {
            "time": str(baseline.get("time") or ""),
            "source": source,
            "count": len(files),
            "matches": bool(source) and source == current,
        }

    @staticmethod
    def _pending_config_summary(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """把暂存的上一轮配置整理成页面确认用的摘要。"""
        pending = state.get("pending_config")
        if not isinstance(pending, dict) or not pending:
            return None
        return {
            "source_path": str(pending.get("source_path") or ""),
            "target_storage": str(pending.get("target_storage") or ""),
            "target_path": str(pending.get("target_path") or ""),
            "schedules": str(pending.get("schedules") or ""),
            "enabled": bool(pending.get("enabled")),
            "keys": len(pending),
        }

    @staticmethod
    def _kind_label(kind: str) -> str:
        """把条目类型转为记录里的中文标签。"""
        return {"movie": "电影", "tv": "电视剧"}.get(str(kind), "手动")

    @staticmethod
    def _display_name(name: str) -> str:
        """去掉目录名中的 TMDB 标记用于展示。"""
        return TMDB_PATTERN.sub("", str(name)).strip() or str(name)

    @classmethod
    def _display_key(cls, key: str) -> str:
        """把内部去重键转成便于页面阅读的名称。"""
        if key.startswith("movie:"):
            parts = key.split(":", 2)
            return cls._display_name(parts[2]) if len(parts) > 2 else key
        if key.startswith("tv:"):
            parts = key.split(":")
            if len(parts) >= 3:
                season = parts[2].lstrip("S")
                return f"TMDB {parts[1]} S{int(season):02d}" if season.isdigit() else key
        if key.startswith("manual:"):
            return Path(key.split(":", 1)[1]).name or key
        return key

    @staticmethod
    def _key_meta(key: str) -> Dict[str, Any]:
        """从去重键解析条目类型、TMDB 标识、季号与展示名。"""
        parts = str(key).split(":", 2)
        kind = parts[0] if parts else "manual"
        if kind not in ("movie", "tv", "manual"):
            kind = "manual"
        tmdb = parts[1] if len(parts) > 1 and parts[1].isdigit() else ""
        season: Optional[int] = None
        title = ""
        if kind == "tv" and len(parts) > 2:
            tail = parts[2]
            if tail.upper().startswith("S") and tail[1:].isdigit():
                season = int(tail[1:])
        elif kind == "movie" and len(parts) > 2:
            title = CloudArchiveTransfer._display_name(parts[2])
        elif kind == "manual" and len(parts) > 1:
            title = Path(str(key).split(":", 1)[1]).name
        return {"kind": kind, "tmdb": tmdb, "season": season, "title": title}

    @staticmethod
    def _movie_key(movie: Dict[str, Any]) -> str:
        """生成电影条目的去重键。"""
        return f"movie:{movie['tmdb']}:{movie['name']}"

    @staticmethod
    def _season_key(season: Dict[str, Any]) -> str:
        """生成电视剧季条目的去重键。"""
        return f"tv:{season['tmdb']}:S{int(season['season'])}"

    @staticmethod
    def _record_files(record: Dict[str, Any]) -> set:
        """返回条目记录中已上传的文件名集合。"""
        raw = record.get("files") if isinstance(record, dict) else None
        if isinstance(raw, dict):
            return {str(name) for name in raw.keys()}
        if isinstance(raw, (list, tuple, set)):
            return {str(name) for name in raw}
        return set()

    @staticmethod
    def _set_record_files(record: Dict[str, Any], names: Iterable[str]) -> None:
        """写入按文件名排序去重后的已上传文件清单。"""
        record["files"] = sorted({str(name) for name in names})

    def _done_record(self, state: Dict[str, Any], key: str, kind: str, title: str) -> Dict[str, Any]:
        """取得或创建已搬运记录，用于文件级去重。"""
        done = state.setdefault("done", {})
        record = done.get(key)
        if not isinstance(record, dict):
            record = {
                "time": self._now(),
                "type": kind,
                "title": title,
                "target": str(self._cfg.get("target_path") or ""),
                "completed": False,
                "episodes": [],
                "files": [],
            }
        record.setdefault("files", [])
        record.setdefault("episodes", [])
        record["type"] = kind
        record["title"] = title or record.get("title") or ""
        done[key] = record
        return record

    def _load_state(self) -> Dict[str, Any]:
        """读取插件运行状态并补齐缺失字段（含旧版待重试结构迁移）。"""
        state = self.get_data("state") or {}
        if not isinstance(state, dict):
            state = {}
        # 旧版本记录过首次运行标记，2.0 起基线改用文件级快照，旧标记不再需要
        state.pop("baseline_ready", None)
        state.setdefault("done", {})
        state.setdefault("log", [])
        state.setdefault("last_run", {})
        state["pending"] = self._migrate_pending(state.get("pending"))
        return state

    def _save_state(self, state: Dict[str, Any]) -> None:
        """保存插件运行状态。"""
        try:
            self.save_data("state", state)
        except Exception as exc:  # noqa: BLE001 - 状态写入失败只记录
            logger.warning(f"115 网盘秒传助手 保存状态失败：{exc}")

    def _save_state_throttled(self, state: Dict[str, Any], force: bool = False) -> None:
        """运行中按间隔落盘，避免每个文件都写整份状态拖慢上传。"""
        now = time.monotonic()
        if not force and now - self._last_state_save < STATE_SAVE_INTERVAL:
            return
        self._last_state_save = now
        self._save_state(state)

    def _purge_state(self) -> None:
        """清空运行状态：已搬运记录、待重试队列、日志与上次运行结果。"""
        try:
            self.save_data("state", {})
        except Exception as exc:  # noqa: BLE001 - 清空失败只记录
            logger.warning(f"115 网盘秒传助手 清空运行状态失败：{exc}")
        self._task = {}

    def _has_leftover_config(self, config: Optional[Dict[str, Any]]) -> bool:
        """判断传入配置是否来自上一轮安装：含旧版本键或与默认值不同即为残留。"""
        if not config:
            return False
        for key, value in config.items():
            if value is None:
                continue
            if key not in self.defaults or value != self.defaults[key]:
                return True
        return False

    def _record(self, state: Dict[str, Any], kind: str, name: str, ok: bool, detail: str) -> None:
        """记录一条便于页面查看的运行日志，连续重复的记录只保留一条。"""
        log = state.setdefault("log", [])
        entry = {"time": self._now(), "kind": kind, "name": name, "ok": bool(ok), "detail": detail}
        if log:
            last = log[0]
            if (
                last.get("kind") == kind
                and last.get("name") == name
                and last.get("ok") == bool(ok)
                and last.get("detail") == detail
            ):
                last["time"] = entry["time"]
                last["count"] = int(last.get("count") or 1) + 1
                return
        log.insert(0, entry)
        del log[LOG_LIMIT:]

    # ====================== 整理入库通知 ======================

    @staticmethod
    def _notification_key(kind: str, tmdb_id: str) -> str:
        """生成按 TMDB ID 聚合的通知键：电影与剧集各自独立。"""
        return f"{kind}:{tmdb_id}"

    def _notify_uploads(
        self,
        notifications: Optional[Dict[str, Dict[str, Any]]],
        meta: Dict[str, Any],
        ok_names: Sequence[str],
        files: Sequence[Path],
    ) -> None:
        """把本次成功上传的文件按 TMDB 聚合，供任务结束后逐条通知。"""
        if notifications is None or not ok_names:
            return
        tmdb_id = str(meta.get("tmdb") or "")
        if not tmdb_id.isdigit():
            return
        kind = "movie" if str(meta.get("kind")) == "movie" else "tv"
        names = {str(name) for name in ok_names}
        uploaded_paths = [file for file in files if file.name in names]
        seasons: Optional[Dict[int, List[int]]] = None
        season_number = meta.get("season")
        if kind == "tv" and isinstance(season_number, int):
            numbers = [
                number for number in (self._episode_number(name) for name in ok_names) if number
            ]
            if numbers:
                seasons = {season_number: numbers}
        self._record_uploads(
            notifications,
            kind,
            tmdb_id,
            str(meta.get("title") or f"TMDB {tmdb_id}"),
            uploaded_paths,
            seasons=seasons,
        )

    def _record_uploads(
        self,
        notifications: Dict[str, Dict[str, Any]],
        kind: str,
        tmdb_id: str,
        title: str,
        files: Sequence[Path],
        seasons: Optional[Dict[int, Iterable[int]]] = None,
    ) -> None:
        """把成功上传的文件累积到通知上下文。"""
        if not files:
            return
        key = self._notification_key(str(kind), str(tmdb_id))
        entry = notifications.setdefault(
            key,
            {
                "kind": str(kind),
                "tmdb_id": str(tmdb_id),
                "title": title,
                "files": [],
                "size": 0,
                "seasons": {},
            },
        )
        for file in files:
            entry["files"].append(file.name)
            try:
                entry["size"] += int(file.stat().st_size)
            except OSError:
                continue
        if seasons:
            for season_number, episodes in seasons.items():
                bucket = entry["seasons"].setdefault(int(season_number), set())
                bucket.update(int(number) for number in episodes if number)

    def _organize_message(self, mediainfo: MediaInfo, file_count: int = 0) -> Message:
        """构造入库通知消息对象（封面、海报、记录入口）。

        场景用插件消息（MessageType.Plugin），走渠道的「插件」开关，不受 MP「整理入库」场景开关影响；
        内容类型仍为 OrganizeSuccess，继续套用 MP 的整理入库通知模板。
        """
        history_url = self._history_url()
        buttons = (
            [[{"text": "查看整理记录", "url": history_url}]]
            if file_count > 1 and history_url else None
        )
        return Message(
            mtype=MessageType.Plugin,
            ctype=ContentType.OrganizeSuccess,
            image=mediainfo.get_message_image() or None,
            poster=mediainfo.get_poster_image() or None,
            link=history_url,
            buttons=buttons,
        )

    def _history_url(self) -> Optional[str]:
        """返回整理记录页地址；未配置访问域名时返回空，避免通知附带空链接。"""
        try:
            return settings.MP_DOMAIN("#/history")
        except Exception:  # noqa: BLE001 - 地址生成失败时不影响通知
            return None

    @staticmethod
    def _mp_notify_hint() -> Optional[str]:
        """检查 MoviePilot 侧通知配置，返回需要提醒用户补齐的说明。"""
        try:
            configs = ServiceConfigHelper.get_notification_configs() or []
        except Exception as exc:  # noqa: BLE001 - 检查失败不阻断通知发送
            logger.debug(f"115 网盘秒传助手 读取 MP 通知渠道失败：{exc}")
            return None
        channels = [
            conf for conf in configs
            if getattr(conf, "enabled", False)
            and getattr(conf, "notification_enabled", True) is not False
        ]
        if not channels:
            return "MoviePilot 还没有可用的通知渠道，请到「设置 → 通知」启用渠道及其通知功能。"
        scene = MessageType.Plugin.value

        def _covers_scene(conf: Any) -> bool:
            """判断渠道是否通过场景开关或通知规则覆盖了插件通知事件。"""
            if scene in (getattr(conf, "switchs", None) or []):
                return True
            for rule in getattr(conf, "notification_rules", None) or []:
                if getattr(rule, "enabled", True) is False:
                    continue
                if scene in (getattr(rule, "message_types", None) or ()):
                    return True
            return False

        if not any(_covers_scene(conf) for conf in channels):
            return (
                f"MoviePilot 通知渠道未勾选「{scene}」场景，也未添加匹配该场景的通知规则，"
                "请到「设置 → 通知」补充（场景独立于 MP 的「整理入库」开关）。"
            )
        return None

    def _send_notifications(self, notifications: Dict[str, Dict[str, Any]]) -> None:
        """逐个 TMDB ID 发送整理入库通知，复用 MP 开关、路由与模板。"""
        if not notifications:
            return
        if not self._cfg.get("notify"):
            return
        hint = self._mp_notify_hint()
        if hint:
            logger.warning(f"115 网盘秒传助手 {hint}")
            try:
                state = self._load_state()
                self._record(state, "通知", "MP 通知设置", False, hint)
                self._save_state(state)
            except Exception as exc:  # noqa: BLE001 - 提醒写入失败不影响通知
                logger.debug(f"115 网盘秒传助手 记录 MP 通知提醒失败：{exc}")
        for entry in notifications.values():
            try:
                self._send_notification(entry)
            except Exception as exc:  # noqa: BLE001 - 单个条目通知失败不影响其余条目
                logger.warning(
                    f"115 网盘秒传助手 发送 TMDB {entry.get('tmdb_id')} 入库通知失败：{exc}"
                )

    def _send_notification(self, entry: Dict[str, Any]) -> None:
        """把一条 TMDB 条目的上传结果渲染为整理入库通知并交给宿主发送。"""
        kind = str(entry.get("kind") or "movie")
        tmdb_id = str(entry.get("tmdb_id") or "")
        media_type = MediaType.MOVIE if kind == "movie" else MediaType.TV
        mediainfo = self.chain.recognize_media(
            mtype=media_type,
            media_source=MediaSource.TMDB,
            media_id=tmdb_id,
        )
        if not mediainfo or not mediainfo.title:
            mediainfo = MediaInfo(
                title=str(entry.get("title") or f"TMDB {tmdb_id}"),
                year="",
                type=media_type,
                media_source=MediaSource.TMDB,
                media_id=tmdb_id,
            )
        mediainfo.title = mediainfo.title or str(entry.get("title") or f"TMDB {tmdb_id}")
        if not mediainfo.type:
            mediainfo.type = media_type
        if not mediainfo.category:
            mediainfo.category = media_type.value
        if not mediainfo.tmdb_id and tmdb_id.isdigit():
            mediainfo.tmdb_id = int(tmdb_id)
        try:
            self.chain.obtain_images(mediainfo)
        except Exception as exc:  # noqa: BLE001 - 缺图不影响通知发送
            logger.debug(f"115 网盘秒传助手 补全 TMDB {tmdb_id} 图片失败：{exc}")
        transferinfo = TransferInfo(
            file_count=len(entry.get("files") or []),
            total_size=int(entry.get("size") or 0),
            file_list=list(entry.get("files") or []),
            transfer_type="copy",
        )
        kwargs: Dict[str, Any] = {
            "mediainfo": mediainfo,
            "transferinfo": transferinfo,
        }
        if kind != "movie":
            season_episode = self._season_episode_text(entry.get("seasons") or {})
            if season_episode:
                kwargs["season_episode"] = season_episode
        self.chain.post_message(
            self._organize_message(mediainfo, len(entry.get("files") or [])), **kwargs
        )

    @staticmethod
    def _season_episode_text(seasons: Dict[int, Iterable[int]]) -> str:
        """把各季已上传集号格式化为 S01 E01-E05 形式。"""
        parts: List[str] = []
        for season_number in sorted(seasons):
            numbers = sorted({int(number) for number in seasons[season_number] if number})
            if not numbers:
                parts.append(f"S{season_number:02d}")
                continue
            ranges: List[str] = []
            start = end = numbers[0]
            for number in numbers[1:]:
                if number == end + 1:
                    end = number
                    continue
                ranges.append(f"E{start:02d}" if start == end else f"E{start:02d}-E{end:02d}")
                start = end = number
            ranges.append(f"E{start:02d}" if start == end else f"E{start:02d}-E{end:02d}")
            parts.append(f"S{season_number:02d} " + "、".join(ranges))
        return "、".join(parts)

    # ====================== 插件接口 ======================

    @staticmethod
    def _ok(data: Any = None, message: str = "") -> Dict[str, Any]:
        """统一的成功响应结构。"""
        return {"success": True, "message": message, "data": data}

    @staticmethod
    def _fail(message: str) -> Dict[str, Any]:
        """统一的失败响应结构。"""
        return {"success": False, "message": message, "data": None}

    def _config_snapshot(self) -> Dict[str, Any]:
        """返回页面展示用的配置摘要（不包含 TMDB Key 明文）。"""
        return {
            "source_path": str(self._cfg.get("source_path") or ""),
            "target_storage": str(self._cfg.get("target_storage") or ""),
            "target_path": str(self._cfg.get("target_path") or ""),
            "enable_movie": bool(self._cfg.get("enable_movie")),
            "enable_tv_completed": bool(self._cfg.get("enable_tv_completed")),
            "enable_tv_incomplete": bool(self._cfg.get("enable_tv_incomplete")),
            "block_exts": str(self._cfg.get("block_exts") or ""),
            "retry_interval_minutes": int(self._cfg.get("retry_interval_minutes") or 10),
            "tmdb_key_custom": bool(str(self._cfg.get("tmdb_api_key") or "").strip()),
            "notify": bool(self._cfg.get("notify")),
        }

    def api_overview(self) -> Dict[str, Any]:
        """接口：概览、任务进度、调度预览与运行日志。"""
        state = self._load_state()
        pending = state.get("pending") or {}
        pending_files = sum(
            len(entry.get("files") or {})
            for entry in pending.values()
            if isinstance(entry, dict)
        )
        schedules = []
        for entry in self._schedule_entries():
            schedules.append(
                {
                    "expr": entry["expr"],
                    "label": entry["label"],
                    "error": entry["error"],
                    "next": self._next_runs(entry["trigger"]) if entry["trigger"] else [],
                }
            )
        logs = [
            {
                "time": str(item.get("time") or ""),
                "kind": str(item.get("kind") or ""),
                "name": str(item.get("name") or ""),
                "ok": bool(item.get("ok")),
                "detail": str(item.get("detail") or ""),
                "count": int(item.get("count") or 1),
            }
            for item in (state.get("log") or [])
        ]
        notify_hint = self._mp_notify_hint() if self._cfg.get("notify") else None
        return self._ok(
            {
                "enabled": self.get_state(),
                "config": self._config_snapshot(),
                "counts": {
                    "done": len(state.get("done") or {}),
                    "pending_items": len(
                        [key for key, entry in pending.items() if isinstance(entry, dict)]
                    ),
                    "pending_files": pending_files,
                },
                "last_run": state.get("last_run") or {},
                "task": self._task_snapshot(),
                "schedules": schedules,
                "logs": logs,
                "notify_hint": notify_hint,
                "rapid": self._rapid_probe(),
                "baseline": self._baseline_summary(state),
                "pending_config": self._pending_config_summary(state),
            }
        )

    def api_pending(self) -> Dict[str, Any]:
        """接口：待重试队列（按 TMDB 条目聚合，剧集可展开到季与集）。"""
        state = self._load_state()
        groups = self._pending_groups(state)
        return self._ok(
            {
                "groups": groups,
                "total_files": sum(group["total_files"] for group in groups),
            }
        )

    def api_browse(self, path: str = "") -> Dict[str, Any]:
        """接口：浏览源目录内的目录与文件，供手动选择上传目标。"""
        root = self._source_root()
        try:
            root = root.resolve()
        except OSError:
            return self._fail(f"源目录不可用：{root}")
        if not root.is_dir():
            return self._fail(f"源目录不存在：{root}")
        current = self._resolve_source_path(path) if str(path or "").strip() else root
        if current is None:
            return self._fail("只能浏览源目录内的路径")
        if not current.is_dir():
            return self._fail("所选路径不是目录")
        entries: List[Dict[str, Any]] = []
        try:
            children = [
                item for item in current.iterdir() if not item.name.startswith(".")
            ]
        except OSError as exc:
            return self._fail(f"读取目录失败：{exc}")
        for item in children:
            entries.append(self._browse_entry(item, root))
        # 目录在前，组内按最后修改时间倒序（最近变化的排在前面，便于找新增资源）
        entries.sort(
            key=lambda entry: (
                entry.get("type") != "dir",
                -float(entry.get("mtime") or 0),
                entry.get("name") or "",
            )
        )
        relative = "" if current == root else current.relative_to(root).as_posix()
        parent = None
        if current != root:
            parent = "" if current.parent == root else current.parent.relative_to(root).as_posix()
        return self._ok(
            {
                "root": str(root),
                "path": relative,
                "parent": parent,
                "blocked_exts": sorted(self._blocked_exts()),
                "entries": entries,
            }
        )

    def api_precheck(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：预检所选目录/文件能否秒传，不产生任何上传数据。"""
        payload = payload or {}
        raw_paths = payload.get("paths")
        if not raw_paths and payload.get("path"):
            raw_paths = [payload.get("path")]
        if not isinstance(raw_paths, list) or not raw_paths:
            return self._fail("请先选择要预检的目录或文件")
        target_dir = self._target_dir()
        files: List[Dict[str, Any]] = []
        truncated = False
        units: List[Dict[str, Any]] = []
        for value in raw_paths:
            resolved = self._resolve_source_path(value)
            if resolved is None:
                return self._fail(f"路径不在源目录内或不存在：{value}")
            units.extend(self._collect_units(resolved))
        for unit in units:
            meta = unit["meta"]
            for file in unit["files"]:
                if len(files) >= PRECHECK_FILE_LIMIT:
                    truncated = True
                    break
                verdict = self._rapid_status(file, target_dir)
                try:
                    size = file.stat().st_size
                except OSError:
                    size = 0
                files.append(
                    {
                        "key": meta["key"],
                        "title": meta["title"],
                        "season": meta.get("season"),
                        "name": file.name,
                        "episode": self._episode_number(file.name),
                        "size": size,
                        "state": str(verdict.get("state") or "unknown"),
                        "reason": str(verdict.get("reason") or ""),
                    }
                )
            if truncated:
                break
        summary = {"total": len(files), "hit": 0, "miss": 0, "unknown": 0}
        for item in files:
            state_name = item["state"]
            if state_name == "hit":
                summary["hit"] += 1
            elif state_name == "miss":
                summary["miss"] += 1
            else:
                summary["unknown"] += 1
        return self._ok(
            {
                "files": files,
                "summary": summary,
                "truncated": truncated,
                "limit": PRECHECK_FILE_LIMIT,
                "rapid_available": target_dir is not None and self._rapid_pan() is not None,
            }
        )

    def api_upload(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：上传所选目录或文件；force=True 时跳过秒传预检强制上传。"""
        if not self.get_state():
            return self._fail("插件未启用")
        payload = payload or {}
        raw_paths = payload.get("paths")
        if not raw_paths and payload.get("path"):
            raw_paths = [payload.get("path")]
        if not isinstance(raw_paths, list) or not raw_paths:
            return self._fail("请先选择要上传的目录或文件")
        force = bool(payload.get("force"))
        resolved: List[Path] = []
        for value in raw_paths:
            path = self._resolve_source_path(value)
            if path is None:
                return self._fail(f"路径不在源目录内或不存在：{value}")
            resolved.append(path)
        label = "手动强制上传" if force else "手动秒传上传"
        outcome = self._launch("manual", label, force, lambda: self._manual_body(resolved, force))
        if outcome == "busy":
            return self._fail("当前已有任务在运行，请等待完成或先中断")
        message = f"已开始：{label}"
        if outcome.startswith("queued:"):
            message = f"{label} 已加入队列，排第 {outcome.split(':', 1)[1]} 位"
        return self._ok({"paths": [str(path) for path in resolved], "queued": outcome}, message)

    def api_scan(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：立即扫描一次源目录。"""
        if not self.get_state():
            return self._fail("插件未启用")
        outcome = self._launch("scan", "立即扫描", False, lambda: self._scan_body("页面手动触发"))
        if outcome == "busy":
            return self._fail("当前已有任务在运行，请等待完成或先中断")
        if outcome.startswith("queued:"):
            return self._ok({"queued": outcome}, f"扫描已加入队列，排第 {outcome.split(':', 1)[1]} 位")
        return self._ok(None, "已开始扫描源目录")

    def api_retry(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：重试待重试条目；keys 可为整组 TMDB 的多条记录，files 可限定单集。"""
        if not self.get_state():
            return self._fail("插件未启用")
        payload = payload or {}
        raw_keys = payload.get("keys")
        if isinstance(raw_keys, str):
            raw_keys = [raw_keys]
        keys = [str(key) for key in (raw_keys or []) if str(key)]
        if not keys:
            return self._fail("请先选择要重试的条目")
        raw_files = payload.get("files")
        if isinstance(raw_files, str):
            raw_files = [raw_files]
        files = [str(name) for name in (raw_files or []) if str(name)]
        force = bool(payload.get("force"))
        pending = self._load_state().get("pending") or {}
        matched = [key for key in keys if key in pending]
        if not matched:
            return self._fail("所选条目已不在待重试队列")
        label = "待重试强制上传" if force else "待重试秒传复查"
        outcome = self._launch(
            "retry",
            label,
            force,
            lambda: self._retry_body(matched, files, force, trigger=label),
        )
        if outcome == "busy":
            return self._fail("当前已有任务在运行，请等待完成或先中断")
        message = f"已开始：{label}"
        if outcome.startswith("queued:"):
            message = f"{label} 已加入队列，排第 {outcome.split(':', 1)[1]} 位"
        return self._ok(
            {"keys": matched, "files": files, "force": force, "queued": outcome}, message
        )

    def api_pending_remove(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：把条目或单个文件移出待重试队列（不会删除网盘与本地文件）。"""
        payload = payload or {}
        raw_keys = payload.get("keys")
        if isinstance(raw_keys, str):
            raw_keys = [raw_keys]
        keys = [str(key) for key in (raw_keys or []) if str(key)]
        if not keys:
            return self._fail("请先选择要移出的条目")
        raw_files = payload.get("files")
        if isinstance(raw_files, str):
            raw_files = [raw_files]
        files = [str(name) for name in (raw_files or []) if str(name)]
        state = self._load_state()
        removed = 0
        for key in keys:
            entry = (state.get("pending") or {}).get(key)
            if not isinstance(entry, dict):
                continue
            if files:
                entry_files = entry.get("files") if isinstance(entry.get("files"), dict) else {}
                names = [name for name in files if name in entry_files]
                removed += len(names)
                self._pending_drop(state, key, names)
            else:
                entry_files = entry.get("files") if isinstance(entry.get("files"), dict) else {}
                removed += len(entry_files)
                self._pending_drop(state, key, [])
        self._save_state(state)
        return self._ok({"removed": removed}, f"已移除 {removed} 个待重试文件")

    def api_pending_clear(self) -> Dict[str, Any]:
        """接口：清空整个待重试队列（不动已搬运记录，也不删除网盘与本地文件）。"""
        if self._task.get("running"):
            return self._fail("任务进行中，请先中断任务再清空队列")
        state = self._load_state()
        pending = state.get("pending") or {}
        removed = sum(
            len(entry.get("files") or {}) for entry in pending.values() if isinstance(entry, dict)
        )
        state["pending"] = {}
        self._save_state(state)
        return self._ok({"removed": removed}, f"已清空待重试队列（{removed} 个文件）")

    def api_logs_clear(self) -> Dict[str, Any]:
        """接口：清空运行日志（不影响已搬运记录与待重试队列）。"""
        if self._task.get("running"):
            return self._fail("任务进行中，请先中断任务再清空日志")
        state = self._load_state()
        removed = len(state.get("log") or [])
        state["log"] = []
        self._save_state(state)
        return self._ok({"removed": removed}, f"已清空运行日志（{removed} 条）")

    def api_baseline_rebuild(self) -> Dict[str, Any]:
        """接口：把源目录当前内容重建为增量基线，存量内容不再被视为新增。"""
        if self._task.get("running"):
            return self._fail("任务进行中，请先中断任务再重建基线")
        root = Path(str(self._cfg.get("source_path") or "")).expanduser()
        if not root.is_dir():
            return self._fail(f"源目录不存在：{root}")
        files = self._baseline_snapshot(root)
        state = self._load_state()
        state["baseline"] = {"source": str(root), "time": self._now(), "files": files}
        self._save_state(state)
        return self._ok(
            {"count": len(files)}, f"已把当前 {len(files)} 个文件设为基线，之后只处理新增内容"
        )

    def api_task_stop(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：中断当前任务（强制上传也可中断，已完成进度保留）。"""
    def api_task_stop(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：中断当前任务，并清空尚未开始的排队任务。"""
        with self._queue_lock:
            dropped = len(self._queue)
            self._queue.clear()
        if not self._task.get("running"):
            if dropped:
                return self._ok(
                    {"stopping": False, "dropped": dropped}, f"已清空排队的 {dropped} 个任务"
                )
            return self._fail("当前没有运行中的任务")
        self._stop.set()
        self._task_set(stopping=True)
        self._suppress_until = time.monotonic() + AUTO_SUPPRESS_SECONDS
        message = "已发送中断指令，当前文件处理完后停止，并暂停自动扫描与复查"
        if dropped:
            message += f"，并清空排队的 {dropped} 个任务"
        return self._ok({"stopping": True, "dropped": dropped}, message)

    def api_notify_test(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：发送一条模拟的通知，检查 MP 通知渠道与整理入库模板。"""
        if not self._cfg.get("notify"):
            detail = "插件通知开关未开启，已跳过发送"
            self._record_notify_test(False, detail)
            return self._fail(f"{detail}；请先在插件配置里开启「入库通知」")
        demo = MediaInfo(
            title="流浪地球",
            year="2019",
            type=MediaType.MOVIE,
            media_source=MediaSource.TMDB,
            media_id="535167",
        )
        demo.tmdb_id = 535167
        try:
            self.chain.obtain_images(demo)
        except Exception as exc:  # noqa: BLE001 - 缺图不影响发送模拟通知
            logger.debug(f"115 网盘秒传助手 补全模拟通知图片失败：{exc}")
        transferinfo = TransferInfo(
            file_count=1,
            total_size=1024 * 1024 * 1024,
            file_list=["demo.mkv"],
            transfer_type="copy",
        )
        try:
            self.chain.post_message(
                self._organize_message(demo),
                mediainfo=demo,
                transferinfo=transferinfo,
            )
        except Exception as exc:  # noqa: BLE001 - 通知失败返回提示
            logger.warning(f"115 网盘秒传助手 发送模拟通知失败：{exc}")
            self._record_notify_test(False, f"发送失败：{exc}")
            return self._fail(f"发送失败：{exc}")
        hint = self._mp_notify_hint()
        message = "模拟通知已发送（场景：插件），文案与样式由 MoviePilot 整理入库模板生成"
        if hint:
            message = f"{message}；提醒：{hint}"
            logger.warning(f"115 网盘秒传助手 {hint}")
        self._record_notify_test(True, "已发送模拟通知")
        return self._ok(
            {"tmdb_id": "535167", "type": "电影", "mp_notify_hint": hint},
            message,
        )

    def api_reset(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：清空插件配置与运行状态（不会删除网盘或本地文件）。"""
        if self._task.get("running"):
            return self._fail("当前有任务在运行，请先中断任务再清空")
        self._purge_state()
        self._cfg = dict(self.defaults)
        try:
            self.update_config(dict(self.defaults))
        except Exception as exc:  # noqa: BLE001 - 重置配置失败要明确告知
            logger.warning(f"115 网盘秒传助手 重置配置失败：{exc}")
            return self._fail(f"运行状态已清空，但重置配置失败：{exc}")
        logger.info("115 网盘秒传助手 配置与运行状态已清空")
        return self._ok(
            {"defaults": dict(self.defaults)},
            "已清空配置与运行状态，插件回到停用状态；建议重启插件让定时任务一并失效",
        )

    def api_config_restore(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：恢复上一轮安装保留的配置（旧版本键会被丢弃）。"""
        state = self._load_state()
        pending = state.get("pending_config")
        if not isinstance(pending, dict) or not pending:
            return self._fail("没有需要恢复的旧配置")
        merged = self._normalize_config(pending)
        try:
            self.update_config(merged)
        except Exception as exc:  # noqa: BLE001 - 保存失败要明确告知
            logger.warning(f"115 网盘秒传助手 恢复旧配置失败：{exc}")
            return self._fail(f"恢复配置失败：{exc}")
        self._cfg = merged
        state.pop("pending_config", None)
        self._save_state(state)
        logger.info("115 网盘秒传助手 已恢复上一轮安装保留的配置")
        return self._ok(
            {"config": merged},
            "已恢复旧配置；请重载/重启插件让定时任务按新配置生效",
        )

    def api_config_discard(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：忽略上一轮安装保留的配置，继续使用默认配置。"""
        state = self._load_state()
        if not isinstance(state.get("pending_config"), dict):
            return self._fail("没有需要忽略的旧配置")
        state.pop("pending_config", None)
        self._save_state(state)
        logger.info("115 网盘秒传助手 已忽略上一轮安装保留的配置，继续使用默认配置")
        return self._ok(None, "已忽略旧配置，继续保持默认配置（未启用）")

    def _record_notify_test(self, ok: bool, detail: str) -> None:
        """把模拟通知结果写入运行日志，便于在详情页确认点击已生效。"""
        try:
            state = self._load_state()
            self._record(state, "模拟通知", "测试", ok, detail)
            self._save_state(state)
        except Exception as exc:  # noqa: BLE001 - 记录失败不影响接口返回
            logger.debug(f"115 网盘秒传助手 记录模拟通知日志失败：{exc}")
