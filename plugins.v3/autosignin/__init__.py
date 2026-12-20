import re
import traceback
from datetime import datetime, timedelta
from multiprocessing.dummy import Pool as ThreadPool
from multiprocessing.pool import ThreadPool
from typing import Any, List, Dict, Tuple, Optional
from urllib.parse import urljoin

import pytz
from app import schemas
from app.sdk.config import settings
from app.sdk.events import eventmanager, Event
from app.db.oper.site import SiteOper
from app.adapters.network.browser import PlaywrightHelper
from app.foundation.reflection import ModuleHelper
from app.sdk.network import SitesHelper
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.plugins.autosignin.notification import (
    build_notification_content,
    build_notification_types,
    build_template_vars,
)
from app.plugins.autosignin.result import (SiteResult, has_login_evidence, has_login_form, has_signin_evidence,
                                          is_challenge_page, merge_failure_messages)
from app.schemas.types import EventType, MessageType
from app.sdk.network import RequestUtils
from app.sdk.utilities import StringUtils
from app.sdk.utilities import TimerUtils
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from ruamel.yaml import CommentedMap


class AutoSignIn(_PluginBase):
    """
    按配置执行站点签到和模拟登录，并记录结果与发送通知。
    """

    # 插件名称
    plugin_name = "站点自动签到"
    # 插件描述
    plugin_desc = "自动模拟登录、签到站点。"
    # 插件图标
    plugin_icon = "signin.png"
    # 插件版本
    plugin_version = "3.0.21"
    # 插件作者
    plugin_author = "thsrite"
    # 作者主页
    author_url = "https://github.com/thsrite"
    # 插件配置项ID前缀
    plugin_config_prefix = "autosignin_"
    # 加载顺序
    plugin_order = 0
    # 可使用的用户级别
    auth_level = 2

    # 持久化全选标记，执行时展开，自动包含后续新增站点。
    _ALL_SITES = "all"
    # 含当天的历史保留天数，与详情页读取范围保持一致。
    _HISTORY_DAYS = 14
    # 保存空周期下当天的随机时间，重载插件时复用同一组时间。
    _RANDOM_SCHEDULE_KEY = "random_schedule"
    # 空周期默认随机计划的时间窗口和执行次数。
    _RANDOM_EXECUTIONS = 2
    _RANDOM_BEGIN_HOUR = 9
    _RANDOM_END_HOUR = 23

    # 定时器
    _scheduler: Optional[BackgroundScheduler] = None
    # 加载的模块
    _site_schema: list = []

    # 配置属性
    _enabled: bool = False
    _cron: str = ""
    _onlyonce: bool = False
    _notify: bool = False
    _rich_notify: bool = True
    _queue_cnt: int = 5
    _sign_sites: list = []
    _login_sites: list = []
    _retry_keyword = None
    _clean: bool = False
    _start_time: int = None
    _end_time: int = None
    _auto_cf: int = 0

    def init_plugin(self, config: dict = None):
        """加载配置并保留动态全选标记，注册需要立即执行的任务。"""

        # 停止现有任务
        self.stop_service()
        self._rich_notify = (config or {}).get("rich_notify", True)

        # 配置
        if config:
            self._enabled = config.get("enabled")
            self._cron = config.get("cron")
            self._onlyonce = config.get("onlyonce")
            self._notify = config.get("notify")
            self._queue_cnt = config.get("queue_cnt") or 5
            self._sign_sites = config.get("sign_sites") or []
            self._login_sites = config.get("login_sites") or []
            self._retry_keyword = config.get("retry_keyword")
            self._auto_cf = config.get("auto_cf")
            self._clean = config.get("clean")

            # 过滤掉已删除的站点
            all_sites = [site.id for site in SiteOper().list_order_by_pri()] + [site.get("id") for site in
                                                                                self.__custom_sites()]
            self._sign_sites = ([self._ALL_SITES] if self._ALL_SITES in self._sign_sites else
                                [site_id for site_id in all_sites if site_id in self._sign_sites])
            self._login_sites = ([self._ALL_SITES] if self._ALL_SITES in self._login_sites else
                                [site_id for site_id in all_sites if site_id in self._login_sites])
            # 保存配置
            self.__update_config()

        # 加载模块
        if self._enabled or self._onlyonce:

            self._site_schema = ModuleHelper.load('app.plugins.autosignin.sites',
                                                  filter_func=lambda _, obj: hasattr(obj, 'match'))

            # 立即运行一次
            if self._onlyonce:
                # 定时服务
                self._scheduler = BackgroundScheduler(timezone=settings.TZ)
                logger.info("站点自动签到服务启动，立即运行一次")
                self._scheduler.add_job(func=self.sign_in, trigger='date',
                                        run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3),
                                        name="站点自动签到")

                # 关闭一次性开关
                self._onlyonce = False
                # 保存配置
                self.__update_config()

                # 启动任务
                if self._scheduler.get_jobs():
                    self._scheduler.print_jobs()
                    self._scheduler.start()

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return self._enabled

    def __update_config(self):
        """保存原始站点选择，避免全选退化为固定站点列表。"""
        # 保存配置
        self.update_config(
            {
                "enabled": self._enabled,
                "notify": self._notify,
                "rich_notify": self._rich_notify,
                "cron": self._cron,
                "onlyonce": self._onlyonce,
                "queue_cnt": self._queue_cnt,
                "sign_sites": self._sign_sites,
                "login_sites": self._login_sites,
                "retry_keyword": self._retry_keyword,
                "auto_cf": self._auto_cf,
                "clean": self._clean,
            }
        )

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        定义远程控制命令
        :return: 命令关键字、事件、描述、附带数据
        """
        return [{
            "cmd": "/site_signin",
            "event": EventType.PluginAction,
            "desc": "站点签到",
            "category": "站点",
            "data": {
                "action": "site_signin"
            }
        }]

    def get_api(self) -> List[Dict[str, Any]]:
        """
        获取插件API
        [{
            "path": "/xx",
            "endpoint": self.xxx,
            "methods": ["GET", "POST"],
            "summary": "API说明"
        }]
        """
        return [{
            "path": "/signin_by_domain",
            "endpoint": self.signin_by_domain,
            "methods": ["GET"],
            "summary": "站点签到",
            "description": "使用站点域名签到站点",
        }]

    def get_notification_types(self) -> List[Any]:
        """声明签到和模拟登录两类通知，供宿主通知模板设置页展示和预览。"""
        return build_notification_types()

    def get_service(self) -> List[Dict[str, Any]]:
        """
        注册插件公共服务
        [{
            "id": "服务ID",
            "name": "服务名称",
            "trigger": "触发器：cron/interval/date/CronTrigger.from_crontab()",
            "func": self.xxx,
            "kwargs": {} # 定时器参数
        }]
        """
        if self._enabled and self._cron:
            try:
                if str(self._cron).strip().count(" ") == 4:
                    return [{
                        "id": "AutoSignIn",
                        "name": "站点自动签到服务",
                        "trigger": CronTrigger.from_crontab(self._cron),
                        "func": self.sign_in,
                        "kwargs": {}
                    }]
                else:
                    # 2.3/9-23
                    crons = str(self._cron).strip().split("/")
                    if len(crons) == 2:
                        # 2.3
                        cron = crons[0]
                        # 9-23
                        times = crons[1].split("-")
                        if len(times) == 2:
                            # 9
                            self._start_time = int(times[0])
                            # 23
                            self._end_time = int(times[1])
                        if self._start_time and self._end_time:
                            return [{
                                "id": "AutoSignIn",
                                "name": "站点自动签到服务",
                                "trigger": "interval",
                                "func": self.sign_in,
                                "kwargs": {
                                    "hours": float(str(cron).strip()),
                                }
                            }]
                        else:
                            logger.error("站点自动签到服务启动失败，周期格式错误")
                    else:
                        # 默认0-24 按照周期运行
                        return [{
                            "id": "AutoSignIn",
                            "name": "站点自动签到服务",
                            "trigger": "interval",
                            "func": self.sign_in,
                            "kwargs": {
                                "hours": float(str(self._cron).strip()),
                            }
                        }]
            except Exception as err:
                logger.error(f"定时任务配置错误：{str(err)}")
        elif self._enabled:
            # 随机时间
            triggers = self._get_random_schedule()
            ret_jobs = []
            for trigger in triggers:
                ret_jobs.append({
                    "id": f"AutoSignIn_{trigger.hour:02d}_{trigger.minute:02d}",
                    "name": "站点自动签到服务",
                    "trigger": "cron",
                    "func": self.sign_in,
                    "kwargs": {
                        "hour": trigger.hour,
                        "minute": trigger.minute
                    }
                })
            return ret_jobs
        return []

    def _get_random_schedule(self) -> List[datetime]:
        """读取当天已保存的随机计划，首次生成时避免所有时间都落在当前时刻之前。"""
        timezone = pytz.timezone(settings.TZ)
        now = datetime.now(timezone)
        if now.tzinfo is None:
            now = timezone.localize(now)
        today = now.date().isoformat()
        saved = self.get_data(self._RANDOM_SCHEDULE_KEY) or {}
        if saved.get("date") == today:
            triggers = self._parse_random_schedule(today, saved.get("times"))
            if triggers:
                return triggers

        triggers = self._create_random_schedule(now)
        self.save_data(
            self._RANDOM_SCHEDULE_KEY,
            {
                "date": today,
                "times": [{"hour": trigger.hour, "minute": trigger.minute} for trigger in triggers],
            },
        )
        return triggers

    @staticmethod
    def _parse_random_schedule(date_text: str, raw_times: Any) -> List[datetime]:
        """将持久化的小时分钟列表还原为当天的调度时间，忽略损坏的记录。"""
        try:
            year, month, day = (int(value) for value in date_text.split("-"))
        except (AttributeError, TypeError, ValueError):
            return []
        triggers = []
        for item in raw_times or []:
            try:
                hour = int(item["hour"])
                minute = int(item["minute"])
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    continue
                triggers.append(datetime(year, month, day, hour, minute))
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(set(triggers))

    def _create_random_schedule(self, now: datetime) -> List[datetime]:
        """生成当天随机计划，并在较晚初始化时重新生成至少一个未来时间。"""
        current = now.replace(tzinfo=None, second=0, microsecond=0)
        triggers = TimerUtils.random_scheduler(
            num_executions=self._RANDOM_EXECUTIONS,
            begin_hour=self._RANDOM_BEGIN_HOUR,
            end_hour=self._RANDOM_END_HOUR,
            max_interval=6 * 60,
            min_interval=2 * 60,
        )
        if any(trigger > current for trigger in triggers):
            return sorted(triggers)

        if current.hour < self._RANDOM_END_HOUR:
            triggers = TimerUtils.random_scheduler(
                num_executions=self._RANDOM_EXECUTIONS,
                begin_hour=max(self._RANDOM_BEGIN_HOUR, current.hour),
                end_hour=self._RANDOM_END_HOUR,
                max_interval=6 * 60,
                min_interval=2 * 60,
            )
            if any(trigger > current for trigger in triggers):
                return sorted(triggers)

            fallback = current + timedelta(minutes=1)
            if fallback.hour <= self._RANDOM_END_HOUR:
                return [fallback]
        return sorted(triggers)

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        # 站点的可选项（内置站点 + 自定义站点）
        customSites = self.__custom_sites()

        site_options = ([{"title": "全部", "value": self._ALL_SITES}]
                        + [{"title": site.name, "value": site.id}
                         for site in SiteOper().list_order_by_pri()]
                        + [{"title": site.get("name"), "value": site.get("id")}
                           for site in customSites])
        return [
            {
                'component': 'VForm',
                'content': [
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled',
                                            'label': '启用插件',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'notify',
                                            'label': '发送通知',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [{
                                    'component': 'VSwitch',
                                    'props': {
                                        'model': 'rich_notify',
                                        'label': '优化消息通知样式',
                                        'hint': '支持的渠道使用富文本，关闭后恢复原有纯文本样式。',
                                        'persistent-hint': True,
                                    }
                                }]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'onlyonce',
                                            'label': '立即运行一次',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'clean',
                                            'label': '清理本日缓存',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron',
                                            'label': '执行周期',
                                            'placeholder': '5位cron表达式，留空自动'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'queue_cnt',
                                            'label': '队列数量'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'retry_keyword',
                                            'label': '重试关键词',
                                            'placeholder': '支持正则表达式，命中才重签'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'auto_cf',
                                            'label': '自动优选',
                                            'placeholder': '命中重试关键词次数（0-关闭）'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'multiple': True,
                                            'model': 'sign_sites',
                                            'label': '签到站点',
                                            'items': site_options,
                                            'hint': '选择全部后自动包含后续新增站点',
                                            'persistent-hint': True
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'multiple': True,
                                            'model': 'login_sites',
                                            'label': '登录站点',
                                            'items': site_options,
                                            'hint': '选择全部后自动包含后续新增站点',
                                            'persistent-hint': True
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '执行周期支持：'
                                                    '1、5位cron表达式；'
                                                    '2、配置间隔（小时），如2.3/9-23（9-23点之间每隔2.3小时执行一次）；'
                                                    '3、周期不填默认9-23点随机执行2次。'
                                                    '每天首次全量执行，其余重试未确认登录或命中重试关键词的站点。'
                                                    '已确认登录但签到未确认的站点会单独记录登录成功。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '自动优选：0-关闭，命中重试关键词次数大于该数量时自动执行Cloudflare IP优选（需要开启且则正确配置Cloudflare IP优选插件和自定义Hosts插件）'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'warning',
                                            'variant': 'tonal',
                                            'text': '不是所有的站点都会把程序自动登录/签到定义为用户活跃（比如馒头），提示签到/登录成功仍然存在掉号风险！请结合站点公告说明自行把握。'
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enabled": False,
            "notify": True,
            "rich_notify": True,
            "cron": "",
            "auto_cf": 0,
            "onlyonce": False,
            "clean": False,
            "queue_cnt": 5,
            "sign_sites": [],
            "login_sites": [],
            "retry_keyword": "错误|失败"
        }

    def _resolve_site_ids(self, selected: list) -> list:
        """为详情页展开全选标记，包含内置站点和已启用的自定义站点。"""
        if self._ALL_SITES in selected:
            return [site.id for site in SiteOper().list_order_by_pri()] + [
                site.get("id") for site in self.__custom_sites()
            ]
        return selected

    def __custom_sites(self) -> List[Any]:
        """读取已启用的自定义站点插件配置。"""
        custom_sites = []
        custom_sites_config = self.get_config("CustomSites")
        if custom_sites_config and custom_sites_config.get("enabled"):
            custom_sites = custom_sites_config.get("sites")
        return custom_sites

    @staticmethod
    def __db_sites(known_ids: set, wanted_ids: Optional[list] = None) -> List[dict]:
        """从站点库补齐没有内置索引定义的站点，字段与索引站点保持一致。

        wanted_ids 为 None 时返回站点库中全部未被 known_ids 覆盖的站点
        （全选场景）；否则只返回其中被勾选的站点。
        """
        sites = []
        for site in SiteOper().list_order_by_pri():
            site_id = getattr(site, "id", None)
            if site_id in known_ids:
                continue
            if wanted_ids is not None and site_id not in wanted_ids:
                continue
            if getattr(site, "public", None):
                continue
            sites.append({
                "id": site_id,
                "name": getattr(site, "name", None),
                "domain": getattr(site, "domain", None),
                "url": getattr(site, "url", None),
                "cookie": getattr(site, "cookie", None),
                "ua": getattr(site, "ua", None),
                "apikey": getattr(site, "apikey", None),
                "token": getattr(site, "token", None),
                "proxy": getattr(site, "proxy", None),
                "render": getattr(site, "render", None),
                "timeout": getattr(site, "timeout", None),
            })
        return sites

    def get_page(self) -> List[dict]:
        """
        拼装插件详情页面，需要返回页面配置，同时附带数据
        """
        # 历史读取与执行时的过期清理使用同一窗口。
        today = datetime.now().date()
        date_list = [today - timedelta(days=i) for i in range(self._HISTORY_DAYS)]

        # 获取所有数据，包括签到和登录历史
        all_data = {
            "signin": [],  # 签到数据
            "login": []  # 登录数据
        }
        sites_info = self._build_sites_info()

        # 获取常规日期格式数据
        for day in date_list:
            day_str = f"{day.month}月{day.day}日"
            day_formatted = day.strftime('%Y-%m-%d')

            # 获取"月日"格式数据
            day_data = self.get_data(day_str)
            if day_data:
                # 添加日期信息到每条记录
                if isinstance(day_data, list):
                    for record in day_data:
                        if isinstance(record, dict):
                            record["date"] = day_str
                            record["day_obj"] = day
                            if record.get("site_id") is not None:
                                record["site"] = self._get_site_display_name(record["site_id"], sites_info) or record.get("site")
                            if not record.get("type") and "登录" not in record.get("status", ""):
                                if self._status_meta(record.get("status"))["level"] == "success":
                                    record["status"] += "（历史结果未确认）"
                            # 区分签到和登录数据
                            if record.get("type") == "登录" or (
                                    not record.get("type") and "登录" in record.get("status", "")):
                                all_data["login"].append(record)
                            else:
                                all_data["signin"].append(record)
                                if record.get("logged_in"):
                                    all_data["login"].append({**record, "status": "登录成功", "type": "登录", "success": True})

            # 获取"签到-yyyy-mm-dd"和"登录-yyyy-mm-dd"格式数据
            signin_history = self.get_data(key="签到-" + day_formatted)
            if signin_history and isinstance(signin_history, dict):
                # do 记录的是执行过的站点；results 才保存实际结果。
                done_sites = signin_history.get("do", [])
                retry_sites = signin_history.get("retry", [])

                # 优先显示真实结果，不把执行记录视为签到凭据。
                for site_id in done_sites:
                    site_name = self._get_site_display_name(site_id=site_id, sites_info=sites_info)
                    if not site_name:
                        continue

                    result = (signin_history.get("results") or {}).get(str(site_id))
                    if result:
                        status_text = result.get("message") or "签到结果未确认"
                        if not result.get("success") and not result.get("logged_in") and self._status_meta(status_text)["level"] == "success":
                            status_text = f"签到失败：{status_text}"
                        if result.get("success") and "登录成功" in status_text:
                            status_text += "（未执行签到）"
                        if result.get("logged_in"):
                            all_data["login"].append({
                                "site": site_name,
                                "status": "登录成功",
                                "date": day_str,
                                "day_obj": day,
                                "site_id": site_id,
                            })
                    elif any(record.get("site") == site_name and record.get("date") == day_str
                             for record in all_data["signin"]):
                        # 旧 do 只代表执行过，不能覆盖原始明细中的失败结果。
                        continue
                    elif site_id in retry_sites:
                        status_text = "需要重试"
                    else:
                        status_text = "签到结果未确认"
                    all_data["signin"].append({
                        "site": site_name,
                        "status": status_text,
                        "date": day_str,
                        "day_obj": day,
                        "site_id": site_id
                    })

            # 获取登录历史数据
            login_history = self.get_data(key="登录-" + day_formatted)
            if login_history and isinstance(login_history, dict):
                # 获取完成登录的站点ID列表
                done_sites = login_history.get("do", [])
                retry_sites = login_history.get("retry", [])

                # 为所有已完成登录的站点创建记录
                for site_id in done_sites:
                    site_name = self._get_site_display_name(site_id=site_id, sites_info=sites_info)
                    if not site_name:
                        continue

                    result = (login_history.get("results") or {}).get(str(site_id))
                    if result:
                        status_text = result.get("message") or "登录结果未确认"
                    elif any(record.get("site") == site_name and record.get("date") == day_str
                             for record in all_data["login"]):
                        continue
                    elif site_id in retry_sites:
                        status_text = "登录需要重试"
                    else:
                        status_text = "登录结果未确认"
                    all_data["login"].append({
                        "site": site_name,
                        "status": status_text,
                        "date": day_str,
                        "day_obj": day,
                        "site_id": site_id
                    })

        # 如果没有数据且没有配置站点，显示提示信息
        if not all_data["signin"] and not all_data["login"] and not self._sign_sites and not self._login_sites:
            return [{
                'component': 'VAlert',
                'props': {
                    'type': 'info',
                    'text': '暂无签到数据',
                    'variant': 'tonal',
                    'class': 'mt-4',
                    'prepend-icon': 'mdi-information'
                }
            }]

        # 按站点分组并去重数据
        signin_site_data = {}
        login_site_data = {}

        # 处理签到数据 - 每个站点每天只保留一条最新记录
        site_day_records = {}  # 用于去重: {site}_{date} -> record
        for data in all_data["signin"]:
            site_name = data.get("site", "未知站点")
            date_str = data.get("date", "")
            site_day_key = f"{site_name}_{date_str}"

            # 存储或更新记录（如有多条取最新）
            site_day_records[site_day_key] = data

        # 整理去重后的数据
        for key, record in site_day_records.items():
            site_name = record.get("site", "未知站点")
            if site_name not in signin_site_data:
                signin_site_data[site_name] = []
            signin_site_data[site_name].append(record)

        # 处理登录数据 - 同样去重
        site_day_records = {}  # 重置去重字典
        for data in all_data["login"]:
            site_name = data.get("site", "未知站点")
            date_str = data.get("date", "")
            site_day_key = f"{site_name}_{date_str}"

            # 存储或更新记录
            site_day_records[site_day_key] = data

        # 整理去重后的数据
        for key, record in site_day_records.items():
            site_name = record.get("site", "未知站点")
            if site_name not in login_site_data:
                login_site_data[site_name] = []
            login_site_data[site_name].append(record)

        # 补齐已配置但暂无历史记录的站点，详情页能直接看出未记录项。
        for site_id in self._resolve_site_ids(self._sign_sites):
            site_name = self._get_site_display_name(site_id=site_id, sites_info=sites_info)
            if not site_name:
                continue
            signin_site_data.setdefault(site_name, [])
        for site_id in self._resolve_site_ids(self._login_sites):
            site_name = self._get_site_display_name(site_id=site_id, sites_info=sites_info)
            if not site_name:
                continue
            login_site_data.setdefault(site_name, [])

        display_dates = date_list[:7]
        today_label = self._date_label(day=date_list[0])
        signin_stats = self._calculate_day_stats(site_data=signin_site_data, date_label=today_label)
        login_stats = self._calculate_day_stats(site_data=login_site_data, date_label=today_label)

        # 添加紧凑状态矩阵样式
        return [
            {
                'component': 'style',
                'text': """
                .autosignin-page {
                    display: flex;
                    flex-direction: column;
                    gap: 12px;
                }
                .autosignin-summary {
                    display: grid;
                    grid-template-columns: repeat(4, minmax(0, 1fr));
                    gap: 8px;
                }
                .autosignin-stat {
                    min-width: 0;
                    padding: 10px 12px;
                }
                .autosignin-stat__head {
                    display: flex;
                    align-items: center;
                    gap: 6px;
                    min-width: 0;
                    color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
                    font-size: .75rem;
                    font-weight: 600;
                    line-height: 1.25;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }
                .autosignin-stat__head .v-icon {
                    color: rgb(var(--app-card-accent-rgb));
                }
                .autosignin-stat__value {
                    margin-top: 8px;
                    font-size: 1.25rem;
                    font-weight: 700;
                    line-height: 1;
                    letter-spacing: 0;
                }
                .autosignin-stat__meta {
                    margin-top: 4px;
                    color: rgba(var(--v-theme-on-surface), .56);
                    font-size: .72rem;
                    line-height: 1.25;
                    white-space: nowrap;
                    overflow: hidden;
                    text-overflow: ellipsis;
                }
                .autosignin-section {
                    min-width: 0;
                }
                .autosignin-section-head {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    min-height: 30px;
                    margin-bottom: 6px;
                }
                .autosignin-section-title {
                    font-size: .95rem;
                    font-weight: 700;
                    letter-spacing: 0;
                }
                .autosignin-table-wrap {
                    overflow-x: auto;
                    border: 1px solid rgba(var(--v-theme-on-surface), .08);
                    border-radius: 8px;
                }
                .autosignin-table {
                    min-width: 620px;
                }
                .autosignin-table table {
                    table-layout: fixed;
                }
                .autosignin-table th:first-child {
                    width: 160px;
                }
                html[data-theme="transparent"] .autosignin-table-wrap,
                .v-theme--transparent .autosignin-table-wrap {
                    backdrop-filter: blur(var(--transparent-blur, 10px));
                    background-color: rgba(var(--v-theme-surface), 0) !important;
                }
                html[data-theme="transparent"] .autosignin-table,
                html[data-theme="transparent"] .autosignin-table .v-table__wrapper,
                html[data-theme="transparent"] .autosignin-table table,
                html[data-theme="transparent"] .autosignin-table tbody tr,
                .v-theme--transparent .autosignin-table,
                .v-theme--transparent .autosignin-table .v-table__wrapper,
                .v-theme--transparent .autosignin-table table,
                .v-theme--transparent .autosignin-table tbody tr {
                    background-color: transparent !important;
                }
                .autosignin-table th {
                    height: 34px !important;
                    padding: 0 8px !important;
                    color: rgba(var(--v-theme-on-surface), .62);
                    font-size: .75rem;
                    font-weight: 600 !important;
                    white-space: nowrap;
                }
                .autosignin-table td {
                    height: 38px !important;
                    padding: 0 8px !important;
                    vertical-align: middle;
                }
                .autosignin-table tbody tr:last-child td {
                    border-bottom: 0 !important;
                }
                .autosignin-site-name {
                    max-width: 160px;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                    font-weight: 600;
                    line-height: 1.2;
                }
                .autosignin-site-meta {
                    margin-top: 2px;
                    color: rgba(var(--v-theme-on-surface), .52);
                    font-size: .68rem;
                    line-height: 1.1;
                }
                .autosignin-status-cell {
                    width: 180px;
                    min-width: 92px;
                    text-align: start;
                }
                .autosignin-dot-cell {
                    width: 40px;
                    text-align: center;
                }
                .autosignin-dot {
                    width: 22px;
                    height: 22px;
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    border-radius: 999px;
                    border: 1px solid transparent;
                    font-weight: 700;
                }
                .autosignin-dot .v-icon {
                    opacity: 1;
                }
                .autosignin-dot--success {
                    color: rgb(var(--v-theme-success));
                    background: rgba(var(--v-theme-success), .24);
                    border-color: rgba(var(--v-theme-success), .38);
                }
                .autosignin-dot--warning {
                    color: rgb(var(--v-theme-warning));
                    background: rgba(var(--v-theme-warning), .30);
                    border-color: rgba(var(--v-theme-warning), .48);
                }
                .autosignin-dot--error {
                    color: rgb(var(--v-theme-error));
                    background: rgba(var(--v-theme-error), .26);
                    border-color: rgba(var(--v-theme-error), .42);
                }
                .autosignin-dot--none {
                    color: rgba(var(--v-theme-on-surface), .68);
                    background: rgba(var(--v-theme-on-surface), .14);
                    border-color: rgba(var(--v-theme-on-surface), .22);
                }
                @media (max-width: 720px) {
                    .autosignin-page {
                        gap: 10px;
                    }
                    .autosignin-summary {
                        grid-template-columns: repeat(2, minmax(0, 1fr));
                    }
                    .autosignin-stat {
                        padding: 8px 10px;
                    }
                    .autosignin-stat__value {
                        font-size: 1.08rem;
                    }
                    .autosignin-table {
                        min-width: 560px;
                    }
                    .autosignin-table th,
                    .autosignin-table td {
                        padding-left: 6px !important;
                        padding-right: 6px !important;
                    }
                    .autosignin-site-name {
                        max-width: 126px;
                    }
                    .autosignin-table th:first-child {
                        width: 126px;
                    }
                    .autosignin-status-cell {
                        width: 160px;
                    }
                    .autosignin-dot-cell {
                        width: 34px;
                    }
                }
                """
            },
            {
                'component': 'div',
                'props': {
                    'class': 'autosignin-page'
                },
                'content': [
                    self._build_summary(signin_stats=signin_stats, login_stats=login_stats, days=len(date_list)),
                    self._build_status_section(
                        title="签到状态",
                        icon="mdi-calendar-check",
                        site_data=signin_site_data,
                        display_dates=display_dates,
                        empty_text="暂无签到数据"
                    ),
                    self._build_status_section(
                        title="登录状态",
                        icon="mdi-login-variant",
                        site_data=login_site_data,
                        display_dates=display_dates,
                        empty_text="暂无登录数据"
                    )
                ]
            }
        ]

    @staticmethod
    def _add_site_info(sites_info: dict, site_id: Any, site_name: Any) -> None:
        """
        记录站点ID到名称的映射，兼容历史记录中ID类型不一致的情况。
        """
        if site_id is None or not site_name:
            return
        sites_info[site_id] = site_name
        sites_info[str(site_id)] = site_name

    def _build_sites_info(self) -> dict:
        """
        汇总系统站点、索引器站点和自定义站点名称，供详情页历史记录反查。
        """
        sites_info = {}
        for site in SitesHelper().get_indexers():
            if not site.get("public"):
                self._add_site_info(
                    sites_info=sites_info,
                    site_id=site.get("id"),
                    site_name=site.get("name")
                )
        for site in SiteOper().list_order_by_pri():
            self._add_site_info(
                sites_info=sites_info,
                site_id=getattr(site, "id", None),
                site_name=getattr(site, "name", None)
            )
        for site in self.__custom_sites():
            self._add_site_info(
                sites_info=sites_info,
                site_id=site.get("id"),
                site_name=site.get("name")
            )
        return sites_info

    @staticmethod
    def _get_site_display_name(site_id, sites_info: dict) -> Optional[str]:
        """
        根据站点ID获取详情页中展示的站点名称，查不到时返回空值便于跳过。
        """
        site_id_str = str(site_id)
        name = sites_info.get(site_id_str) or sites_info.get(site_id)
        same_name_ids = {str(key) for key, value in sites_info.items() if value == name}
        return f"{name}（{site_id_str}）" if name and len(same_name_ids) > 1 else name

    @staticmethod
    def _status_meta(status_text: str) -> dict:
        """
        将签到或登录状态文本转换为页面展示需要的颜色、图标和排序权重。
        """
        status_text = str(status_text or "").strip()
        if "Cookie已失效" in status_text or "失效" in status_text:
            return {
                "level": "error",
                "color": "error",
                "icon": "mdi-cookie-off",
                "label": status_text or "Cookie失效",
                "sort": 0
            }
        if any(word in status_text for word in ("失败", "错误", "未成功", "未签到", "未簽到")):
            return {
                "level": "error",
                "color": "error",
                "icon": "mdi-alert-circle",
                "label": status_text or "失败",
                "sort": 0
            }
        if any(word in status_text for word in ("重试", "未确认", "未执行签到", "仿真签到成功")):
            return {
                "level": "warning",
                "color": "warning",
                "icon": "mdi-refresh",
                "label": status_text or "需要重试",
                "sort": 1
            }
        if "成功" in status_text or "已签到" in status_text:
            return {
                "level": "success",
                "color": "success",
                "icon": "mdi-check-circle",
                "label": status_text or "成功",
                "sort": 3
            }
        if status_text:
            return {
                "level": "none",
                "color": "grey",
                "icon": "mdi-help-circle-outline",
                "label": status_text,
                "sort": 2
            }
        return {
            "level": "none",
            "color": "grey",
            "icon": "mdi-minus-circle-outline",
            "label": "未记录",
            "sort": 2
        }

    @staticmethod
    def _latest_record(records: list, date_label: str = None) -> dict:
        """
        获取指定日期或整个记录列表中的最新一条记录。
        """
        filtered_records = records
        if date_label:
            filtered_records = [record for record in records if record.get("date") == date_label]
        if not filtered_records:
            return {}
        try:
            return sorted(
                filtered_records,
                key=lambda item: item.get("day_obj", datetime.min.date()),
                reverse=True
            )[0]
        except Exception as e:
            logger.debug(f"获取最新记录失败: {str(e)}")
            return filtered_records[0]

    @staticmethod
    def _date_label(day) -> str:
        """
        将日期对象格式化为历史记录使用的月日标签。
        """
        return f"{day.month}月{day.day}日"

    @classmethod
    def _calculate_day_stats(cls, site_data: dict, date_label: str) -> dict:
        """
        统计指定日期下各站点的成功、异常和未记录数量。
        """
        stats = {
            "total": len(site_data),
            "recorded": 0,
            "success": 0,
            "warning": 0,
            "error": 0,
            "none": 0
        }
        for records in site_data.values():
            record = cls._latest_record(records=records, date_label=date_label)
            if not record:
                stats["none"] += 1
                continue
            stats["recorded"] += 1
            level = cls._status_meta(record.get("status", "")).get("level")
            if level in stats:
                stats[level] += 1
        return stats

    @staticmethod
    def _build_stat_item(label: str, value: str, meta: str, color: str, icon: str) -> dict:
        """
        构建顶部紧凑统计块。
        """
        return {
            'component': 'div',
            'props': {
                'class': 'autosignin-stat app-card-shell app-card-colorful',
                'style': f'--app-card-accent-rgb: var(--v-theme-{color});'
            },
            'content': [
                {
                    'component': 'div',
                    'props': {
                        'class': 'autosignin-stat__head'
                    },
                    'content': [
                        {
                            'component': 'VIcon',
                            'props': {
                                'size': 'x-small',
                                'color': color
                            },
                            'text': icon
                        },
                        {
                            'component': 'span',
                            'text': label
                        }
                    ]
                },
                {
                    'component': 'div',
                    'props': {
                        'class': f'autosignin-stat__value text-{color}'
                    },
                    'text': value
                },
                {
                    'component': 'div',
                    'props': {
                        'class': 'autosignin-stat__meta'
                    },
                    'text': meta
                }
            ]
        }

    @classmethod
    def _build_summary(cls, signin_stats: dict, login_stats: dict, days: int) -> dict:
        """
        构建详情页顶部的签到和登录概要。
        """
        signin_total = signin_stats.get("total") or 0
        login_total = login_stats.get("total") or 0
        signin_problem_count = (signin_stats.get("error") or 0) + (signin_stats.get("warning") or 0)
        signin_missing_count = signin_stats.get("none") or 0
        signin_color = "info"
        if signin_total:
            signin_color = "success" if not signin_problem_count and not signin_missing_count else "warning"
        if signin_total and signin_stats.get("error"):
            signin_color = "error"

        return {
            'component': 'div',
            'props': {
                'class': 'autosignin-summary'
            },
            'content': [
                cls._build_stat_item(
                    label="今日签到",
                    value=f"{signin_stats.get('success') or 0}/{signin_total}",
                    meta=f"失败 {signin_stats.get('error') or 0} · 未确认 {signin_stats.get('warning') or 0} · 未记录 {signin_missing_count}",
                    color=signin_color,
                    icon="mdi-calendar-check"
                ),
                cls._build_stat_item(
                    label="签到未完成",
                    value=str(signin_problem_count),
                    meta=f"失败 {signin_stats.get('error') or 0} · 未确认 {signin_stats.get('warning') or 0}",
                    color="error" if signin_stats.get("error") else "warning",
                    icon="mdi-alert-circle-outline"
                ),
                cls._build_stat_item(
                    label="今日登录",
                    value=f"{login_stats.get('success') or 0}/{login_total}",
                    meta=f"异常 {(login_stats.get('error') or 0) + (login_stats.get('warning') or 0)} · 未记录 {login_stats.get('none') or 0}",
                    color="success" if login_total and not login_stats.get("error") and not login_stats.get("warning") else "info",
                    icon="mdi-login-variant"
                ),
                cls._build_stat_item(
                    label="历史范围",
                    value=f"{days}天",
                    meta="矩阵显示最近7天",
                    color="info",
                    icon="mdi-history"
                )
            ]
        }

    @classmethod
    def _build_status_section(cls, title: str, icon: str, site_data: dict, display_dates: list, empty_text: str) -> dict:
        """
        构建签到或登录状态区块，使用按站点排列的紧凑矩阵展示最近状态。
        """
        return {
            'component': 'div',
            'props': {
                'class': 'autosignin-section'
            },
            'content': [
                {
                    'component': 'div',
                    'props': {
                        'class': 'autosignin-section-head'
                    },
                    'content': [
                        {
                            'component': 'VIcon',
                            'props': {
                                'size': 'small',
                                'color': 'primary'
                            },
                            'text': icon
                        },
                        {
                            'component': 'span',
                            'props': {
                                'class': 'autosignin-section-title'
                            },
                            'text': title
                        },
                        {
                            'component': 'VSpacer'
                        },
                        {
                            'component': 'VChip',
                            'props': {
                                'size': 'x-small',
                                'variant': 'tonal',
                                'color': 'primary'
                            },
                            'text': f"{len(site_data)} 个站点"
                        }
                    ]
                },
                cls._build_status_table(
                    site_data=site_data,
                    display_dates=display_dates,
                    empty_text=empty_text
                )
            ]
        }

    @classmethod
    def _build_status_table(cls, site_data: dict, display_dates: list, empty_text: str) -> dict:
        """
        构建按站点和日期交叉展示的状态表格。
        """
        if not site_data:
            return {
                'component': 'VAlert',
                'props': {
                    'type': 'info',
                    'text': empty_text,
                    'variant': 'tonal',
                    'density': 'compact',
                    'prepend-icon': 'mdi-information'
                }
            }

        table_headers = [
            {
                'component': 'th',
                'props': {
                    'class': 'text-start'
                },
                'text': '站点'
            },
            {
                'component': 'th',
                'props': {
                    'class': 'text-start autosignin-status-cell'
                },
                'text': '今日'
            }
        ]
        for day in display_dates:
            table_headers.append({
                'component': 'th',
                'props': {
                    'class': 'text-center'
                },
                'text': f"{day.month}/{day.day}"
            })

        sorted_sites = sorted(
            site_data.items(),
            key=lambda item: cls._site_sort_key(site_name=item[0], records=item[1], display_dates=display_dates)
        )
        table_rows = []
        for site_name, records in sorted_sites:
            table_rows.append(cls._build_status_row(site_name=site_name, records=records, display_dates=display_dates))

        return {
            'component': 'div',
            'props': {
                'class': 'autosignin-table-wrap'
            },
            'content': [
                {
                    'component': 'VTable',
                    'props': {
                        'hover': True,
                        'density': 'compact',
                        'class': 'autosignin-table'
                    },
                    'content': [
                        {
                            'component': 'thead',
                            'content': [
                                {
                                    'component': 'tr',
                                    'content': table_headers
                                }
                            ]
                        },
                        {
                            'component': 'tbody',
                            'content': table_rows
                        }
                    ]
                }
            ]
        }

    @classmethod
    def _site_sort_key(cls, site_name: str, records: list, display_dates: list) -> tuple:
        """
        生成站点行排序键，让今日异常和未记录站点优先展示。
        """
        today_label = cls._date_label(day=display_dates[0]) if display_dates else ""
        today_record = cls._latest_record(records=records, date_label=today_label)
        latest_record = cls._latest_record(records=records)
        status_meta = cls._status_meta(today_record.get("status", "") if today_record else "")
        latest_day = latest_record.get("day_obj", datetime.min.date()) if latest_record else datetime.min.date()
        return status_meta.get("sort", 2), -latest_day.toordinal(), site_name

    @classmethod
    def _build_status_row(cls, site_name: str, records: list, display_dates: list) -> dict:
        """
        构建单个站点在状态矩阵中的一行。
        """
        today_label = cls._date_label(day=display_dates[0]) if display_dates else ""
        today_record = cls._latest_record(records=records, date_label=today_label)
        today_status = today_record.get("status", "") if today_record else ""
        today_meta = cls._status_meta(today_status)
        row_cells = [
            {
                'component': 'td',
                'content': [
                    {
                        'component': 'div',
                        'props': {
                            'class': 'autosignin-site-name',
                            'title': site_name
                        },
                        'text': site_name
                    },
                    {
                        'component': 'div',
                        'props': {
                            'class': 'autosignin-site-meta'
                        },
                        'text': f"{len(records)} 条记录" if records else "暂无记录"
                    }
                ]
            },
            {
                'component': 'td',
                'props': {
                    'class': 'autosignin-status-cell'
                },
                'content': [
                    {
                        'component': 'VChip',
                        'props': {
                            'size': 'x-small',
                            'variant': 'tonal',
                            'color': today_meta.get("color"),
                            'prepend-icon': today_meta.get("icon")
                        },
                        'text': today_meta.get("label")
                    }
                ]
            }
        ]
        for day in display_dates:
            date_label = cls._date_label(day=day)
            record = cls._latest_record(records=records, date_label=date_label)
            row_cells.append({
                'component': 'td',
                'props': {
                    'class': 'autosignin-dot-cell'
                },
                'content': [
                    cls._build_status_dot(record=record, date_label=date_label)
                ]
            })
        return {
            'component': 'tr',
            'content': row_cells
        }

    @classmethod
    def _build_status_dot(cls, record: dict, date_label: str) -> dict:
        """
        构建矩阵中单日状态的图标点。
        """
        status_text = record.get("status", "") if record else ""
        status_meta = cls._status_meta(status_text)
        return {
            'component': 'span',
            'props': {
                'class': f"autosignin-dot autosignin-dot--{status_meta.get('level')}",
                'title': f"{date_label} {status_meta.get('label')}"
            },
            'content': [
                {
                    'component': 'VIcon',
                    'props': {
                        'size': 'x-small'
                    },
                    'text': status_meta.get("icon")
                }
            ]
        }

    @eventmanager.register(EventType.PluginAction)
    def sign_in(self, event: Event = None):
        """
        自动签到|模拟登录
        """
        if event:
            event_data = event.event_data
            if not event_data or event_data.get("action") != "site_signin":
                return
        # 日期
        today = datetime.today()
        if self._start_time and self._end_time:
            if int(datetime.today().hour) < self._start_time or int(datetime.today().hour) > self._end_time:
                logger.error(
                    f"当前时间 {int(datetime.today().hour)} 不在 {self._start_time}-{self._end_time} 范围内，暂不执行任务")
                return
        if event:
            logger.info("收到命令，开始站点签到 ...")
            self.post_message(channel=event.event_data.get("channel"),
                              title="开始站点签到 ...",
                              userid=event.event_data.get("user"))

        signin_results = {}
        if self._sign_sites:
            signin_results = self.__do(today=today, type_str="签到", do_sites=self._sign_sites, event=event) or {}
        if self._login_sites:
            self.__do(today=today, type_str="登录", do_sites=self._login_sites, event=event,
                      signin_results=signin_results)

    def _clean_history(self, today: datetime):
        """清除14天窗口外的签到、登录和月日明细，兼顾停跑后的过期记录。"""
        first_day = today.date() - timedelta(days=self._HISTORY_DAYS - 1)
        retained_days = {
            self._date_label(today.date() - timedelta(days=offset))
            for offset in range(self._HISTORY_DAYS)
        }
        for data in self.get_data() or []:
            key = data.key
            if re.fullmatch(r"(?:签到|登录)-\d{4}-\d{2}-\d{2}", key):
                try:
                    day = datetime.strptime(key.split("-", 1)[1], "%Y-%m-%d").date()
                except ValueError:
                    continue
                if day < first_day:
                    self.del_data(key=key)
            elif re.fullmatch(r"\d{1,2}月\d{1,2}日", key) and key not in retained_days:
                # 旧明细键不含年份，按窗口内的月日保留，避免跨年误删。
                self.del_data(key=key)

    def __do(self, today: datetime, type_str: str, do_sites: list, event: Event = None,
             signin_results: dict = None) -> dict:
        """执行并保存实际结果；登录复用本轮签到验证，通知仅列出独立执行的站点。"""
        self._clean_history(today)

        # 查看今天有没有签到|登录历史
        today = today.strftime('%Y-%m-%d')
        today_history = self.get_data(key=type_str + "-" + today)
        results = (today_history or {}).get("results") or {}

        # 查询所有站点
        builtin_sites = [site for site in SitesHelper().get_indexers() if not site.get("public")]
        builtin_site_ids = {site.get("id") for site in builtin_sites}
        all_sites = builtin_sites + self.__custom_sites()
        # 配置页的站点选项来自站点库，其中没有内置索引定义的站点
        # （如烧包乐园）不在 get_indexers() 返回中；按已选 ID 从站点库
        # 补齐这类站点，否则勾选了也会被静默跳过、详情页只显示未记录。
        # 全选时补齐站点库中全部未被索引覆盖的站点。
        known_ids = {site.get("id") for site in all_sites}
        if do_sites and self._ALL_SITES not in do_sites:
            missing_ids = [site_id for site_id in do_sites if site_id not in known_ids]
        else:
            missing_ids = None
        if missing_ids is None or missing_ids:
            all_sites += self.__db_sites(known_ids=known_ids, wanted_ids=missing_ids)
        # 过滤掉没有选中的站点
        if do_sites and self._ALL_SITES not in do_sites:
            selected_ids = list(do_sites)
            do_sites = [site for site in all_sites if site.get("id") in selected_ids]
            found_ids = {site.get("id") for site in do_sites}
            skipped_ids = [site_id for site_id in selected_ids if site_id not in found_ids]
            if skipped_ids:
                logger.warn(f"已选站点 {skipped_ids} 不在站点库与自定义站点中，本轮{type_str}跳过")
        else:
            do_sites = all_sites

        # 记录本轮真实站点ID，历史、重试与通知不能使用全选标记。
        selected_site_ids = [site.get("id") for site in do_sites]

        # 今日没数据
        if not today_history or self._clean:
            logger.info(f"今日 {today} 未{type_str}，开始{type_str}已选站点")
            if self._clean:
                # 关闭开关
                self._clean = False
        else:
            # 需要重试站点
            retry_sites = today_history.get("retry") or []
            # 今天已签到|登录站点
            already_sites = today_history.get("do") or []

            # 今日未签|登录站点
            no_sites = [site for site in do_sites if
                        site.get("id") not in already_sites or site.get("id") in retry_sites
                        or not (results.get(str(site.get("id")), {}).get("success")
                                or results.get(str(site.get("id")), {}).get("logged_in"))]

            if not no_sites:
                logger.info(f"今日 {today} 已{type_str}，无重新{type_str}站点，本次任务结束")
                return {str(site_id): results[str(site_id)] for site_id in selected_site_ids
                        if str(site_id) in results}

            # 任务站点 = 需要重试+今日未do
            do_sites = no_sites
            logger.info(f"今日 {today} 已执行{type_str}，重试未确认登录或命中关键词的站点")

        if not do_sites:
            logger.info(f"没有需要{type_str}的站点")
            return {}

        # 执行签到
        logger.info(f"开始执行{type_str}任务 ...")
        reused_ids = set()
        if type_str == "签到":
            with ThreadPool(min(len(do_sites), int(self._queue_cnt))) as p:
                status = p.map(self.signin_site, do_sites)
        else:
            # 签到流程已包含必要的登录回退；成功、仅登录和失败均可复用，避免重复访问。
            reused = signin_results or {}
            reused_ids = {site.get("id") for site in do_sites if str(site.get("id")) in reused}
            login_sites = [site for site in do_sites if site.get("id") not in reused_ids]
            login_results = {}
            if login_sites:
                with ThreadPool(min(len(login_sites), int(self._queue_cnt))) as p:
                    login_results = dict(zip([site.get("id") for site in login_sites], p.map(self.login_site, login_sites)))
            status = []
            for site in do_sites:
                if site.get("id") not in reused_ids:
                    status.append(login_results[site.get("id")])
                    continue
                result = reused[str(site.get("id"))]
                logged_in = bool(result.get("success") or result.get("logged_in"))
                status.append(SiteResult(site.get("name"), "登录成功（签到任务已确认）" if logged_in else result["message"],
                                         logged_in, logged_in))

        if status:
            logger.info(f"站点{type_str}任务完成！")
            # 获取今天的日期
            key = f"{datetime.now().month}月{datetime.now().day}日"
            today_data = self.get_data(key)
            if today_data:
                if not isinstance(today_data, list):
                    today_data = [today_data]
                for site, s in zip(do_sites, status):
                    today_data.append({
                        "site": s[0],
                        "status": s[1],
                        "site_id": site.get("id"),
                        "type": type_str,
                        "success": s.success,
                        "logged_in": s.logged_in,
                    })
            else:
                today_data = [{
                    "site": s[0],
                    "status": s[1],
                    "site_id": site.get("id"),
                    "type": type_str,
                    "success": s.success,
                    "logged_in": s.logged_in,
                } for site, s in zip(do_sites, status)]
            # 保存数据
            self.save_data(key, today_data)

            # 命中重试词的站点id
            retry_sites = []
            # 命中重试词的站点签到msg
            retry_msg = []
            # 登录成功
            login_success_msg = []
            # 签到成功
            sign_success_msg = []
            # 已签到
            already_sign_msg = []
            # 仿真签到成功
            fz_sign_msg = []
            # 失败｜错误
            failed_msg = []

            for site, s in zip(do_sites, status):
                site_name = s[0]
                # ThreadPool.map 保持输入顺序，直接绑定 ID，兼容同名和自定义站点。
                site_id = site.get("id")
                results[str(site_id)] = {"success": s.success, "message": s.message, "logged_in": s.logged_in}

                if site_id not in reused_ids and not s.logged_in and 'Cookie已失效' in s.message and site_id in builtin_site_ids:
                    # 触发自动登录插件登录
                    logger.info(f"触发站点 {site_name} 自动登录更新Cookie和Ua")
                    self.eventmanager.send_event(EventType.PluginAction,
                                                 {
                                                     "site_id": site_id,
                                                     "action": "site_refresh"
                                                 })
                # 记录本次命中重试关键词的站点
                if not s.completed:
                    retry_sites.append(site_id)
                if self._retry_keyword:
                    if site_id:
                        match = re.search(self._retry_keyword, s[1])
                        if match:
                            logger.debug(f"站点 {site_name} 命中重试关键词 {self._retry_keyword}")
                            if site_id not in retry_sites:
                                retry_sites.append(site_id)
                            # 命中的站点
                            if site_id not in reused_ids:
                                retry_msg.append(s)
                            continue

                if site_id in reused_ids:
                    continue
                if not s.completed:
                    failed_msg.append(s)
                elif not s.success or "登录成功" in s.message:
                    login_success_msg.append(s)
                elif "仿真签到成功" in str(s):
                    fz_sign_msg.append(s)
                    continue
                elif "签到成功" in str(s):
                    sign_success_msg.append(s)
                elif '已签到' in str(s):
                    already_sign_msg.append(s)
                else:
                    failed_msg.append(s)

            if not self._retry_keyword:
                # 没设置重试关键词则重试已选站点
                retry_sites = selected_site_ids
            logger.debug(f"下次{type_str}重试站点 {retry_sites}")

            # 存入历史
            self.save_data(key=type_str + "-" + today,
                           value={
                               "do": selected_site_ids,
                               "retry": retry_sites,
                               "results": results,
                           })

            # 自动Cloudflare IP优选
            if self._auto_cf and int(self._auto_cf) > 0 and retry_msg and len(retry_msg) >= int(self._auto_cf):
                self.eventmanager.send_event(EventType.PluginAction, {
                    "action": "cloudflare_speedtest"
                })

            # 发送通知
            notify_rows = [(site, result) for site, result in zip(do_sites, status)
                           if site.get("id") not in reused_ids]
            notify_status = [result for _, result in notify_rows]
            notify_retry = [site_id for site_id in retry_sites if site_id not in reused_ids]
            if self._notify and notify_rows:
                # 签到详细信息 登录成功、签到成功、已签到、仿真签到成功、失败--命中重试
                signin_message = login_success_msg + sign_success_msg + already_sign_msg + fz_sign_msg + failed_msg
                if len(retry_msg) > 0:
                    signin_message += retry_msg

                signin_message = "\n".join([f'【{s[0]}】{s[1]}' for s in signin_message if s])
                if type_str == "签到":
                    result_counts = (f"确认签到成功: {sum(s.success for s in notify_status)} \n"
                                     f"仅确认登录: {sum(s.logged_in and not s.success for s in notify_status)} \n")
                else:
                    result_counts = f"确认登录成功: {sum(s.success for s in notify_status)} \n"
                result_counts += f"登录或访问失败: {sum(not s.completed for s in notify_status)} \n"
                # 只提交一份语义数据，由宿主选择渠道样式；开关关闭时沿用旧正文，同时始终支持插件通知模板。
                total_count = len(selected_site_ids) - len(reused_ids)
                notice_type = "signin" if type_str == "签到" else "login"
                template_vars = build_template_vars(today, type_str, notify_status, total_count, notify_retry)
                rich_kwargs = {}
                if self._rich_notify:
                    rich_kwargs["rich_content"] = build_notification_content(
                        today, type_str, notify_status, total_count, notify_retry,
                        [site.get("id") for site, _ in notify_rows],
                    )
                self.post_message(title=f"【站点自动{type_str}】",
                                  mtype=MessageType.SiteMessage,
                                  text=f"全部{type_str}数量: {total_count} \n"
                                       f"本次{type_str}数量: {len(notify_rows)} \n"
                                       f"下次{type_str}数量: {len(notify_retry)} \n"
                                       f"{result_counts}"
                                       f"{signin_message}",
                                  notice_type=notice_type,
                                  template_vars=template_vars,
                                  **rich_kwargs
                                  )
            if event and notify_rows:
                self.post_message(channel=event.event_data.get("channel"),
                                  title=f"站点{type_str}完成！", userid=event.event_data.get("user"))
        else:
            logger.error(f"站点{type_str}任务失败！")
            if event:
                self.post_message(channel=event.event_data.get("channel"),
                                  title=f"站点{type_str}任务失败！", userid=event.event_data.get("user"))
        # 保存配置
        self.__update_config()
        return {str(site_id): results[str(site_id)] for site_id in selected_site_ids if str(site_id) in results}

    def __build_class(self, url) -> Any:
        """按站点地址匹配专用签到处理器。"""
        for site_schema in self._site_schema:
            try:
                if site_schema.match(url):
                    return site_schema
            except Exception as e:
                logger.error("站点模块加载失败：%s" % str(e))
        return None

    def signin_by_domain(self, url: str, apikey: str) -> schemas.Response:
        """
        签到一个站点，可由API调用
        """
        # 校验
        if apikey != settings.API_TOKEN:
            return schemas.Response(success=False, message="API密钥错误")
        domain = StringUtils.get_url_domain(url)
        site_info = SitesHelper().get_indexer(domain)
        if not site_info:
            return schemas.Response(
                success=False,
                message=f"站点【{url}】不存在"
            )
        else:
            result = self.signin_site(site_info)
            return schemas.Response(
                success=result.success,
                message=f"站点【{result.site_name}】{result.message}",
                data={"signin_success": result.success, "login_success": result.logged_in},
            )

    @staticmethod
    def _site_request_ua(site_info: CommentedMap) -> str:
        """按“站点配置 > 通用配置 > 默认值”解析站点请求 UA。"""
        site_ua = str(site_info.get("ua") or "").strip()
        configured = str(getattr(settings, "SITE_USER_AGENT", "") or "").strip()
        default = str(getattr(settings, "USER_AGENT", "") or "").strip()
        # 站点值等于宿主默认 UA 时视为未配置，与核心站点访问保持一致。
        if site_ua and site_ua != default:
            return site_ua
        return configured or site_ua or default

    @classmethod
    def _with_site_ua(cls, site_info: CommentedMap) -> CommentedMap:
        """为本次签到/登录补齐 UA，站点处理器统一读取该字段。"""
        if not site_info:
            return site_info
        resolved = cls._site_request_ua(site_info)
        if not resolved or str(site_info.get("ua") or "").strip() == resolved:
            return site_info
        copied = site_info.copy()
        copied["ua"] = resolved
        return copied

    def signin_site(self, site_info: CommentedMap) -> SiteResult:
        """
        优先执行专用或 Cookie 网页签到，缺少会话时才仅验证 API 登录。
        """
        site_info = self._with_site_ua(site_info)
        site_module = self.__build_class(site_info.get("url"))
        # 开始记时
        start_time = datetime.now()
        api_result = None
        api_only = self._api_login_preferred(site_info, site_module, "signin")
        if (site_module and hasattr(site_module, "signin")
                and not api_only):
            try:
                state, message = site_module().signin(site_info)
            except Exception as e:
                traceback.print_exc()
                state, message = False, f"签到失败：{str(e)}"
            result = self._site_result(site_info.get("name"), state, message, "签到")
        elif not api_only and str(site_info.get("cookie") or "").strip():
            # 连接检测只提供登录证据；有网页会话时仍须真正请求签到入口。
            result = self.__signin_base(site_info)
        else:
            api_result = self._api_login_result(site_info)
            if api_result is None:
                result = self.__signin_base(site_info)
            else:
                result = SiteResult(
                    api_result.site_name,
                    "登录成功，签到未确认" if api_result.logged_in else
                    api_result.message.replace("模拟登录失败", "签到失败", 1),
                    False, api_result.logged_in,
                )
        if not result.completed and api_result is None and (
                not getattr(site_module, "signin_is_login", False)
                or self._api_login_preferred(site_info, site_module, "login")):
            # 签到入口可能不存在或未包含用户导航，另行访问首页/登录接口确认保号访问。
            login_result = self._login_result(site_info, site_module)
            if login_result.success:
                logger.info(f"{result.site_name} 已确认登录，原签到结果：{result.message}")
                result = SiteResult(result.site_name, "登录成功，签到未确认", False, True)
            else:
                reason = merge_failure_messages(result.message, login_result.message)
                result = result._replace(message=f"签到失败，{reason}")
        # 统计
        seconds = (datetime.now() - start_time).seconds
        domain = StringUtils.get_url_domain(site_info.get('url'))
        if result.completed:
            SiteOper().success(domain=domain, seconds=seconds)
        else:
            SiteOper().fail(domain)
        return result

    @staticmethod
    def _site_result(site_name: str, state: bool, message: str, action: str) -> SiteResult:
        """保留明确布尔结果；空结果或失败分支中的成功字样不能伪装成成功通知。"""
        message = str(message or "").strip()
        success = state is True and bool(message)
        if not message:
            message = f"{action}失败，未返回可确认的结果"
        elif not success and "失败" not in message:
            message = f"{action}失败：{message}"
        if success and action == "签到" and "登录成功" in message:
            return SiteResult(site_name, f"{message}（未执行签到）", False, True)
        return SiteResult(site_name, message, success, success)

    @staticmethod
    def __signin_base(site_info: CommentedMap) -> SiteResult:
        """
        通用签到处理
        :param site_info: 站点信息
        :return: 签到结果信息
        """
        if not site_info:
            return SiteResult("", "签到失败，缺少站点信息", False)
        site = site_info.get("name")
        site_url = site_info.get("url")
        site_cookie = site_info.get("cookie")
        ua = site_info.get("ua")
        render = site_info.get("render")
        proxies = settings.PROXY if site_info.get("proxy") else None
        proxy_server = settings.PROXY_SERVER if site_info.get("proxy") else None
        timeout = site_info.get("timeout") or 60
        if not site_url or not site_cookie:
            logger.warn(f"未配置 {site} 的站点地址或Cookie，无法签到")
            return SiteResult(site, "签到失败，未配置站点地址或Cookie", False)
        # 访问签到接口后必须确认站点返回的完成状态。
        try:
            # 访问链接
            checkin_url = site_url
            if site_url.find("attendance.php") == -1:
                # 拼登签到地址
                checkin_url = urljoin(site_url, "attendance.php")
            logger.info(f"开始站点签到：{site}，地址：{checkin_url}...")
            if render:
                page_source = PlaywrightHelper().get_page_source(url=checkin_url,
                                                                 cookies=site_cookie,
                                                                 ua=ua,
                                                                 proxies=proxy_server,
                                                                 timeout=timeout)
            else:
                res = RequestUtils(cookies=site_cookie,
                                   ua=ua,
                                   proxies=proxies,
                                   timeout=timeout
                                   ).get_res(url=checkin_url)
                if res is None:
                    return SiteResult(site, "签到失败，无法打开网站！", False)
                if is_challenge_page(res.text):
                    return SiteResult(site, "签到失败，站点被Cloudflare防护，请打开站点浏览器仿真", False)
                if res.status_code != 200:
                    return SiteResult(site, f"签到失败，状态码：{res.status_code}！", False)
                page_source = res.text
            if not page_source:
                return SiteResult(site, "签到失败，站点返回空页面", False)
            if is_challenge_page(page_source):
                return SiteResult(site, "签到失败，无法通过Cloudflare！", False)
            if not has_login_evidence(page_source):
                return SiteResult(site, "签到失败，未识别到登录状态", False)
            if has_signin_evidence(page_source):
                logger.info(f"{site} 签到成功，已确认站点返回的签到状态")
                return SiteResult(site, "签到成功", True, True)
            logger.info(f"{site} 登录成功，签到未确认")
            return SiteResult(site, "登录成功，签到未确认", False, True)
        except Exception as e:
            logger.warn("%s 签到失败：%s" % (site, str(e)))
            traceback.print_exc()
            return SiteResult(site, f"签到失败：{str(e)}！", False)

    def login_site(self, site_info: CommentedMap) -> SiteResult:
        """
        模拟登录一个站点
        """
        site_info = self._with_site_ua(site_info)
        site_module = self.__build_class(site_info.get("url"))
        # 开始记时
        start_time = datetime.now()
        result = self._login_result(site_info, site_module)
        # 统计
        seconds = (datetime.now() - start_time).seconds
        domain = StringUtils.get_url_domain(site_info.get('url'))
        if result.success:
            SiteOper().success(domain=domain, seconds=seconds)
        else:
            SiteOper().fail(domain)
        return result

    def _login_result(self, site_info: CommentedMap, site_module: Any) -> SiteResult:
        """依次使用专用登录、宿主 API 检测和首页验证，访问统计由调用方记录。"""
        if (site_module and hasattr(site_module, "login")
                and not self._api_login_preferred(site_info, site_module, "login")):
            try:
                state, message = site_module().login(site_info)
            except Exception as e:
                traceback.print_exc()
                state, message = False, f"模拟登录失败：{str(e)}"
        else:
            api_result = self._api_login_result(site_info)
            if api_result is not None:
                return api_result
            state, message = self.__login_base(site_info)
        return self._site_result(site_info.get("name"), state, message, "模拟登录")

    @staticmethod
    def _api_login_preferred(site_info: CommentedMap, site_module: Any, action: str) -> bool:
        """
        有 API Key 时，登录检测使用宿主，旧签到仅在具备所需会话凭据时执行。

        :param site_info: 当前站点认证配置
        :param site_module: 声明旧签到会话字段的专用处理器
        :param action: signin 表示签到，login 表示登录验证
        :return: 是否应交由宿主 API 连接检测
        """
        session_field = getattr(site_module, "signin_session_field", None)
        return bool(session_field and str(site_info.get("apikey") or "").strip()
                    and (action == "login" or not str(site_info.get(session_field) or "").strip()))

    def _api_login_result(self, site_info: CommentedMap) -> Optional[SiteResult]:
        """
        由宿主自动选择 API 连接适配器，明确不支持的站点交给原有网页处理。

        :param site_info: 已合并用户凭据和网络配置的站点资源
        :return: API 登录结果，宿主明确不支持该站点时返回 None
        """
        try:
            connection = self.chain.run_module(
                "test_site", site={**site_info, "domain": site_info.get("url") or site_info.get("domain")},
                raise_exception=True,
            )
            if connection is None:
                return SiteResult(site_info.get("name"), "模拟登录失败，站点模块未返回连接检测结果", False)
            if not connection.supported:
                return None
            return self._site_result(
                site_info.get("name"), connection.success,
                "模拟登录成功" if connection.success is True else connection.message, "模拟登录",
            )
        except Exception as error:
            message = str(error)
            for key in ("apikey", "token", "cookie"):
                credential = str(site_info.get(key) or "").strip()
                if credential:
                    message = message.replace(credential, "[已隐藏]")
            return SiteResult(site_info.get("name"), f"模拟登录失败，{message or '站点 API 检测异常'}", False)

    @staticmethod
    def __login_base(site_info: CommentedMap) -> Tuple[bool, str]:
        """
        模拟登录通用处理
        :param site_info: 站点信息
        :return: 签到结果信息
        """
        if not site_info:
            return False, "模拟登录失败，缺少站点信息"
        site = site_info.get("name")
        site_url = site_info.get("url")
        site_cookie = site_info.get("cookie")
        ua = site_info.get("ua")
        render = site_info.get("render")
        proxies = settings.PROXY if site_info.get("proxy") else None
        proxy_server = settings.PROXY_SERVER if site_info.get("proxy") else None
        timeout = site_info.get("timeout") or 60
        if not site_url or not site_cookie:
            logger.warn(f"未配置 {site} 的站点地址或Cookie，无法登录")
            return False, "模拟登录失败，未配置站点地址或Cookie"
        # 模拟登录
        try:
            # 访问链接
            if "attendance.php" in site_url:
                site_url = urljoin(site_url, "./")
            logger.info(f"开始站点模拟登录：{site}，地址：{site_url}...")
            if render:
                page_source = PlaywrightHelper().get_page_source(url=site_url,
                                                                 cookies=site_cookie,
                                                                 ua=ua,
                                                                 proxies=proxy_server,
                                                                 timeout=timeout)
            else:
                res = RequestUtils(cookies=site_cookie,
                                   ua=ua,
                                   proxies=proxies,
                                   timeout=timeout
                                   ).get_res(url=site_url)
                if res is None:
                    return False, f"模拟登录失败，无法打开网站！"
                if is_challenge_page(res.text):
                    return False, "模拟登录失败，站点被Cloudflare防护，请打开站点浏览器仿真"
                if res.status_code != 200:
                    return False, f"模拟登录失败，状态码：{res.status_code}！"
                page_source = res.text
            if not page_source:
                return False, "模拟登录失败，站点返回空页面"
            if is_challenge_page(page_source):
                return False, "模拟登录失败，无法通过Cloudflare！"
            if not has_login_evidence(page_source):
                if has_login_form(page_source):
                    return False, "模拟登录失败，Cookie已失效"
                return False, "模拟登录失败，未识别到登录状态"
            logger.info(f"{site} 模拟登录成功")
            return True, "模拟登录成功"
        except Exception as e:
            logger.warn("%s 模拟登录失败：%s" % (site, str(e)))
            traceback.print_exc()
            return False, f"模拟登录失败：{str(e)}！"

    def stop_service(self):
        """
        退出插件
        """
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown()
                self._scheduler = None
        except Exception as e:
            logger.error("退出插件失败：%s" % str(e))

    @eventmanager.register(EventType.SiteDeleted)
    def site_deleted(self, event):
        """
        删除对应站点选中
        """
        site_id = event.event_data.get("site_id")
        config = self.get_config()
        if config:
            self._sign_sites = self.__remove_site_id(config.get("sign_sites") or [], site_id)
            self._login_sites = self.__remove_site_id(config.get("login_sites") or [], site_id)
            # 保存配置
            self.__update_config()

    def __remove_site_id(self, do_sites, site_id):
        """移除已删除站点；全选模式保留以便自动纳入后续新增站点。"""
        if self._ALL_SITES in do_sites:
            return [self._ALL_SITES]
        if do_sites:
            if isinstance(do_sites, str):
                do_sites = [do_sites]

            # 删除对应站点
            if site_id:
                do_sites = [site for site in do_sites if int(site) != int(site_id)]
            else:
                # 清空
                do_sites = []

            # 若无站点，则停止
            if len(do_sites) == 0:
                self._enabled = False

        return do_sites


def record_to_row(record):
    """辅助函数：将记录转换为表格行"""
    status = record.get("status", "")

    # 确定状态图标和颜色
    icon = "mdi-check-circle"
    color = "success"

    if "失败" in status or "错误" in status:
        icon = "mdi-alert-circle"
        color = "error"
    elif "Cookie已失效" in status:
        icon = "mdi-cookie-off"
        color = "error"
    elif "已签到" in status:
        icon = "mdi-check"
        color = "grey"
    elif "成功" in status:
        icon = "mdi-check-circle"
        color = "success"

    return {
        'component': 'tr',
        'props': {
            'class': 'text-sm'
        },
        'content': [
            {
                'component': 'td',
                'props': {
                    'class': 'text-start'
                },
                'text': record.get("date", "")
            },
            {
                'component': 'td',
                'props': {
                    'class': 'text-start'
                },
                'text': status
            },
            {
                'component': 'td',
                'props': {
                    'class': 'text-center'
                },
                'content': [
                    {
                        'component': 'VIcon',
                        'props': {
                            'color': color,
                            'size': 'small'
                        },
                        'text': icon
                    }
                ]
            }
        ]
    }
