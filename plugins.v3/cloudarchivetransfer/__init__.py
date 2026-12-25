"""115 网盘秒传助手插件：把电影与电视剧集按完结规则秒传搬运到 115 网盘目标目录。"""

from __future__ import annotations

import re
import shutil
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from apscheduler.triggers.cron import CronTrigger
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
# 运行日志保留与展示上限，避免详情页随运行次数无限变长
LOG_LIMIT = 40
DISPLAY_LOG_ROWS = 12
# 待重试队列在详情页按条目聚合展示的上限
DISPLAY_PENDING_ITEMS = 12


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
    """把电影与电视剧集按完结规则秒传搬运到 115 网盘目标目录。"""

    plugin_name = "115 网盘秒传助手"
    plugin_desc = (
        "把电影与电视剧集按勾选规则秒传搬运到 115 网盘（如 /CMS/待整理/）：同一电影或同一集的多版本文件全部搬运，"
        "后续新增版本自动补传；可分别开关电影、已完结季、未完结季，支持源目录、目标目录、多个 Cron 触发时间、"
        "首次运行是否上传已有内容、禁传后缀、115 秒传预检与待重试队列、自定义 TMDB API Key。"
    )
    plugin_icon = "clouddisk.png"
    plugin_color = "#1565C0"
    plugin_version = "1.4.6"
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
        "backfill": False,
        "schedules": "0 3 * * *",
        "notify": True,
        "run_now": False,
        "run_pending_now": False,
        "block_exts": "jpg, jpeg, png, nfo, webp",
        "rapid_check": True,
        "rapid_mode": "defer",
        "rapid_retry_cron": "*/10 * * * *",
        "tmdb_api_key": "",
    }

    def __init__(self) -> None:
        """初始化插件实例的配置与扫描互斥状态。"""
        super().__init__()
        self._cfg: Dict[str, Any] = dict(self.defaults)
        self._scan_lock = threading.Lock()
        self._scanning = False
        self._pending_stop = threading.Event()
        self._pending_running = False

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取插件配置，并在需要时安排一次立即运行。"""
        self.stop_service()
        merged: Dict[str, Any] = dict(self.defaults)
        if config:
            for key, value in config.items():
                if value is not None:
                    merged[key] = value
        for key in (
            "enabled",
            "enable_movie",
            "enable_tv_completed",
            "enable_tv_incomplete",
            "backfill",
            "notify",
            "run_now",
            "run_pending_now",
            "rapid_check",
        ):
            merged[key] = bool(merged.get(key))
        merged.pop("extra_exts", None)
        merged["block_exts"] = ",".join(_parse_exts(str(merged.get("block_exts") or "")))
        merged["tmdb_api_key"] = str(merged.get("tmdb_api_key") or "").strip()
        self._cfg = merged
        if merged["run_now"]:
            self._cfg["run_now"] = False
            try:
                self.update_config(self._cfg)
            except Exception as exc:  # noqa: BLE001 - 回写失败不影响本次运行
                logger.warning(f"115 网盘秒传助手 复位立即运行开关失败：{exc}")
            queued = add_plugin_once_job(
                self.__class__.__name__,
                "CloudArchiveTransferManualOnce",
                self._run_scan,
                "115 网盘秒传助手 立即运行",
                delay_seconds=2,
                func_kwargs={"trigger": "立即运行"},
            )
            logger.info(f"115 网盘秒传助手 已安排立即运行：{queued}")
        if merged.get("run_pending_now"):
            self._cfg["run_pending_now"] = False
            try:
                self.update_config(self._cfg)
            except Exception as exc:  # noqa: BLE001 - 回写失败不影响本次运行
                logger.warning(f"115 网盘秒传助手 复位立即上传开关失败：{exc}")
            queued = add_plugin_once_job(
                self.__class__.__name__,
                "CloudArchiveTransferPendingOnce",
                self._run_pending_upload,
                "115 网盘秒传助手 立即上传待重试文件",
                delay_seconds=2,
                func_kwargs={"trigger": "手动上传"},
            )
            logger.info(f"115 网盘秒传助手 已安排立即上传待重试文件：{queued}")
        logger.info(f"115 网盘秒传助手 配置已加载，启用状态：{self._cfg['enabled']}")

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return bool(self._cfg.get("enabled"))

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """插件不提供远程命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """注册页面按钮使用的插件 API。"""
        return [
            {
                "path": "/pending/upload",
                "endpoint": self.api_pending_upload,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "手动上传待重试文件",
                "description": "把待重试队列里的文件直接上传，不做秒传预检",
            },
            {
                "path": "/pending/stop",
                "endpoint": self.api_pending_stop,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "终止手动上传",
                "description": "终止正在运行的手动上传任务",
            },
            {
                "path": "/notify/test",
                "endpoint": self.api_notify_test,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "发送模拟通知",
                "description": "发送一条搬运结果格式的模拟通知，用于检查通知渠道与文案",
            },
        ]

    def stop_service(self) -> None:
        """停止插件时清理待执行的一次性任务。"""
        for job_id in (
            "CloudArchiveTransferDebounce",
            "CloudArchiveTransferManualOnce",
            "CloudArchiveTransferPendingOnce",
        ):
            try:
                remove_plugin_once_job(self.__class__.__name__, job_id)
            except Exception as exc:  # noqa: BLE001 - 清理失败只记录
                logger.debug(f"115 网盘秒传助手 清理一次性任务 {job_id} 失败：{exc}")

    def get_service(self) -> List[Dict[str, Any]]:
        """把多行 Cron 配置注册为宿主定时服务。"""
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
        if self._cfg.get("rapid_check") and str(self._cfg.get("rapid_mode") or "") == "hold":
            expr = str(self._cfg.get("rapid_retry_cron") or "").strip()
            if expr:
                try:
                    trigger = CronTrigger.from_crontab(expr, timezone=settings.TZ)
                except ValueError:
                    logger.warning(f"115 网盘秒传助手 秒传重试 Cron 无效，已跳过：{expr}")
                else:
                    jobs.append(
                        {
                            "id": "CloudArchiveTransferRapidRetry",
                            "name": "115 网盘秒传助手 · 秒传重试",
                            "trigger": trigger,
                            "func": self._scheduled_retry,
                            "func_kwargs": {"trigger": f"秒传重试 {expr}"},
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

    def _scheduled_scan(self, trigger: str = "定时") -> None:
        """在后台线程启动扫描，避免阻塞调度线程。"""
        if not self.get_state():
            return
        threading.Thread(target=self._run_scan, args=(trigger,), daemon=True).start()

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
        add_plugin_once_job(
            self.__class__.__name__,
            "CloudArchiveTransferDebounce",
            self._run_scan,
            "115 网盘秒传助手 整理后检查",
            delay_seconds=120,
            func_kwargs={"trigger": "整理完成事件"},
        )

    # ====================== 扫描与搬运 ======================

    def _scheduled_retry(self, trigger: str = "秒传重试") -> None:
        """在后台线程启动一次秒传重试检查。"""
        if not self.get_state():
            return
        threading.Thread(target=self._run_retry, args=(trigger,), daemon=True).start()

    def _run_retry(self, trigger: str = "秒传重试") -> None:
        """
        周期检查暂缓队列里的文件是否已可秒传，能秒传的立即上传。

        仅处理 state["pending"] 中记录的文件；轮询时只调用 115 上传初始化接口（不产生数据）。
        """
        if not self.get_state():
            return
        if not self._scan_lock.acquire(blocking=False):
            return
        self._scanning = True
        state = self._load_state()
        resolved = 0
        try:
            pending = state.get("pending") or {}
            if not pending:
                return
            target_dir = self._target_dir()
            if not target_dir:
                logger.warning("115 网盘秒传助手 秒传重试：无法获取目标目录")
                return
            for key in list(pending.keys()):
                files_map = pending.get(key) or {}
                for file_name in list(files_map.keys()):
                    # 待重试文件路径需重新定位：依据 key 找不到时跳过
                    path = self._locate_pending_file(state, key, file_name)
                    if path is None:
                        files_map.pop(file_name, None)
                        continue
                    verdict = self._rapid_status(path, target_dir)
                    if str(verdict.get("state") or "") != "hit":
                        continue
                    if self._upload_file(path, target_dir):
                        files_map.pop(file_name, None)
                        self._mark_file_uploaded(state, key, file_name)
                        resolved += 1
                        self._record(state, "秒传重试", file_name, True, "已可秒传，上传成功")
                if not files_map:
                    pending.pop(key, None)
            self._save_state(state)
            if resolved:
                logger.info(f"115 网盘秒传助手 秒传重试完成：{resolved} 个文件已上传")
        except Exception as exc:  # noqa: BLE001 - 重试失败不影响后续调度
            logger.error(f"115 网盘秒传助手 秒传重试失败：{exc}")
        finally:
            self._scanning = False
            self._scan_lock.release()

    def _locate_pending_file(
        self, state: Dict[str, Any], key: str, file_name: str
    ) -> Optional[Path]:
        """根据条目键与文件名重新定位本地待重试文件。"""
        root = Path(str(self._cfg.get("source_path") or "")).expanduser()
        if not root.is_dir():
            return None
        if key.startswith("movie:"):
            for movie in self._discover_movies(root):
                if self._movie_key(movie) == key:
                    candidate = Path(movie["path"]) / file_name
                    if candidate.is_file():
                        return candidate
            return None
        if key.startswith("tv:"):
            for season in self._discover_seasons(root):
                if self._season_key(season) == key:
                    candidate = Path(season["path"]) / file_name
                    if candidate.is_file():
                        return candidate
            return None
        return None

    # ====================== 手动上传待重试文件 ======================

    def _run_pending_upload(self, trigger: str = "手动上传") -> None:
        """
        手动把待重试队列里的文件直接上传，不做秒传预检，可被「终止上传」随时打断。

        每完成一个文件就写回队列，因此中途终止不会丢失已完成的进度。
        """
        if not self.get_state():
            logger.info("115 网盘秒传助手 未启用，跳过手动上传")
            return
        if not self._scan_lock.acquire(blocking=False):
            logger.info("115 网盘秒传助手 已有任务在运行，跳过本次手动上传")
            return
        self._scanning = True
        self._pending_stop.clear()
        state = self._load_state()
        uploaded = failed = 0
        notifications: Dict[str, Dict[str, Any]] = {}
        try:
            pending = state.get("pending") or {}
            if not pending:
                self._record(state, "手动上传", "待重试队列", True, "队列为空，无需上传")
                self._save_state(state)
                logger.info("115 网盘秒传助手 手动上传：待重试队列为空")
                return
            target_dir = self._target_dir()
            if not target_dir:
                self._record(state, "手动上传", "待重试队列", False, "无法获取目标目录")
                self._save_state(state)
                return
            for key in list(pending.keys()):
                files_map = pending.get(key) or {}
                for file_name in list(files_map.keys()):
                    if self._pending_stop.is_set():
                        logger.info("115 网盘秒传助手 手动上传被终止")
                        self._record(state, "手动上传", "待重试队列", True, "已被手动终止")
                        break
                    path = self._locate_pending_file(state, key, file_name)
                    if path is None:
                        files_map.pop(file_name, None)
                        continue
                    if self._upload_file(path, target_dir):
                        files_map.pop(file_name, None)
                        self._mark_file_uploaded(state, key, file_name)
                        self._note_pending_upload(notifications, key, path)
                        uploaded += 1
                        self._record(state, "手动上传", file_name, True, "手动上传成功（忽略秒传限制）")
                    else:
                        failed += 1
                        self._record(state, "手动上传", file_name, False, "手动上传失败")
                    self._save_state(state)
                if not files_map:
                    pending.pop(key, None)
                if self._pending_stop.is_set():
                    break
            self._save_state(state)
            logger.info(f"115 网盘秒传助手 手动上传完成：成功 {uploaded} 个，失败 {failed} 个")
            self._send_notifications(notifications)
        except Exception as exc:  # noqa: BLE001 - 单次失败不影响后续调度
            logger.error(f"115 网盘秒传助手 手动上传失败：{exc}")
            self._record(state, "手动上传", "待重试队列", False, f"异常：{exc}")
            self._save_state(state)
        finally:
            self._pending_stop.clear()
            self._pending_running = False
            self._scanning = False
            self._scan_lock.release()

    def api_pending_upload(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：手动上传待重试队列中的文件，不受秒传限制。"""
        if not self.get_state():
            return {"success": False, "message": "插件未启用", "data": None}
        if self._pending_running or self._scanning:
            return {"success": False, "message": "当前已有任务在运行", "data": None}
        files = sum(len(v or {}) for v in (self._load_state().get("pending") or {}).values())
        if not files:
            return {"success": False, "message": "待重试队列为空", "data": None}
        self._pending_running = True
        self._pending_stop.clear()
        threading.Thread(target=self._run_pending_upload, args=("手动上传",), daemon=True).start()
        return {"success": True, "message": f"已开始上传 {files} 个待重试文件", "data": {"files": files}}

    def api_pending_stop(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：终止正在运行的手动上传。"""
        if not self._pending_running:
            return {"success": False, "message": "当前没有手动上传任务", "data": None}
        self._pending_stop.set()
        return {"success": True, "message": "已发送终止指令，当前文件完成后停止", "data": {"stopping": True}}

    def api_notify_test(self, payload: Optional[Dict[str, Any]] = Body(default=None)) -> Dict[str, Any]:
        """接口：发送一条模拟的通知，检查 MP 通知渠道与整理入库模板。"""
        if not self._cfg.get("notify"):
            detail = "插件通知开关未开启，已跳过发送"
            self._record_notify_test(False, detail)
            return {
                "success": False,
                "message": f"{detail}；请先在插件配置里开启「启用入库通知」",
                "data": None,
            }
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
            return {"success": False, "message": f"发送失败：{exc}", "data": None}
        hint = self._mp_notify_hint()
        message = "模拟通知已发送（场景：插件），文案与样式由 MoviePilot 整理入库模板生成"
        if hint:
            message = f"{message}；提醒：{hint}"
            logger.warning(f"115 网盘秒传助手 {hint}")
        self._record_notify_test(True, "已发送模拟通知")
        return {
            "success": True,
            "message": message,
            "data": {"tmdb_id": "535167", "type": "电影", "mp_notify_hint": hint},
        }

    def _record_notify_test(self, ok: bool, detail: str) -> None:
        """把模拟通知结果写入运行日志，便于在详情页确认点击已生效。"""
        try:
            state = self._load_state()
            self._record(state, "模拟通知", "测试", ok, detail)
            self._save_state(state)
        except Exception as exc:  # noqa: BLE001 - 记录失败不影响接口返回
            logger.debug(f"115 网盘秒传助手 记录模拟通知日志失败：{exc}")

    def _run_scan(self, trigger: str = "定时") -> None:
        """执行一次扫描与搬运，并保存运行状态。"""
        if not self.get_state():
            logger.info("115 网盘秒传助手 未启用，跳过扫描")
            return
        if not self._scan_lock.acquire(blocking=False):
            logger.info("115 网盘秒传助手 已有扫描在运行，跳过本次触发")
            return
        self._scanning = True
        started = self._now()
        state = self._load_state()
        stats: Dict[str, Any] = {"scanned": 0, "copied": 0, "failed": 0, "skipped": 0}
        try:
            root = Path(str(self._cfg.get("source_path") or "")).expanduser()
            if not root.is_dir():
                raise ValueError(f"源目录不存在：{root}")
            movies = self._discover_movies(root) if self._cfg.get("enable_movie") else []
            seasons = (
                self._discover_seasons(root)
                if (self._cfg.get("enable_tv_completed") or self._cfg.get("enable_tv_incomplete"))
                else []
            )
            self._prepare_baseline(state, movies, seasons)
            notifications: Dict[str, Dict[str, Any]] = {}
            for movie in movies:
                self._process_movie(state, stats, movie, notifications)
            for season in seasons:
                self._process_season(state, stats, season, notifications)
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
        finally:
            self._scanning = False
            self._scan_lock.release()

    def _prepare_baseline(
        self,
        state: Dict[str, Any],
        movies: List[Dict[str, Any]],
        seasons: List[Dict[str, Any]],
    ) -> None:
        """首次运行且未开启“上传已有内容”时记录源目录存量条目作为基线。"""
        if self._cfg.get("backfill") or state.get("baseline_ready"):
            return
        keys = [self._movie_key(item) for item in movies] + [self._season_key(item) for item in seasons]
        state["baseline"] = sorted(set(keys))
        state["baseline_ready"] = True
        self._record(
            state,
            "基线",
            "首次运行",
            True,
            f"记录 {len(keys)} 个源目录已有条目为基线；「首次运行上传已有内容」关闭时只处理之后新增的内容",
        )
        self._save_state(state)

    def _process_movie(
        self,
        state: Dict[str, Any],
        stats: Dict[str, Any],
        movie: Dict[str, Any],
        notifications: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        """处理单个电影目录：按文件记录已上传版本，多版本与新增版本都会补传。"""
        key = self._movie_key(movie)
        stats["scanned"] += 1
        if self._in_baseline(state, key):
            stats["skipped"] += 1
            return
        title = self._display_name(movie["name"])
        folder = Path(movie["path"])
        files = self._uploadable_files(folder)
        if not files:
            stats["skipped"] += 1
            return
        record = state["done"].get(key)
        if not isinstance(record, dict):
            record = {
                "time": self._now(),
                "type": "电影",
                "title": title,
                "target": str(self._cfg.get("target_path") or ""),
                "completed": False,
                "episodes": [],
                "files": [],
            }
        elif "files" not in record and record.get("completed"):
            # 兼容旧版已完成记录：将当前文件视为已上传，之后新增的版本仍能检测出来
            record["files"] = sorted(file.name for file in files)
        uploaded = self._record_files(record)
        missing = [file for file in files if file.name not in uploaded]
        state["done"][key] = record
        if not missing:
            stats["skipped"] += 1
            self._save_state(state)
            return
        target_dir = self._target_dir()
        if not target_dir:
            stats["failed"] += 1
            self._record(state, "电影", title, False, "无法获取目标目录")
            self._save_state(state)
            return
        ok_names, failed_names, held = self._upload_files(missing, target_dir, state, key)
        if ok_names and notifications is not None:
            uploaded_paths = [file for file in missing if file.name in set(ok_names)]
            self._record_uploads(
                notifications, "movie", movie["tmdb"], title, uploaded_paths,
            )
        if ok_names:
            uploaded.update(ok_names)
            self._set_record_files(record, uploaded)
            record["time"] = self._now()
        record["completed"] = set(file.name for file in files).issubset(uploaded)
        if held:
            stats["deferred"] = stats.get("deferred", 0) + len(held)
            self._record(
                state, "电影", title, True,
                f"暂缓 {len(held)} 个文件（非秒传，等待下次重试）：{', '.join(held[:3])}",
            )
        elif ok_names and not failed_names:
            stats["copied"] += 1
            self._record(state, "电影", title, True, f"已上传 {len(ok_names)} 个文件到目标网盘目录")
        if failed_names:
            stats["failed"] += 1
            self._record(state, "电影", title, False, f"{len(failed_names)} 个文件上传失败")
        self._save_state(state)

    def _process_season(
        self,
        state: Dict[str, Any],
        stats: Dict[str, Any],
        season: Dict[str, Any],
        notifications: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        """按完结状态处理单季电视剧，支持同一集多版本与后续新增版本。"""
        key = self._season_key(season)
        title = f"{self._display_name(season['series_name'])} S{season['season']:02d}"
        stats["scanned"] += 1
        if self._in_baseline(state, key):
            stats["skipped"] += 1
            return
        folder = Path(season["path"])
        local_episodes: Dict[int, List[Path]] = season["episodes"]
        local_numbers = set(local_episodes)
        record = state["done"].get(key)
        if not isinstance(record, dict):
            record = {
                "time": self._now(),
                "type": "电视剧",
                "title": title,
                "target": str(self._cfg.get("target_path") or ""),
                "completed": False,
                "episodes": [],
                "files": [],
            }
        elif "files" not in record:
            record["files"] = sorted(self._legacy_season_files(record, folder, local_episodes))
        state["done"][key] = record
        uploaded = self._record_files(record)

        # 已完成季：不再查 TMDB，只补传后续新增的文件（例如新加入的版本）
        if record.get("completed"):
            if not self._cfg.get("enable_tv_completed"):
                stats["skipped"] += 1
                return
            missing = [file for file in self._uploadable_files(folder) if file.name not in uploaded]
            if not missing:
                stats["skipped"] += 1
                return
            self._upload_season_files(
                state, stats, key, title, season, record, missing, uploaded, True, notifications,
            )
            self._save_state(state)
            return

        status = self._season_status(season["tmdb"], season["season"])
        if status is None:
            stats["failed"] += 1
            self._record(state, "电视剧", title, False, "读取 TMDB 季信息失败，稍后重试")
            self._save_state(state)
            return
        complete = bool(status["complete"]) and status["total"] > 0 and len(local_numbers) >= status["total"]
        if complete:
            if not self._cfg.get("enable_tv_completed"):
                stats["skipped"] += 1
                return
            files = self._uploadable_files(folder)
            missing = [file for file in files if file.name not in uploaded]
            if not missing:
                self._finish_season(state, key, title, local_numbers)
                stats["skipped"] += 1
                self._save_state(state)
                return
            self._upload_season_files(
                state, stats, key, title, season, record, missing, uploaded, True, notifications,
            )
            self._save_state(state)
            return
        if not self._cfg.get("enable_tv_incomplete"):
            stats["skipped"] += 1
            return
        files = [path for paths in local_episodes.values() for path in paths]
        missing = [file for file in files if file.name not in uploaded]
        self._sync_season_episodes(record, local_episodes, uploaded)
        if not missing:
            stats["skipped"] += 1
            self._save_state(state)
            return
        self._upload_season_files(
            state, stats, key, title, season, record, missing, uploaded, False, notifications,
        )
        self._sync_season_episodes(record, local_episodes, uploaded)
        self._save_state(state)

    def _upload_season_files(
        self,
        state: Dict[str, Any],
        stats: Dict[str, Any],
        key: str,
        title: str,
        season: Dict[str, Any],
        record: Dict[str, Any],
        files: List[Path],
        uploaded: set,
        complete_season: bool,
        notifications: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        """上传季目录中缺失的文件，并更新文件级记录与完结状态。"""
        target_dir = self._target_dir()
        if not target_dir:
            stats["failed"] += 1
            self._record(state, "电视剧", title, False, "无法获取目标目录")
            return
        ok_names, failed_names, held = self._upload_files(files, target_dir, state, key)
        if ok_names and notifications is not None:
            uploaded_paths = [file for file in files if file.name in set(ok_names)]
            self._record_uploads(
                notifications,
                "tv",
                season["tmdb"],
                self._display_name(season["series_name"]),
                uploaded_paths,
                seasons={int(season["season"]): self._uploaded_episode_numbers(season, ok_names)},
            )
        if ok_names:
            uploaded.update(ok_names)
            self._set_record_files(record, uploaded)
            record["time"] = self._now()
        if complete_season:
            all_files = self._uploadable_files(Path(season["path"]))
            if all(file.name in uploaded for file in all_files):
                self._finish_season(state, key, title, set(season["episodes"]))
        else:
            self._sync_season_episodes(record, season["episodes"], uploaded)
        if held:
            stats["deferred"] = stats.get("deferred", 0) + len(held)
            self._record(
                state, "电视剧", title, True,
                f"暂缓 {len(held)} 个文件（非秒传，等待下次重试）：{', '.join(held[:3])}",
            )
        elif ok_names and not failed_names:
            stats["copied"] += 1
            self._record(state, "电视剧", title, True, f"已上传 {len(ok_names)} 个文件")
        if failed_names:
            stats["failed"] += 1
            self._record(state, "电视剧", title, False, f"{len(failed_names)} 个文件上传失败")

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

    def _finish_season(self, state: Dict[str, Any], key: str, title: str, numbers: set) -> None:
        """把整季标记为已搬运完成。"""
        record = state["done"].get(key) or {}
        record.update(
            {
                "time": self._now(),
                "type": "电视剧",
                "title": title,
                "target": str(self._cfg.get("target_path") or ""),
                "completed": True,
                "episodes": sorted(numbers),
            }
        )
        state["done"][key] = record

    def _copy(
        self,
        path: Path,
        media_type: MediaType,
        tmdb_id: str,
        season: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """调用宿主整理链把一个文件或目录复制到目标网盘目录。"""
        try:
            item = StorageChain().get_file_item(storage="local", path=path)
        except Exception as exc:  # noqa: BLE001 - 读取源文件项失败
            return False, f"读取源文件项失败：{exc}"
        if not item:
            return False, "未能读取源文件项"
        target_storage = str(self._cfg.get("target_storage") or "")
        try:
            target_storage = StorageHelper().get_storage_id(target_storage)
        except Exception as exc:  # noqa: BLE001 - 别名解析失败时保留原值
            logger.debug(f"115 网盘秒传助手 目标存储标识解析失败，保留原值：{exc}")
        try:
            ok, message = TransferChain().manual_transfer(
                fileitem=item,
                target_storage=target_storage,
                target_path=Path(str(self._cfg.get("target_path") or "")),
                transfer_type="copy",
                media_source=MediaSource.TMDB,
                media_id=str(tmdb_id),
                mtype=media_type,
                season=season,
                force=False,
                background=False,
                scrape=False,
            )
        except Exception as exc:  # noqa: BLE001 - 整理链异常转为单条失败
            return False, f"整理链异常：{exc}"
        return bool(ok), str(message or "")

    # ====================== 目标与秒传 ======================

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

    def _rapid_pan(self) -> Optional[Any]:
        """按目标存储实例取得支持秒传预检的 115 客户端，其他存储返回 None。"""
        storage_id = self._target_storage_id()
        if not storage_id:
            return None
        try:
            conf = StorageHelper().get_storage(storage_id)
        except Exception as exc:  # noqa: BLE001 - 配置读取失败按不可用处理
            logger.debug(f"115 网盘秒传助手 读取目标存储配置失败：{exc}")
            return None
        if not conf or (conf.type or "").lower() != U115_STORAGE_TYPE:
            return None
        try:
            from app.modules.filemanager.storages.u115 import U115Pan

            return U115Pan(storage_id)
        except Exception as exc:  # noqa: BLE001 - 模块不可用时自动降级
            logger.debug(f"115 网盘秒传助手 加载 115 上传模块失败，跳过预检：{exc}")
            return None

    def _rapid_status(self, path: Path, target_dir: Optional[Any] = None) -> Dict[str, Any]:
        """
        只调用 115 上传初始化接口判断文件能否秒传，不产生任何上传数据。

        :param path: 待检查的本地文件
        :param target_dir: 已取得的目标目录项；为空时按配置查询
        :return: {"state": hit/miss/off/unavailable/unknown, "reason": ...}
        """
        if not self._cfg.get("rapid_check"):
            return {"state": "off", "reason": "未启用秒传预检"}
        pan = self._rapid_pan()
        if pan is None:
            return {"state": "unavailable", "reason": "目标存储不支持秒传预检"}
        try:
            size = path.stat().st_size
            folder = target_dir or self._target_dir()
            if not folder or not folder.fileid:
                return {"state": "unknown", "reason": "无法获取目标目录标识"}
            file_sha1, file_preid = pan._calc_upload_sha1(path)
            resp = pan._request_api(
                "POST",
                "/open/upload/init",
                data={
                    "file_name": path.name,
                    "file_size": size,
                    "target": f"U_1_{folder.fileid}",
                    "fileid": file_sha1,
                    "preid": file_preid,
                },
            )
        except Exception as exc:  # noqa: BLE001 - 预检失败不影响后续流程
            return {"state": "unknown", "reason": f"预检异常：{exc}"}
        if not isinstance(resp, dict) or not resp.get("state"):
            return {"state": "unknown", "reason": "上传初始化接口无有效响应"}
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        if data.get("status") == 2:
            return {"state": "hit", "reason": "", "size": size}
        return {"state": "miss", "reason": "", "size": size}

    # ====================== 逐文件上传 ======================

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

    def _upload_files(
        self,
        files: Sequence[Path],
        target_dir: Any,
        state: Dict[str, Any],
        key: str,
        manual: bool = False,
    ) -> Tuple[List[str], List[str], List[str]]:
        """
        按秒传策略逐文件上传。

        - 预检命中：直接上传（115 内部走秒传）
        - 预检未命中且 rapid_mode=hold：不上传，记入待重试队列
        - 未勾选秒传预检 / 预检无结论：直接上传
        - manual=True：跳过秒传预检直接上传，且可被「终止上传」按钮中断

        :param files: 待上传文件
        :param target_dir: 目标目录项
        :param state: 插件状态（用于累计 pending 队列）
        :param key: 条目去重键
        :param manual: 是否为手动触发（不受秒传限制）
        :return: (成功文件名列表, 失败文件名列表, 被暂缓的文件名列表)
        """
        rapid_on = bool(self._cfg.get("rapid_check")) and not manual
        hold = (not manual) and str(self._cfg.get("rapid_mode") or "") == "hold"
        pending = state.setdefault("pending", {}).setdefault(key, {})
        ok_names: List[str] = []
        failed_names: List[str] = []
        held: List[str] = []
        for file in files:
            if manual and self._pending_stop.is_set():
                logger.info("115 网盘秒传助手 手动上传已被终止，停止处理后续文件")
                break
            state_name = "upload"
            if rapid_on:
                verdict = self._rapid_status(file, target_dir)
                state_name = str(verdict.get("state") or "unknown")
                if state_name == "miss" and hold:
                    pending[file.name] = {"time": self._now(), "size": file.stat().st_size}
                    held.append(file.name)
                    continue
                if state_name in ("off", "unavailable", "unknown"):
                    logger.debug(
                        f"115 网盘秒传助手 {file.name} 秒传预检无结论：{verdict.get('reason')}，直接上传"
                    )
            if self._upload_file(file, target_dir):
                ok_names.append(file.name)
                pending.pop(file.name, None)
            else:
                failed_names.append(file.name)
        if not pending and key in state.get("pending", {}):
            state["pending"].pop(key, None)
        return ok_names, failed_names, held

    def _season_status(self, tmdb_id: str, season_number: int) -> Optional[Dict[str, Any]]:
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
        if api_key:
            detail = self._fetch_tmdb_season(tmdb_id, season_number, api_key)
            if isinstance(detail, dict):
                return detail
            logger.warning(
                f"115 网盘秒传助手 使用自定义 TMDB API Key 查询 {tmdb_id} S{season_number} 失败，回退宿主 TMDB 查询"
            )
        try:
            return self.chain.tmdb_info(int(tmdb_id), MediaType.TV, season_number) or {}
        except Exception as exc:  # noqa: BLE001 - 外部查询失败按未知处理
            logger.warning(f"115 网盘秒传助手 查询 TMDB {tmdb_id} S{season_number} 失败：{exc}")
            return None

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
        return key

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

    def _mark_file_uploaded(self, state: Dict[str, Any], key: str, file_name: str) -> None:
        """把待重试补传成功的文件记入对应条目记录。"""
        record = (state.get("done") or {}).get(key)
        if not isinstance(record, dict):
            return
        uploaded = self._record_files(record)
        uploaded.add(str(file_name))
        self._set_record_files(record, uploaded)
        record["time"] = self._now()

    def _in_baseline(self, state: Dict[str, Any], key: str) -> bool:
        """判断条目是否属于“首次运行不上传已有内容”时记录的源目录基线。"""
        if self._cfg.get("backfill"):
            return False
        return key in set(state.get("baseline") or [])

    def _load_state(self) -> Dict[str, Any]:
        """读取插件运行状态并补齐缺失字段。"""
        state = self.get_data("state") or {}
        if not isinstance(state, dict):
            state = {}
        state.setdefault("baseline_ready", False)
        state.setdefault("baseline", [])
        state.setdefault("done", {})
        state.setdefault("pending", {})
        state.setdefault("log", [])
        state.setdefault("last_run", {})
        return state

    def _save_state(self, state: Dict[str, Any]) -> None:
        """保存插件运行状态。"""
        try:
            self.save_data("state", state)
        except Exception as exc:  # noqa: BLE001 - 状态写入失败只记录
            logger.warning(f"115 网盘秒传助手 保存状态失败：{exc}")

    def _record(
        self,
        state: Dict[str, Any],
        kind: str,
        name: str,
        ok: bool,
        detail: str,
    ) -> None:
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

    def _record_uploads(
        self,
        notifications: Dict[str, Dict[str, Any]],
        kind: str,
        tmdb_id: str,
        title: str,
        files: Sequence[Path],
        seasons: Optional[Dict[int, Iterable[int]]] = None,
    ) -> None:
        """把本次成功上传的文件按 TMDB ID 累积，供扫描结束后逐条发送通知。"""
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

    def _note_pending_upload(
        self,
        notifications: Dict[str, Dict[str, Any]],
        key: str,
        path: Path,
    ) -> None:
        """把手动补传成功的待重试文件折算到所属 TMDB 条目。"""
        parts = key.split(":", 2)
        if len(parts) < 3:
            return
        kind, tmdb_id, rest = parts[0], parts[1], parts[2]
        if kind == "movie":
            self._record_uploads(
                notifications, "movie", tmdb_id, self._display_name(rest), [path],
            )
            return
        season_number: Optional[int] = None
        if rest.upper().startswith("S") and rest[1:].isdigit():
            season_number = int(rest[1:])
        number = self._episode_number(path.name)
        seasons = {season_number: [number]} if (season_number is not None and number) else None
        self._record_uploads(
            notifications, "tv", tmdb_id, f"TMDB {tmdb_id}", [path], seasons=seasons,
        )

    def _uploaded_episode_numbers(self, season: Dict[str, Any], ok_names: Sequence[str]) -> List[int]:
        """从本季成功上传的文件名反推集号，用于通知里的季集展示。"""
        names = set(ok_names)
        numbers = {
            int(number)
            for number, paths in (season.get("episodes") or {}).items()
            if paths and any(path.name in names for path in paths)
        }
        return sorted(numbers)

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

    # ====================== 界面 ======================

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置表单与默认配置。"""

        def field(kind: str, key: str, label: str, **props: Any) -> Dict[str, Any]:
            """生成一个绑定配置字段的表单控件。"""
            return {"component": kind, "props": dict(model=key, label=label, **props)}

        def row(*cols: Dict[str, Any]) -> Dict[str, Any]:
            """把若干控件平分到一行。"""
            width = max(1, 12 // max(1, len(cols)))
            return {
                "component": "VRow",
                "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": width}, "content": [col]}
                    for col in cols
                ],
            }

        content = [
            row(
                field("VSwitch", "enabled", "启用插件", color="primary"),
                field("VSwitch", "run_now", "立即运行一次", color="primary"),
                field("VSwitch", "notify", "启用入库通知（本插件独立开关）", color="primary"),
            ),
            {
                "component": "VAlert",
                "props": {"type": "warning", "variant": "tonal"},
                "text": (
                    "入库通知说明：关闭「启用入库通知」后，本插件不会发送任何通知（包括详情页的「发送模拟通知」）；"
                    "开启后请到 MoviePilot「设置 → 通知」启用渠道的通知功能，并为渠道勾选「插件」场景"
                    "（或添加匹配「插件」场景的通知规则）。该场景独立于 MP 的「整理入库」开关，关闭整理入库通知不影响本插件。"
                    "通知的标题、正文与富文本样式仍套用 MoviePilot 的「整理入库」通知模板（可在 MP 通知模板中自定义），"
                    "插件只提供媒体、封面海报、文件数与大小、季集文本等信息。"
                ),
            },
            row(
                field("VTextField", "source_path", "源目录（本地媒体库根目录，内含 电影/电视剧）"),
                field("VTextField", "target_storage", "目标存储（如 u115）"),
                field("VTextField", "target_path", "目标目录（如 /CMS/待整理/）"),
            ),
            row(
                field("VSwitch", "enable_movie", "搬运电影", color="primary"),
                field("VSwitch", "enable_tv_completed", "搬运已完结季", color="primary"),
                field("VSwitch", "enable_tv_incomplete", "搬运未完结季（按现有集数增量）", color="primary"),
            ),
            row(
                field("VSwitch", "backfill", "首次运行上传源目录已有内容", color="primary"),
            ),
            row(
                field("VSwitch", "run_pending_now", "立即上传待重试文件（忽略秒传限制）", color="primary"),
            ),
            row(
                field("VSwitch", "rapid_check", "上传前预检是否可秒传（115）", color="primary"),
                field(
                    "VSelect", "rapid_mode", "非秒传时",
                    items=[
                        {"title": "照常上传", "value": "upload"},
                        {"title": "暂不上传，定期重试", "value": "hold"},
                    ],
                    **{"item-title": "title", "item-value": "value"},
                ),
                field(
                    "VTextField", "rapid_retry_cron",
                    "秒传重试 Cron（暂缓时生效，默认 */10 * * * *，即每 10 分钟重试一次）",
                ),
            ),
            row(
                field(
                    "VTextField", "block_exts",
                    "禁传后缀（逗号分隔，命中即不上传；清空表示全部上传）",
                ),
            ),
            row(
                field(
                    "VTextField", "tmdb_api_key",
                    "TMDB API Key（可选，留空使用 MoviePilot 全局 TMDB 配置）",
                ),
            ),
            {
                "component": "VTextarea",
                "props": {
                    "model": "schedules",
                    "label": "触发时间（每行一条 Cron：分 时 日 月 周，可用 # 写说明）",
                    "rows": 5,
                    "placeholder": "0 3 * * * # 每天凌晨 3 点\n30 2,21 * * * # 每天 02:30 和 21:30",
                },
            },
            {
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal"},
                "text": (
                    "Cron 五段依次是「分 时 日 月 周」。周按宿主调度器语义：0=周一，6=周日，也可直接写 mon/tue/wed/thu/fri/sat/sun。"
                    "常用写法：0 3 * * *（每天 03:00）；30 2,21 * * *（每天 02:30 与 21:30）；"
                    "0 4 * * 5（每周六 04:00）；0 */6 * * *（每 6 小时一次）。"
                    "保存后插件详情页会显示每条表达式解析出的接下来 3 次实际触发时间，配置错误会直接标红提示。"
                    "未完结季勾选后会按现有集数逐集搬运，后续新增集数再增量补搬；不勾选则不搬运未完结季。"
                    "「首次运行上传源目录已有内容」：关闭（默认）时，启用后的第一次扫描只把源目录当时已有的电影/剧集目录记作基线、不上传，之后只处理新增条目；"
                    "开启时第一次扫描会把源目录当时已有的内容按上面的勾选规则上传到目标网盘。"
                    "禁传后缀决定哪些格式不参与上传，默认 jpg/jpeg/png/nfo/webp，改写或清空即可调整，"
                    "其余文件（视频、字幕等）都会上传。"
                    "秒传预检会先算出文件 SHA1 并调用 115 上传初始化接口，只判断能否秒传、不产生上传数据；"
                    "选择「暂不上传，定期重试」后，非秒传文件会进入待重试队列，按秒传重试 Cron 周期性复查，一旦可秒传就自动补传；"
                    "秒传重试 Cron 默认 */10 * * * *，即每 10 分钟重试一次（仅在「暂不上传，定期重试」时生效；"
                    "注意五段 Cron 的分钟段在前，*/10 * * * * 才是每 10 分钟）。"
                    "TMDB API Key 留空时沿用 MoviePilot 全局 TMDB 配置；填写后查询剧集季信息（判断是否完结）会改用这把 Key 直连 TMDB，"
                    "可解决全局 Key 访问受限或额度不足的问题。"
                ),
            },
        ]
        return [{"component": "VForm", "content": content}], dict(self.defaults)

    @staticmethod
    def _table(headers: List[str], rows: List[List[str]]) -> Dict[str, Any]:
        """生成宿主可渲染的只读表格组件。"""
        head = {
            "component": "thead",
            "content": [
                {
                    "component": "tr",
                    "content": [{"component": "th", "text": header} for header in headers],
                }
            ],
        }
        body_rows = [
            {
                "component": "tr",
                "content": [{"component": "td", "text": str(cell)} for cell in row],
            }
            for row in rows
        ]
        return {
            "component": "VTable",
            "props": {"density": "compact", "hover": True},
            "content": [head, {"component": "tbody", "content": body_rows}],
        }

    def get_page(self) -> Optional[List[dict]]:
        """构建插件详情页：状态摘要、三个操作按钮、待重试队列、运行日志与调度预览。"""
        entries = self._schedule_entries()
        schedule_rows: List[List[str]] = []
        for entry in entries:
            if entry["error"]:
                runs = f"✗ {entry['error']}"
            else:
                runs = " / ".join(self._next_runs(entry["trigger"]))
            schedule_rows.append([entry["expr"], entry["label"] or "-", runs])
        if not schedule_rows:
            schedule_rows = [["-", "-", "尚未配置触发时间"]]
        state = self._load_state()
        last_run = state.get("last_run") or {}
        status_text = "已启用" if self.get_state() else "未启用"
        pending = state.get("pending") or {}
        pending_files = sum(len(files or {}) for files in pending.values())
        rapid_text = "开启" if self._cfg.get("rapid_check") else "关闭"
        hold_text = "非秒传时暂缓并定期重试" if str(self._cfg.get("rapid_mode") or "") == "hold" else "非秒传时照常上传"
        summary = (
            f"状态：{status_text}｜已搬运 {len(state.get('done') or {})} 项｜待重试 {pending_files} 个文件｜"
            f"秒传预检：{rapid_text}（{hold_text}，重试 Cron：{self._cfg.get('rapid_retry_cron') or '-'}）｜"
            f"上次运行：{last_run.get('time') or '暂无'}（{last_run.get('trigger') or '-'}）"
        )
        if last_run.get("error"):
            summary += f"｜上次错误：{last_run['error']}"
        log_rows: List[List[str]] = []
        log_all = state.get("log") or []
        for item in log_all[:DISPLAY_LOG_ROWS]:
            count = int(item.get("count") or 1)
            detail = str(item.get("detail") or "")
            if count > 1:
                detail = f"{detail}（×{count}）"
            log_rows.append(
                [
                    str(item.get("time") or "-"),
                    str(item.get("kind") or "-"),
                    str(item.get("name") or "-"),
                    "成功" if item.get("ok") else "失败",
                    detail,
                ]
            )
        if not log_rows:
            log_rows = [["-", "-", "-", "-", "暂无运行记录"]]
        pending_groups = list((state.get("pending") or {}).items())
        pending_rows: List[List[str]] = []
        for key, files in pending_groups[:DISPLAY_PENDING_ITEMS]:
            files = files or {}
            names = list(files.keys())
            latest = max((str((info or {}).get("time") or "") for info in files.values()), default="")
            shown = "、".join(names[:3])
            if len(names) > 3:
                shown += f" 等 {len(names)} 个"
            pending_rows.append([self._display_key(key), str(len(names)), latest or "-", shown or "-"])
        if not pending_rows:
            pending_rows = [["-", "-", "-", "暂无待重试文件"]]
        scope_note = (
            f"待重试 {len(pending_groups)} 个条目 / {pending_files} 个文件"
            f"（此处按条目聚合最多显示 {DISPLAY_PENDING_ITEMS} 项）；"
            f"运行日志共 {len(log_all)} 条（最多保留 {LOG_LIMIT} 条，这里显示最近 {DISPLAY_LOG_ROWS} 条）。"
        )
        notify_alerts: List[Dict[str, Any]] = []
        if self._cfg.get("notify"):
            notify_hint = self._mp_notify_hint()
            if notify_hint:
                notify_alerts.append({
                    "component": "VAlert",
                    "props": {"type": "warning", "variant": "tonal"},
                    "text": f"插件通知提醒：{notify_hint}",
                })
        actions = {
            "component": "VRow",
            "content": [
                {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 4},
                    "content": [
                        {
                            "component": "VBtn",
                            "props": {
                                "color": "primary",
                                "variant": "tonal",
                                "block": True,
                                "prepend-icon": "mdi-cloud-upload",
                            },
                            "text": "手动上传待重试文件（忽略秒传限制）",
                            "events": self._api_event("pending/upload"),
                        }
                    ],
                },
                {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 4},
                    "content": [
                        {
                            "component": "VBtn",
                            "props": {
                                "color": "error",
                                "variant": "tonal",
                                "block": True,
                                "prepend-icon": "mdi-stop-circle-outline",
                            },
                            "text": "终止手动上传",
                            "events": self._api_event("pending/stop"),
                        }
                    ],
                },
                {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 4},
                    "content": [
                        {
                            "component": "VBtn",
                            "props": {
                                "color": "info",
                                "variant": "tonal",
                                "block": True,
                                "prepend-icon": "mdi-bell-ring-outline",
                            },
                            "text": "发送模拟通知",
                            "events": self._api_event("notify/test"),
                        }
                    ],
                },
            ],
        }
        return [
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal"}, "text": summary},
            actions,
            *notify_alerts,
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal"}, "text": scope_note},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    self._table(["条目", "待重试数", "最近暂缓时间", "文件"], pending_rows),
                ]}
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    self._table(["时间", "类型", "名称", "结果", "说明"], log_rows),
                ]}
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    self._table(["Cron 表达式", "说明", "接下来 3 次触发时间"], schedule_rows),
                ]}
            ]},
        ]

    def _api_event(self, endpoint: str) -> Dict[str, Any]:
        """
        生成宿主页面渲染器支持的按钮点击事件。

        当前 MoviePilot 前端只识别 click 里的 api / method / params，
        并据此调用 plugin/<插件ID>/<接口>，其它写法会被忽略或报「无效响应」。

        :param endpoint: 插件接口相对路径，例如 notify/test
        :return: Vuetify 按钮的 events 配置
        """
        return {
            "click": {
                "api": f"plugin/{self.__class__.__name__}/{endpoint}",
                "method": "post",
                "params": {},
            }
        }
