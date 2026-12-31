"""MoviePilot V3 local theme linker."""
from threading import Lock
from datetime import datetime
from apscheduler.triggers.cron import CronTrigger
from app.sdk.plugin import _PluginBase
from app.sdk.logging import logger
from app.sdk.events import eventmanager
from app.schemas.types import EventType
from .scan import scan, SOURCE, LIBRARY

try:
    from app.sdk import scheduler
except ImportError:
    scheduler = None


def on_transfer(func):
    event = getattr(EventType, "TransferComplete", None)
    return eventmanager.register(event)(func) if event is not None else func


DEFAULTS = dict(enabled=False, preview=True, timed=True, transfer=True,
                cron="*/30 * * * *", series=True, movies=False,
                source=SOURCE, library=LIBRARY, movie_source="",
                movie_library="")


class ThemeLink(_PluginBase):
    """在整理完成后检查本地影视主题曲。"""
    plugin_name = "影视主题曲硬链接"
    plugin_desc = "按视频硬链接匹配电影和剧集，补齐 theme.mp3，已有跳过。"
    plugin_version = "1.1.1"
    plugin_icon = "Moviepilot_A.png"
    plugin_author = "Yulin0310"
    author_url = "https://github.com/Yulin0310"
    plugin_config_prefix = "themelink_"
    plugin_order = 50
    auth_level = 1
    _enabled = False
    _status = "等待首次扫描"
    _generation = 0

    def init_plugin(self, config=None):
        self.stop_service()
        cfg = config or {}
        self._lock = getattr(self, "_lock", Lock())
        self._cfg = {**DEFAULTS, **cfg}
        self._trigger = None
        self._error = ""
        if self._cfg["timed"]:
            try:
                self._trigger = CronTrigger.from_crontab(str(self._cfg["cron"]).strip())
            except (ValueError, TypeError) as exc:
                self._error = f"定时扫描未启动，请检查 Cron 表达式。{exc}"
                logger.warning(self._error)
        self._enabled = cfg.get("enabled") is True
        if self._enabled and not self._error and (self._cfg["transfer"] or "movies" not in cfg):
            self._schedule()

    def _schedule(self):
        add = getattr(scheduler, "add_plugin_once_job", None)
        if not add or add(type(self).__name__, "scan", self.refresh,
                          self.plugin_name, delay_seconds=20) is False:
            self._status = "等待定时扫描"

    @on_transfer
    def transferred(self, event=None):
        if self._enabled and self._cfg["transfer"]:
            self._schedule()

    def refresh(self):
        if not self._enabled or not self._lock.acquire(False):
            return
        generation = self._generation
        try:
            self._status = "正在扫描"
            cfg = self._cfg
            rows = []
            for label, flag, prefix, movie in [("剧集", "series", "", False), ("电影", "movies", "movie_", True)]:
                if not cfg[flag] or generation != self._generation:
                    continue
                try:
                    result = scan(cfg[prefix+"source"], cfg[prefix+"library"],
                                  cfg["preview"] is not False, report=logger.info,
                                  stopped=lambda: generation != self._generation, movie=movie)
                    rows.append(label + " " + " · ".join(f"{k} {v}" for k,v in result.items()))
                except (OSError, ValueError, TypeError) as exc:
                    rows.append(f"{label} 扫描中止 {exc}")
                    logger.warning(rows[-1])
            self._status = datetime.now().strftime("%m-%d %H:%M ") + (" ｜ ".join(rows) or "未选择媒体类型")
            logger.info(f"主题曲 {self._status}")
        except Exception as error:
            self._status = f"扫描中止 {error}"
            logger.warning(self._status)
        finally:
            self._lock.release()

    def get_service(self):
        return [{"id": type(self).__name__ + ".Scan", "name": self.plugin_name,
                 "trigger": self._trigger,
                 "func": self.refresh, "kwargs": {}}] if self._enabled and self._trigger else []

    def stop_service(self):
        self._generation += 1
        remove = getattr(scheduler, "remove_plugin_once_job", None)
        active, self._enabled = self._enabled, False
        if active and remove:
            remove(type(self).__name__, "scan")

    def get_state(self):
        return self._enabled

    @staticmethod
    def get_command():
        return []

    def get_api(self):
        return []

    def get_form(self):
        def field(key, label, width=6, **props):
            component = "VSwitch" if isinstance(DEFAULTS[key], bool) else "VTextField"
            return {"component":"VCol", "props":{"cols":12, "md":width, "class":"py-3"},
                    "content":[{"component":component, "props":{"model":key, "label":label,
                    "hide-details":"auto", "color":"primary", **props}}]}

        def row(*cols):
            return {"component":"VRow", "props":{"class":"my-0"}, "content":list(cols)}

        def section(key, title, prefix):
            return row(field(key,title,12), field(prefix+"source",title+"下载目录"),
                       field(prefix+"library", title+"媒体库目录"))

        return [{"component":"VForm","content":[
            row(field("enabled","启用插件"),field("preview","仅预览，不创建链接")),
            {"component":"VDivider","props":{"class":"my-2"}},
            row(field("timed","定时扫描"),field("transfer","入库后扫描（启用或保存时也扫描）")),
            row(field("cron","扫描时间 · Cron（分 时 日 月 星期）",12,
                      hint="每 30 分钟填 */30 * * * *，每天凌晨 3 点填 0 3 * * *。按容器时间执行。",
                      **{"persistent-hint":True,"hide-details":False})),
            {"component":"VDivider","props":{"class":"my-3"}},
            section("series","剧集",""),
            {"component":"VDivider","props":{"class":"my-3"}},
            section("movies","电影","movie_")
        ]}], DEFAULTS.copy()

    def get_page(self):
        return [{"component":"VAlert","props":{"type":"warning" if self._error else "info",
                "text":self._error or self._status}}]
