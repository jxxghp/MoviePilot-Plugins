import bz2
import gzip
import hashlib
import os
import re
import stat
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from threading import Event, Lock
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qsl, unquote, urljoin, urlparse

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from lxml import etree
from ruamel.yaml import CommentedMap
from torrentool.api import Torrent

from app.core.config import settings
from app.core.event import eventmanager
from app.db.site_oper import SiteOper
from app.helper.downloader import DownloaderHelper
from app.helper.sites import SitesHelper
from app.helper.torrent import TorrentHelper
from app.log import logger
from app.plugins import _PluginBase
from app.plugins.iyuuautoseed.iyuu_helper import IyuuHelper
from app.plugins.iyuuautoseed.site_limit import LimitedTorrentHelper, SiteBudget, SiteLimitReached, parse_limits
from app.schemas import NotificationType, ServiceInfo
from app.schemas.types import EventType
from app.utils.http import RequestUtils
from app.utils.string import StringUtils

try:
    from app.domain.site import resolve_site_user_agent as _resolve_site_user_agent
except ImportError:  # 旧宿主无统一解析函数
    def _resolve_site_user_agent(site_ua, configured_ua, default_ua):
        ua = site_ua.strip() if isinstance(site_ua, str) else ""
        return ua or (configured_ua or "").strip() or default_ua


class _EnclosureRateLimited(Exception):
    """获取下载链接遇到 HTTP 429，停止尝试备用地址和详情页。"""

    def __init__(self, until: Optional[float]):
        super().__init__("HTTP 429")
        self.until = until


def _check_enclosure_limit(response: Any) -> None:
    """requests 的 429 响应布尔值为假，需在判断无响应或尝试备用地址前处理。"""
    if getattr(response, "status_code", None) != 429:
        return
    value = str((getattr(response, "headers", None) or {}).get("Retry-After", "")).strip()
    until = None
    try:
        if re.fullmatch(r"[0-9]+", value):
            until = time.time() + int(value)
        elif value:
            date = parsedate_to_datetime(value)
            until = (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        pass  # 无效的 Retry-After 由调用方按默认窗口处理
    raise _EnclosureRateLimited(until)


class IYUUAutoSeed(_PluginBase):
    # 插件名称
    plugin_name = "IYUU自动辅种"
    # 插件描述
    plugin_desc = "基于IYUU官方Api实现自动辅种。"
    # 插件图标
    plugin_icon = "IYUU.png"
    # 插件版本
    plugin_version = "2.47"
    # 插件作者
    plugin_author = "jxxghp,CKun"
    # 作者主页
    author_url = "https://github.com/jxxghp"
    # 插件配置项ID前缀
    plugin_config_prefix = "iyuuautoseed_"
    # 加载顺序
    plugin_order = 17
    # 可使用的用户级别
    auth_level = 2

    # 私有属性
    _scheduler = None
    iyuu_helper = None
    # 开关
    _enabled = False
    _cron = None
    _dead_protect_hours = 6
    _dead_seed_clean = False
    _skipverify = False
    _onlyonce = False
    _token = None
    _downloaders = []
    # 辅种下载器
    _auto_downloader = None
    # 自动分类
    _auto_category = False
    _sites = []
    # 站点用户ID缓存，按域名索引，取种需要
    _site_user_ids = {}
    # 已扫描种子的名称，按 info_hash 索引
    _hash_names = {}
    # 站点 RSS 的 rsskey 缓存，按域名索引
    _rss_keys = {}
    # 站点 passkey 缓存，按域名索引；仅使用站点配置或本站域名下 RSS 链接中的值
    _passkeys = {}
    # 各站点可用的 API 端点，按域名索引；本次任务内失败的记为空，避免逐个种子重复试探
    _api_bases = {}
    # 取种链接获取失败的具体原因，供上层打印可操作的排查指引
    _enclosure_error = ""
    # 结构化凭据标记保留给取链接阶段使用，不再参与失败判定
    _enclosure_credential = None
    # 缺的是站点 Cookie：只挡依赖登录态的取种档，自带下载凭证的取种档继续
    _enclosure_need_cookie = False
    # downhash 兑换未果的原因，只进回退日志，不参与判定
    _downhash_note = ""
    # 站点 API 侧表示凭据或权限不足的状态码，只用于取链接阶段的提示
    _credential_status_codes = (401, 403)
    # 仅失败时读取响应前缀作为原因，供日志与通知展示，不参与判定
    _probe_reason = True
    _probe_timeout = 15
    _probe_bytes = 4096
    _probe_max_chars = 80
    # 展示用的错误关键词，只决定截取正文哪一段
    _reason_hint_pattern = re.compile(
        r"错误|没有|不存在|未找到|无权限|没有权限|权限不足|无法|禁止|已被删除|"
        r"invalid|denied|forbidden|not\s*found|does not exist|no permission|banned", re.I)
    # Cloudflare 托管挑战页跨站同一模板，正文全是 JS，需单独识别；不含页面内嵌的
    # Turnstile 组件，那种是正常登录页
    _cf_challenge_pattern = re.compile(
        r"Just a moment\.\.\.|_cf_chl_opt|cf-browser-verification|cf_chl_", re.I)
    _cf_challenge_reason = "Cloudflare 人机校验拦截"
    # 同一进程避免重叠任务重置轮内状态；滚动额度由独立计数文件跨进程协调。
    _round_lock = Lock()
    _site_request_limits = ""
    _request_rules = {}
    _site_budget = None
    # 未配置逐请求限频时沿用原有候选数上限
    _site_round_counts = {}
    _site_round_limit = 100
    # 站点流控按时间窗口计算：冷却中的站点本轮跳过，不原地等待，避免拖住整轮
    _site_cooldown = {}
    _rate_limit_window = 30
    # 轮内日志收敛：进度心跳间隔与慢批阈值（秒）
    _progress_heartbeat_seconds = 60.0
    _slow_batch_seconds = 10.0
    # 同站同因重复命中时，实时日志按此间隔最多补一条（秒）
    _repeat_skip_log_interval = 60.0
    # 本轮站点层面已确认不可用：只跳过本轮剩余候选，不落到种子上
    _site_down = set()
    # 本轮停该站的原因类别：只有凭据、整站故障与人机校验参与跨轮熔断
    _site_down_reason = {}
    # 站点级失败连续计数：个别种子失败不连坐整站，连续多次才本轮停手
    _site_fail_streak = {}
    _site_fail_streak_limit = 10
    # 跨轮站点熔断：连续多轮整站失败后跳过后续若干轮，成功一次即清零
    _site_fail_rounds = {}
    _site_hold_until = {}
    _site_alerted = set()
    _site_hold_after_rounds = 3
    _site_hold_skip_max = 8
    # 任务轮序号：熔断按轮计数，任务间隔大于冷却时长时也不会空转
    _round_seq = 0

    # 本轮已正常取种成功的站点：其单个失败不累计停站，但也不据此判种子失效
    _site_ok = set()
    # 本轮因凭据或配置错误停手的站点，用于通知里提示检查站点配置
    _credential_sites = set()
    # 本轮失败原因与站点分布，用于通知汇总
    _failure_reasons = {}
    _site_fail_counts = {}
    _notify = False
    _nolabels = None
    _nopaths = None
    _labelsafterseed = None
    _categoryafterseed = None
    _addhosttotag = False
    _size = None
    _clearcache = False
    _auto_start = False
    # 退出事件
    _event = Event()
    # 种子链接xpaths
    _torrent_xpaths = [
        "//form[contains(@action, 'download.php?id=')]/@action",
        "//a[contains(@href, 'download.php?hash=')]/@href",
        "//a[contains(@href, 'download.php?id=')]/@href",
        "//a[@class='index'][contains(@href, '/dl/')]/@href",
    ]
    # 详情页候选种子最多尝试条数，避免同一页面反复下载
    _page_candidate_limit = 8
    # 待校全种子hash清单
    _recheck_torrents = {}
    _is_recheck_running = False
    # 已自动补发校验的种子hash，避免重复补发
    _auto_rechecked = set()
    # 辅种缓存，本轮取种或添加失败的种子，单次任务内不再重复处理，下一轮开始时重清
    _error_caches = {}
    # 辅种缓存，辅种成功的种子，可清除
    _success_caches = {}
    # 辅种缓存：跨轮保留的退避种子，到期自动重试；expire 为 0 才不再请求站点
    _permanent_error_caches = {}
    # 辅种缓存最大保存条数，避免长期运行时配置缓存无限增长
    _seed_cache_max_items = 10000
    # 宿主取种失败文案里的 HTTP 状态码，用于区分资源缺失与站点暂时异常
    _torrent_status_code_pattern = re.compile(r"状态码[：:]\s*(\d{3})")
    # 站点明确表示资源不存在的状态码
    _permanent_seed_error_codes = (404, 410)
    # 失败重试只按次数判定：两次尝试之间至少间隔 6 小时，覆盖站点 4 小时流控窗口
    _retry_min_gap = 6 * 3600
    # 缓存变更落盘节流：运行被中断时最多丢最近几十秒的计数
    _cache_save_interval = 30.0
    _last_cache_save = 0.0
    # 站点可访问却取不到种子：判删后复验，满次数仍失败即判失效
    _site_missing_max_retries = 3
    # 复核取种时读取的最大字节数
    _refetch_max_bytes = 8 * 1024 * 1024
    # 站点侧暂时异常：不代表种子失效，只在本轮跳过（宿主统一错误串，限流文案不带状态码）
    _transient_markers = ("无法打开链接", "未下载到种子数据",
                          "候选种子与目标 info_hash 不一致", "拒绝添加任务",
                          "站点限流", "触发站点流控")
    # 站点把种子换成错误页或登录页，可能是这个种子也可能是整站凭据
    _content_error_marker = "种子数据有误"
    # 登录页判据与宿主站点管理连接测试同源：有密码输入框且没有已登录标记
    _login_form_xpath = "//input[@type='password']"
    _logged_in_xpaths = (
        '//a[contains(@href, "logout")'
        ' or contains(@data-url, "logout")'
        ' or contains(@href, "mybonus")'
        ' or contains(@onclick, "logout")'
        ' or contains(@href, "usercp")'
        ' or contains(@lay-on, "logout")]',
        '//form[contains(@action, "logout")]',
        '//div[@class="user-info-side"]',
        '//a[@id="myitem"]',
    )
    # 确定性凭据或配置错误，修好前继续请求只会增加站点负担
    _credential_error_markers = ("未获取到站点的下载地址模板", "站点存取令牌未配置",
                                 "站点的apikey未配置", "下载链接接口无响应")
    # 辅种计数
    total = 0
    realtotal = 0
    success = 0
    exist = 0
    fail = 0
    cached = 0
    dead = 0
    skipped = 0

    def init_plugin(self, config: dict = None):
        self._error_caches = {}
        self._success_caches = {}
        self._permanent_error_caches = {}
        self._last_cache_save = 0.0
        # 只有走完配置读取的实例才允许落盘，避免初始化顺序调整后静默失效
        self._config_loaded = False

        self._site_request_limits = (config or {}).get("site_request_limits") or ""
        try:
            self._request_rules = parse_limits(self._site_request_limits)
        except ValueError as exc:
            self._request_rules = None
            logger.error(f"单站取种限频配置无效：{exc}，暂停取种，请修正配置")

        # 读取配置
        if config:
            self._enabled = config.get("enabled")
            self._skipverify = config.get("skipverify")
            self._onlyonce = config.get("onlyonce")
            self._cron = config.get("cron")
            self._dead_protect_hours = float(config.get("dead_seed_protect_hours")) if config.get("dead_seed_protect_hours") else 6
            self._dead_seed_clean = config.get("dead_seed_clean")
            self._token = config.get("token")
            self._downloaders = config.get("downloaders")
            self._auto_downloader = config.get("auto_downloader")
            self._sites = config.get("sites") or []
            self._notify = config.get("notify")
            self._nolabels = config.get("nolabels")
            self._nopaths = config.get("nopaths")
            self._labelsafterseed = config.get("labelsafterseed") if config.get("labelsafterseed") else "已整理,辅种"
            self._categoryafterseed = config.get("categoryafterseed")
            self._auto_category = config.get("auto_category")
            self._auto_start = config.get("auto_start")
            self._reuse_save_path = config.get("reuse_save_path", True)
            self._addhosttotag = config.get("addhosttotag")
            try:
                self._size = float(config.get("size")) if config.get("size") else 0
            except (TypeError, ValueError):
                logger.warning(f"辅种体积配置无效：{config.get('size')}，按不限制处理")
                self._size = 0
            self._clearcache = config.get("clearcache")
            self._permanent_error_caches = (
                {} if self._clearcache
                else self.__load_seed_cache(config.get("permanent_error_caches"))
            )
            self._error_caches = {} if self._clearcache else self.__load_seed_cache(config.get("error_caches"))
            self._success_caches = {} if self._clearcache else self.__load_seed_cache(config.get("success_caches"))
            for cache in (self._permanent_error_caches, self._error_caches, self._success_caches):
                self.__trim_seed_cache(cache)

            # 过滤掉已删除的站点
            all_sites = [site.id for site in SiteOper().list_order_by_pri()] + [site.get("id") for site in
                                                                                self.__custom_sites()]
            self._sites = [site_id for site_id in all_sites if site_id in self._sites]
            self._config_loaded = True
            self.__update_config()

        # 停止现有任务
        self.stop_service()
        # 重新初始化运行期校验队列，避免类级字典跨插件重载残留。
        self._recheck_torrents = {}
        self._auto_rechecked = set()
        self._iyuu_aborted = False
        self._abort_reason = None
        self._iyuu_soft_fails = 0
        self._site_user_ids = {}
        self._hash_names = {}
        self._api_bases = {}

        # 启动定时任务 & 立即运行一次
        if self.get_state() or self._onlyonce:
            self.iyuu_helper = IyuuHelper(token=self._token)
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)

            if self._onlyonce:
                logger.info(f"辅种服务启动，立即运行一次")
                self._scheduler.add_job(self.auto_seed, 'date',
                                        run_date=datetime.now(
                                            tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3)
                                        )
                # 关闭一次性开关
                self._onlyonce = False

            if self._clearcache:
                # 关闭清除缓存开关
                self._clearcache = False
            # 保存配置
            self.__update_config()

            # 追加种子校验服务
            self._scheduler.add_job(self.check_recheck, 'interval', minutes=3)
            # 追加死辅种巡检服务：开关启用时注册；周期复用用户配置的执行周期
            if self._dead_seed_clean:
                if self._cron:
                    self._scheduler.add_job(self.__clean_dead_cross_seeds, CronTrigger.from_crontab(self._cron))
                else:
                    self._scheduler.add_job(self.__clean_dead_cross_seeds, 'interval', hours=6)
            # 启动服务
            self._scheduler.print_jobs()
            self._scheduler.start()

    @property
    def service_infos(self) -> Optional[Dict[str, ServiceInfo]]:
        """
        服务信息
        """
        if not self._downloaders:
            logger.warning("尚未配置下载器，请检查配置")
            return None

        services = DownloaderHelper().get_services(name_filters=self._downloaders)
        if not services:
            logger.warning("获取下载器实例失败，请检查配置")
            return None

        active_services = {}
        for service_name, service_info in services.items():
            if service_info.instance.is_inactive():
                logger.warning(f"下载器 {service_name} 未连接，请检查配置")
            else:
                active_services[service_name] = service_info

        if not active_services:
            logger.warning("没有已连接的下载器，请检查配置")
            return None

        return active_services

    @property
    def auto_service_info(self) -> ServiceInfo | None:
        """
        服务信息
        """
        if not self._auto_downloader:
            logger.debug("尚未配置主辅分离下载器，辅种不分离")
            return None

        service = DownloaderHelper().get_service(name=self._auto_downloader)
        if not service:
            logger.warning("获取主辅分离下载器实例失败，请检查配置")
            return None

        if service.instance.is_inactive():
            logger.warning(f"下载器 {service.name} 未连接，请检查配置")
            return None
        return service

    def get_state(self) -> bool:
        return True if self._enabled and self._cron and self._token and self._downloaders else False

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        pass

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
        if self.get_state():
            return [{
                "id": "IYUUAutoSeed",
                "name": "IYUU自动辅种服务",
                "trigger": CronTrigger.from_crontab(self._cron),
                "func": self.auto_seed,
                "kwargs": {}
            }]
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        # 站点的可选项（内置站点 + 自定义站点）
        customSites = self.__custom_sites()

        # 站点的可选项
        site_options = ([{"title": f"{site.name} ({site.id})", "value": site.id}
                         for site in SiteOper().list_order_by_pri()]
                        + [{"title": f"{site.get('name')} ({site.get('id')})", "value": site.get("id")}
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
                                'props': {
                                    'cols': 12,
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'clearcache',
                                            'label': '清除缓存后运行',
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
                                            'model': 'onlyonce',
                                            'label': '立即运行一次',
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
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'token',
                                            'label': 'IYUU Token',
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
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron',
                                            'label': '执行周期',
                                            'placeholder': '0 0 0 ? *'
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
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'dead_seed_clean',
                                            'label': '清理本地文件缺失的死辅种(保留文件)'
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
                                            'model': 'dead_seed_protect_hours',
                                            'label': '死辅种清理保护期(小时)',
                                            'placeholder': '默认6，添加不足该时长的辅种不清理'
                                        }
                                    }
                                ]
                            },
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'multiple': True,
                                            'clearable': True,
                                            'model': 'downloaders',
                                            'label': '下载器',
                                            'items': [{"title": config.name, "value": config.name}
                                                      for config in DownloaderHelper().get_configs().values()]
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'clearable': True,
                                            'model': 'auto_downloader',
                                            'label': '主辅分离',
                                            'items': [{"title": config.name, "value": config.name}
                                                      for config in DownloaderHelper().get_configs().values()]
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'size',
                                            'label': '辅种体积大于(GB)',
                                            'placeholder': '只有大于该值的才辅种'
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
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'multiple': True,
                                            'model': 'sites',
                                            'label': '辅种站点',
                                            'items': site_options
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'site_request_limits',
                                            'label': '单站取种限频',
                                            'rows': 2,
                                            'placeholder': '* 3 12 40',
                                            'hint': '每行：站点ID或* 最小间隔秒数 每轮上限 滚动24小时上限。'
                                                    '留空沿用原策略。达限跳过，规则错误暂停取种，详见 README。',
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
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'nolabels',
                                            'label': '不辅种标签',
                                            'placeholder': '使用,分隔多个标签'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'labelsafterseed',
                                            'label': '辅种后增加标签',
                                            'placeholder': '使用,分隔多个标签,不填写则默认为(已整理,辅种)'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'categoryafterseed',
                                            'label': '辅种后增加分类',
                                            'placeholder': '设置辅种的种子分类'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'nopaths',
                                            'label': '不辅种数据文件目录',
                                            'rows': 3,
                                            'placeholder': '每一行一个目录'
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
                                    'md': 3
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'addhosttotag',
                                            'label': '将站点名添加到标签中',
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
                                            'model': 'skipverify',
                                            'label': '跳过校验(仅QB有效)',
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
                                            'model': 'auto_start',
                                            'label': '自动开始(跳过校验有效)',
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
                                            'model': 'auto_category',
                                            'label': '分类复用(仅QB有效)',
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
                                            'model': 'reuse_save_path',
                                            'label': '沿用原种路径(仅QB有效)',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'props': {
                            'style': {
                                'margin-top': '12px'
                            },
                        },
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
                                            'type': 'error',
                                            'variant': 'tonal'
                                        },
                                        'content': [
                                            {
                                                'component': 'span',
                                                'text': '注意：详细配置说明和注意事项请参考：'
                                            },
                                            {
                                                'component': 'a',
                                                'props': {
                                                    'href': 'https://github.com/jxxghp/MoviePilot-Plugins/tree/main/plugins.v2/iyuuautoseed/README.md',
                                                    'target': '_blank'
                                                },
                                                'content': [
                                                    {
                                                        'component': 'u',
                                                        'text': 'README'
                                                    }
                                                ]
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enabled": False,
            "skipverify": False,
            "onlyonce": False,
            "notify": False,
            "clearcache": False,
            "addhosttotag": False,
            "auto_category": False,
            "auto_start": False,
            "reuse_save_path": True,
            "cron": "",
            "dead_seed_protect_hours": 6,
            "dead_seed_clean": False,
            "token": "",
            "downloaders": [],
            "auto_downloader": "",
            "sites": [],
            "site_request_limits": "",
            "nopaths": "",
            "nolabels": "",
            "labelsafterseed": "",
            "categoryafterseed": "",
            "size": ""
        }

    def get_page(self) -> List[dict]:
        pass

    def __update_config(self):
        self.update_config({
            "enabled": self._enabled,
            "skipverify": self._skipverify,
            "onlyonce": self._onlyonce,
            "clearcache": self._clearcache,
            "cron": self._cron,
            "dead_seed_protect_hours": self._dead_protect_hours,
            "dead_seed_clean": self._dead_seed_clean,
            "token": self._token,
            "downloaders": self._downloaders,
            "auto_downloader": self._auto_downloader,
            "sites": self._sites,
            "site_request_limits": self._site_request_limits,
            "notify": self._notify,
            "nolabels": self._nolabels,
            "nopaths": self._nopaths,
            "labelsafterseed": self._labelsafterseed,
            "categoryafterseed": self._categoryafterseed,
            "addhosttotag": self._addhosttotag,
            "auto_category": self._auto_category,
            "auto_start": self._auto_start,
            "reuse_save_path": self._reuse_save_path,
            "size": self._size,
            "success_caches": self._success_caches,
            "error_caches": self._error_caches,
            "permanent_error_caches": self._permanent_error_caches,
        })

    def __persist_cache(self, force: bool = False) -> None:
        """缓存变更按节流即时落盘，运行中途被打断也不会把已记次数全部丢掉。"""
        if not getattr(self, "_config_loaded", False):
            # 未走 init_plugin 的实例（初始化前或单测里的裸实例）没有完整配置，跳过落盘
            return
        now = time.time()
        if not force and now - self._last_cache_save < self._cache_save_interval:
            return
        self._last_cache_save = now
        self.__update_config()

    def __load_seed_cache(self, raw) -> dict:
        """
        读入缓存，结构为 hash→{"expire": 到期时间, "tries": 已重试次数, "max": 次数上限, "last": 上次尝试时间}；
        expire 与 max 同为 0 表示永久不再请求，次数退避写入的条目 expire 恒为 0；
        __append_seed_cache 写出的简条目只有 expire 与 tries，同样按 expire 判断命中。

        旧版的 3 天退避条目按新规则从零计数，避免升级瞬间把退避中的种子直接判失效。
        """
        if not isinstance(raw, dict):
            return {}
        cache = {}
        for key, value in raw.items():
            if not isinstance(value, dict) or "expire" not in value:
                continue
            try:
                expire = float(value["expire"] or 0)
                tries = max(int(value.get("tries") or 0), 0)
                last = float(value.get("last") or 0)
            except (TypeError, ValueError):
                continue
            if "max" in value:
                try:
                    maxr = int(value["max"] or 0)
                except (TypeError, ValueError):
                    maxr = self._site_missing_max_retries
            elif expire == 0:
                # 旧格式的永久条目保持永久
                maxr, tries, last = 0, 0, 0.0
            else:
                maxr, tries, last = self._site_missing_max_retries, 0, 0.0
            cache[str(key)] = {"expire": expire, "tries": tries, "max": maxr, "last": last}
        return cache

    def __trim_seed_cache(self, cache: dict):
        """
        限制缓存条数，避免长期运行把配置缓存无限撑大。

        计数存在条目里，删除条目等于重置次数，所以只在超出上限时淘汰：
        先淘汰最早尝试过的退避条目，永久条目不参与，最后才按写入顺序淘汰。
        """
        if not cache:
            return
        overflow = len(cache) - self._seed_cache_max_items
        if overflow <= 0:
            return
        # 优先淘汰最早尝试过的退避条目，永久条目与旧格式条目不参与
        expiring = sorted(
            (float(entry.get("last") or 0), item)
            for item, entry in cache.items()
            if float(entry.get("last") or 0) > 0 and int(entry.get("max") or 1) > 0
        )
        for _, key in expiring[:overflow]:
            cache.pop(key, None)
        # 仍然超限时按写入顺序淘汰最早的，保证上限始终生效
        overflow = len(cache) - self._seed_cache_max_items
        if overflow > 0:
            for key in list(cache)[:overflow]:
                cache.pop(key, None)

    def __append_seed_cache(self, cache: dict, value: str):
        """
        写入本轮缓存，命中后本轮不再重复处理，跨轮清理由任务开始时的重置负责。

        :param cache: 目标缓存
        :param value: 种子 hash
        """
        if not value:
            return
        cache[value] = {"expire": 0.0, "tries": 0}
        self.__trim_seed_cache(cache)
        self.__persist_cache()

    @staticmethod
    def __cache_hit(cache: dict, value: str) -> bool:
        """判断缓存是否命中，过期条目视为未命中。"""
        if not value:
            return False
        entry = cache.get(value)
        if not entry:
            return False
        expire = entry.get("expire") or 0
        return not expire or expire > time.time()

    def __retry_blocked(self, info_hash: str) -> bool:
        """失败种子本轮是否跳过：已满次数、旧退避窗口未到，或距上次尝试不足最短间隔。"""
        entry = self._permanent_error_caches.get(info_hash)
        if not entry:
            return False
        try:
            maxr = int(entry.get("max") or 0)
            tries = int(entry.get("tries") or 0)
            last = float(entry.get("last") or 0)
            expire = float(entry.get("expire") or 0)
        except (TypeError, ValueError):
            return True
        if maxr <= 0:
            return True
        if expire and expire > time.time():
            # 旧版写入的绝对过期时间仍生效，过期后才按新规则重新计数
            return True
        if tries >= maxr:
            return True
        return bool(last) and time.time() - last < self._retry_min_gap

    def __write_retry(self, info_hash: str, tries: int, maxr: int) -> None:
        """写入失败重试条目：只记次数与上次尝试时间，不按绝对时间过期。"""
        if not info_hash:
            return
        self._permanent_error_caches[info_hash] = {
            "expire": 0.0, "tries": int(tries), "max": int(maxr), "last": time.time(),
        }
        self.__trim_seed_cache(self._permanent_error_caches)
        self.__persist_cache()

    def __register_seed_failure(self, info_hash: str, site_name: Optional[str], reason: str,
                                domain: str = "", dead: bool = False, detail: str = "",
                                context: str = "", site_based: bool = True) -> None:
        """
        记录一次取种失败，只看状态码、站点连接测试结果与尝试次数

        站点连接测试未通过或拿不到结果时整站不判，种子不进次数统计；站点确认可访问却取不到
        种子（含 404、返回网页、解析失败）按次数退避，满次数才判失效；5xx、429 与传输层失败
        只跳过本轮。判定不解读站点文案。

        :param info_hash: 目标种子 hash
        :param site_name: 站点名称，用于日志与通知
        :param reason: 宿主返回的失败原因，状态码从这里取，不被探测结果覆盖
        :param domain: 站点域名，用于站点可达性与整站停手
        :param dead: 调用方已确认该种子永远用不上（例如只回磁力链接）
        :param detail: 补充了站点原话的可读文案，只进日志
        :param context: 定位用的目标 hash、站点种子 id 与脱敏链接，只进日志
        :param site_based: 失败是否来自站点取种；下载器自身原因不走站点判定
        """
        self.fail += 1
        reason = (reason or "未返回原因").strip() or "未返回原因"
        # 判定串始终带上原始原因：调用方若只传探测页文案，状态码护栏不能丢
        text = (detail or "").strip()
        if reason not in text:
            text = f"{reason} {text}".strip()
        name = site_name or "未知站点"
        # 通知只放短标签，站点整页文案留在日志里
        brief = self.__reason_brief(text)
        self._failure_reasons.setdefault(brief, name)
        self._site_fail_counts[name] = int(self._site_fail_counts.get(name) or 0) + 1
        status = self.__torrent_status_code(reason)
        if dead:
            self.__mark_seed_dead(info_hash, f"{name} {brief}", context=context)
            return
        # 站点自身连不上就不判种子：连不上的站点说明不了任何种子的存亡
        if site_based and domain:
            healthy = self.__dict__.get("_site_healthy", {}).get(domain)
            if healthy is not True:
                # 未通过或拿不到结果都按站点不可用处理，整站本轮停手
                note = self.__dict__.get("_site_probe_note", {}).get(domain) or "无返回说明"
                self.__mark_site_down(domain, "server")
                self.__skip_round(info_hash, reason, name, context=context)
                logger.warning(f"{name} 站点连接测试未通过（{note}），"
                               f"本轮跳过该站剩余候选，不判失效 [{context}]")
                return
        if status in self._permanent_seed_error_codes:
            # 站点有应答说明站点活着；取不到即该种子在站点已不可用，复验后仍失败才永久
            self.__defer_seed(info_hash, reason, name, domain, context=context,
                              max_retries=self._site_missing_max_retries)
            return
        if status == 429 or (status and 500 <= status <= 599):
            # 限流与整站故障都会自行恢复，只跳过本轮，不计次数
            if status and 500 <= status <= 599:
                self.__note_site_failure(domain, site_wide=True)
            self.__skip_round(info_hash, reason, name, context=context)
            return
        if status in self._credential_status_codes:
            # 401/403 多来自 Cookie 失效、UA 或 Referer 限制，会连续命中整站，不判种子死
            self.__skip_round(info_hash, reason, name, credential_hint=True, context=context)
            if domain:
                self.__mark_site_down(domain, "credential")
                self._credential_sites.add(name)
            logger.warning(f"{name} 取种被拒（HTTP {status}），本轮跳过该站剩余候选")
            return
        if self.__transient_error(text):
            # 传输层失败可能出在本地，不计数
            self.__skip_round(info_hash, reason, name, context=context)
            return
        # 站点可访问却拿不到种子：首次判删，按次数复验，满次数判失效
        self.__defer_seed(info_hash, reason, name, domain, context=context,
                          max_retries=self._site_missing_max_retries)

    def __skip_round(self, info_hash: str, reason: str, name: str,
                     credential_hint: bool = False, context: str = "") -> None:
        """
        只在本轮跳过该种子，下一轮重新请求站点

        没有明确失效证据时一律不写跨轮缓存：站点拒绝下载、限额与流控都会自行恢复，
        同站能取到别的种子也不说明这个种子有问题。

        :param info_hash: 目标种子 hash
        :param reason: 站点返回的具体原因
        :param name: 站点名称
        :param credential_hint: 是否提示检查站点 Cookie 或下载链接配置
        :param context: 定位用的目标 hash、站点种子 id 与脱敏链接
        """
        self.__append_seed_cache(self._error_caches, info_hash)
        self.cached += 1
        hint = "，请检查站点 Cookie 与下载链接配置" if credential_hint else ""
        suffix = f" [{context}]" if context else ""
        logger.error(f"{name} 取种失败：{reason}（本轮跳过，下一轮重试{hint}）{suffix}")

    def __login_page_hit(self, site: dict, domain: str, seed: dict, url: str) -> None:
        """
        站点可访问却把取种请求打回登录页：按整站凭据问题处理，不判种子失效

        站点连接测试通过并不代表下载端点认这份 Cookie：浏览器仿真另有登录态、
        只校验 passkey 的适配器、Cookie 局部失效都会出现这种组合，登录页本身
        才是凭据失效的直接证据，此时这批种子的存亡站点还没给出任何结论。

        :param site: 站点配置
        :param domain: 站点域名
        :param seed: 当前 IYUU 种子信息
        :param url: 实际请求的取种链接
        """
        name = site.get("name") or domain or "未知站点"
        self.fail += 1
        self.__mark_site_down(domain, "credential")
        self._credential_sites.add(name)
        logger.warning(f"{name} 取种复核为登录页，本轮跳过该站剩余候选且不判定种子失效")
        self.__skip_round(seed.get("info_hash"), "站点返回登录页，Cookie 已失效或未生效",
                          name, credential_hint=True, context=self.__failure_context(seed, url))

    def __defer_seed(self, info_hash: str, reason: str, name: str, domain: str = "",
                     context: str = "", max_retries: Optional[int] = None) -> None:
        """
        站点可访问却拿不到种子：按次数退避，满次数判失效

        两次尝试之间至少间隔 _retry_min_gap，只挡窗口内的重复请求，不做固定时长等待。

        :param info_hash: 目标种子 hash
        :param reason: 站点返回的具体原因
        :param name: 站点名称
        :param domain: 站点域名
        :param context: 定位用的目标 hash、站点种子 id 与脱敏链接
        :param max_retries: 次数上限，默认 3
        """
        entry = self._permanent_error_caches.get(info_hash) or {}
        if "max" in entry and int(entry.get("max") or 0) <= 0:
            # 已永久失效的不再被后续失败改写成退避条目
            return
        prev = int(entry.get("tries") or 0)
        limit = int(max_retries or self._site_missing_max_retries)
        tries = prev + 1
        if tries >= limit:
            self.__mark_seed_dead(info_hash, f"{name} 取种失败：{reason}（第 {tries}/{limit} 次）",
                                  context=context)
            return
        self.__write_retry(info_hash, tries, limit)
        self.cached += 1
        suffix = f" [{context}]" if context else ""
        logger.error(f"{name} 取种失败：{reason}（第 {tries}/{limit} 次，待复验）{suffix}")



    def __transient_error(self, reason: str) -> bool:
        """判断是否为站点侧暂时异常：5xx 与传输层失败不代表种子失效。"""
        status = self.__torrent_status_code(reason)
        if status and 500 <= status <= 599:
            return True
        return any(marker in reason for marker in self._transient_markers)

    def __torrent_status_code(self, reason: str) -> Optional[int]:
        """取出宿主文案里的 HTTP 状态码，没有则返回 None。"""
        match = self._torrent_status_code_pattern.search(reason or "")
        return int(match.group(1)) if match else None

    @classmethod
    def __reason_brief(cls, text: str) -> str:
        """通知与样本用的短标签：优先只留状态码，其余压成一行短摘要。"""
        text = text or ""
        match = cls._torrent_status_code_pattern.search(text)
        if not match:
            # 探测文案里是 HTTP 200 这种写法，同样只留状态码，避免被长度截断成 HTTP 20
            match = re.search(r"HTTP\s*(\d{3})", text)
        if match:
            return f"HTTP {match.group(1)}"
        short = re.sub(r"「[^」]*」", "", text)
        short = re.sub(r"\b(?:text|application)/[a-z0-9.+-]+", "", short, flags=re.I)
        short = re.sub(r"\s+", " ", short).strip()
        return short[:24] or "取种失败"

    def __credential_error(self, reason: str) -> bool:
        """判断是否为确定性的凭据或配置错误，重试前无法自行恢复。"""
        return any(marker in (reason or "") for marker in self._credential_error_markers)

    def __mark_seed_dead(self, info_hash: str, detail: str, context: str = "") -> None:
        """
        写入跨轮失效缓存，之后不再请求站点，只有勾选清空缓存才会重新尝试

        :param info_hash: 目标种子 hash
        :param detail: 日志内容
        :param context: 定位用的目标 hash、站点种子 id 与脱敏链接
        """
        if not info_hash:
            return
        # 只跳过已永久失效的条目：退避中的条目仍要能被升级为永久
        existing = self._permanent_error_caches.get(info_hash) or {}
        if "max" in existing and int(existing.get("max") or 0) <= 0:
            return
        self._error_caches.pop(info_hash, None)
        self._permanent_error_caches[info_hash] = {
            "expire": 0.0, "tries": 0, "max": 0, "last": 0.0,
        }
        self.__trim_seed_cache(self._permanent_error_caches)
        self.__persist_cache()
        self.dead += 1
        samples = self.__dict__.setdefault("_dead_samples", [])
        if len(samples) < 3:
            samples.append(detail[:40])
        suffix = f" [{context}]" if context else ""
        logger.error(f"{detail}，不再重试{suffix}")

    def __touch_site_round_limit(self, domain: str) -> bool:
        """累加该站本轮请求数并判断是否超上限；超限只跳过本轮剩余候选，不跨轮、不判死。"""
        if not domain or not self._site_round_limit:
            return False
        count = int(self._site_round_counts.get(domain) or 0) + 1
        self._site_round_counts[domain] = count
        return count > self._site_round_limit

    def __mark_rate_limited(self, domain: str, message: str = "") -> None:
        """
        记下站点流控的冷却截止时间

        站点流控按时间窗口计，几十秒后自然恢复；长窗口交给本轮停站处理，不在这里截断，
        否则「1 小时后再试」会被当成两分钟窗口反复重试。
        """
        window = self._rate_limit_window
        matched = re.search(r"(\d+)\s*(?:秒|seconds?|s\b)", message or "", re.I)
        if matched:
            window = max(1, int(matched.group(1)))
        self._site_cooldown[domain] = time.time() + window

    def __site_cooldown_ready(self, domain: str) -> bool:
        """该站流控窗口是否已过；未过只跳过本轮，不原地等待，避免拖住整轮。"""
        until = self._site_cooldown.get(domain)
        if not until:
            return True
        if until <= time.time():
            self._site_cooldown.pop(domain, None)
            return True
        return False



    def __note_site_failure(self, domain: str, site_wide: bool = False) -> None:
        """
        记录一次站点层面失败，连续达到上限才在本轮停手

        该站本轮已经成功取过种时，单个失败不累计也不停站（只跳过它，不判种子失效）；
        整站级证据（如连续 5xx）不受此保护，否则站点中途故障会一直打到请求上限。

        :param domain: 站点域名，作为本轮计数键
        :param site_wide: 是否属于整站级证据，为 True 时忽略「本轮已成功取种」保护
        """
        if not domain or (domain in self._site_ok and not site_wide):
            return
        count = int(self._site_fail_streak.get(domain) or 0) + 1
        self._site_fail_streak[domain] = count
        if count < self._site_fail_streak_limit:
            logger.debug(f"{domain} 站点级失败累计 {count} 次，本轮继续尝试")
            return
        self.__mark_site_down(domain, "server")
        logger.warning(f"{domain} 站点级失败连续 {count} 次，本轮跳过该站剩余候选")

    def __mark_site_down(self, domain: str, category: str) -> None:
        """
        本轮停用该站并记下原因类别

        流控与限额自带窗口，只有凭据、整站故障与人机校验属于站点级证据；
        分开记类别才能让一次短限流不升级成跨轮熔断。

        :param domain: 站点域名
        :param category: credential、server、block 或 rate
        """
        if not domain:
            return
        reasons = self.__dict__.setdefault("_site_down_reason", {})
        self._site_down.add(domain)
        reasons.setdefault(domain, category)

    def __site_held(self, domain: str) -> bool:
        """该站是否仍在跨轮熔断区间内；区间结束当轮自动放行。"""
        hold_until = self.__dict__.setdefault("_site_hold_until", {})
        until = hold_until.get(domain)
        if not until:
            return False
        if until > int(getattr(self, "_round_seq", 0)):
            return True
        hold_until.pop(domain, None)
        return False

    def __escalate_site_failures(self) -> None:
        """
        按连续失败轮数给站点加熔断，别让坏站点每轮都撞一次

        连续 3 轮整站失败后跳过后续 1 轮，此后每多一轮翻倍、最多 8 轮；
        区间结束当轮放行，成功即清零，失败继续加倍。同一段连续失败只提醒一次。
        按轮而非按时长，任务间隔再长也不会让熔断在间隙里过期。
        """
        fail_rounds = self.__dict__.setdefault("_site_fail_rounds", {})
        hold_until = self.__dict__.setdefault("_site_hold_until", {})
        alerted = self.__dict__.setdefault("_site_alerted", set())
        notices = self.__dict__.setdefault("_hold_notices", [])
        for domain in sorted(self._site_down):
            if self._site_down_reason.get(domain, "credential") not in ("credential", "server", "block"):
                continue
            rounds = int(fail_rounds.get(domain) or 0) + 1
            fail_rounds[domain] = rounds
            if rounds < self._site_hold_after_rounds:
                continue
            hold = min(1 << (rounds - self._site_hold_after_rounds), self._site_hold_skip_max)
            hold_until[domain] = int(getattr(self, "_round_seq", 0)) + hold + 1
            if domain in alerted:
                continue
            alerted.add(domain)
            notices.append(f"{domain}（连续 {rounds} 轮，跳过后续 {hold} 轮）")
        if notices:
            logger.warning("站点连续失败已暂停请求：" + "、".join(notices))

    def __clear_site_failure(self, domain: str) -> None:
        """该站成功取种后清零连续失败计数与熔断区间。"""
        if domain:
            self._site_fail_streak.pop(domain, None)
            self.__dict__.setdefault("_site_fail_rounds", {}).pop(domain, None)
            self.__dict__.setdefault("_site_hold_until", {}).pop(domain, None)
            self.__dict__.setdefault("_site_alerted", set()).discard(domain)

    def __probe_failure_reason(self, url: Optional[str], site: dict,
                               use_cookie: bool, fallback: str = "") -> str:
        """
        失败后按同一地址再取一次响应前缀，把站点原话变成可读原因

        返回内容只用于日志、通知与文案类判定，调用方不得用它替换原始失败原因，
        否则宿主给出的状态码会被探测结果的 HTTP 前缀覆盖，分类全部失效。
        """
        if not self._probe_reason or not url:
            return fallback
        try:
            request = RequestUtils(cookies=site.get("cookie") if use_cookie else None,
                                   ua=self.__site_ua(site),
                                   timeout=self._probe_timeout,
                                   proxies=settings.PROXY if site.get("proxy") else None)
            status, content_type, body = self.__read_head(request, url)
        except Exception:
            return fallback
        if not status:
            return fallback
        head = f"HTTP {status}" + (f" {content_type}" if content_type else "")
        body = self.__sanitize_reason(body)
        return f"{head}「{body}」" if body else head

    def __read_head(self, request: RequestUtils, url: str) -> Tuple[int, str, str]:
        """流式读响应前缀，避免站点返回超大页面时白读整个正文。"""
        stream = getattr(request, "get_stream", None)
        if not stream:
            res = request.get_res(url)
            if not res:
                return 0, "", ""
            content_type = (res.headers.get("Content-Type") or "").split(";")[0].strip()
            return res.status_code, content_type, (res.text or "")[:self._probe_bytes]
        with stream(url) as res:
            if res is None:
                return 0, "", ""
            # httpx 响应用 iter_bytes，宿主这里的 requests.Response 只有 iter_content
            iterator = (res.iter_bytes() if hasattr(res, "iter_bytes")
                        else res.iter_content(chunk_size=2048))
            chunks, size = [], 0
            for chunk in iterator:
                if not chunk:
                    continue
                chunks.append(chunk)
                size += len(chunk)
                if size >= self._probe_bytes:
                    break
            content_type = (res.headers.get("Content-Type") or "").split(";")[0].strip()
            return res.status_code, content_type, b"".join(chunks).decode("utf-8", "ignore")

    @classmethod
    def __sanitize_reason(cls, text: str) -> str:
        """取正文里最像原因的一段并脱敏：JSON message 优先，其次错误关键词附近。"""
        text = text or ""
        if cls._cf_challenge_pattern.search(text):
            return cls._cf_challenge_reason
        message = re.search(r'"(?:message|msg|error)"\s*:\s*"([^"]{1,200})"', text, flags=re.I)
        if message:
            return cls.__clean_reason(message.group(1))
        text = re.sub(r"<script.*?</script>|<style.*?</style>|<!--.*?-->", " ", text,
                      flags=re.S | re.I)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
        hint = cls._reason_hint_pattern.search(text)
        if hint:
            return cls.__clean_reason(text[max(0, hint.start() - 10):][:cls._probe_max_chars])
        return cls.__clean_reason(text)

    @classmethod
    def __clean_reason(cls, text: str) -> str:
        """抹掉链接里的凭证与长 hash，再按展示长度截断。"""
        text = re.sub(r"(?i)(passkey|torrent_pass|authkey|downhash|sign|credential)=[^&\s\"'<>]+",
                      r"\1=<redacted>", text or "")
        text = re.sub(r"[0-9a-fA-F]{32,40}", "<redacted>", text)
        return text[:cls._probe_max_chars]

    @classmethod
    def __mask_link(cls, url: str) -> str:
        """只留路径与查询串、凭据值抹掉：能看出种子 id 是否为空，又不带出主机与凭证。"""
        masked = re.sub(
            r"(?i)((?:passkey|torrent_pass|authkey|downhash|sign|credential|rsskey|uid"
            r"|token|apikey|api_key|auth|key)=)[^&\s\"']*",
            r"\1<masked>", url or "")
        masked = re.sub(r"(?i)(/dl/[^/?#\s]+/)[^/?#\s]+", r"\1<masked>", masked)
        masked = re.sub(r"(?i)^(?:https?:)?//[^/]+", "", masked)
        return masked[:180]

    @classmethod
    def __failure_context(cls, seed: dict, url: str = "") -> str:
        """取种失败日志的定位信息：目标 hash、站点种子 id 与脱敏后的请求链接。"""
        parts = []
        if seed.get("info_hash"):
            parts.append(f"target={seed.get('info_hash')}")
        if seed.get("torrent_id"):
            parts.append(f"tid={seed.get('torrent_id')}")
        if url:
            parts.append(f"url={cls.__mask_link(url)}")
        return " ".join(parts)

    def __skip(self, reason: str, site: str = "") -> None:
        """跳过一条候选并按原因归类，通知按实际分布输出而不是固定文案。"""
        self.skipped += 1
        reasons = self.__dict__.setdefault("_skip_reasons", {})
        reasons[reason] = int(reasons.get(reason) or 0) + 1
        if site:
            site_reasons = self.__dict__.setdefault("_site_skips", {}).setdefault(site, {})
            site_reasons[reason] = int(site_reasons.get(reason) or 0) + 1

    def __skip_site(self, reason: str, site: str) -> bool:
        """记一次站点跳过，返回是否该站该原因本轮的首次命中。"""
        site = site or "未知站点"
        self.__skip(reason, site)
        site_reasons = (self.__dict__.get("_site_skips") or {}).get(site) or {}
        return site_reasons.get(reason) == 1

    def __repeat_skip_log_ready(self, site: str) -> bool:
        """同站同因非首次命中时按间隔节流，返回是否该补一条实时日志。"""
        now = time.time()
        marks = self.__dict__.setdefault("_repeat_skip_logs", {})
        if now - float(marks.get(site) or 0.0) < self._repeat_skip_log_interval:
            return False
        marks[site] = now
        return True

    @classmethod
    def __probe_worthwhile(cls, reason: str) -> bool:
        """宿主已给出确定结论或网络层失败时不再多打一次请求。"""
        text = (reason or "").lower()
        match = cls._torrent_status_code_pattern.search(text)
        if match and (int(match.group(1)) in cls._credential_status_codes or int(match.group(1)) >= 500):
            return False
        return not any(marker in text for marker in
                       ("无法打开链接", "connection", "timeout", "超时", "info_hash 不一致",
                        "站点限流", "站点流控"))

    @classmethod
    def __maybe_decompress(cls, raw: bytes) -> bytes:
        """按魔数解压 body 级压缩，最多两层；解不开原样返回。"""
        for _ in range(2):
            head = raw[:4]
            try:
                if head[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                elif head[:3] == b"BZh":
                    raw = bz2.decompress(raw)
                elif head == b"\x28\xb5\x2f\xfd":
                    import zstandard
                    raw = zstandard.ZstdDecompressor().decompress(raw, max_output_size=64 << 20)
                else:
                    break
            except Exception:
                break
        return raw

    @classmethod
    def __looks_like_error_page(cls, raw: bytes) -> bool:
        """明显是网页、JSON 或空响应时才判定站点没给种子。"""
        data = cls.__maybe_decompress(raw or b"")
        if not data:
            return True
        head = data[:4096].lstrip().lower()
        return head.startswith((b"<!doctype", b"<html", b"<?xml", b"{", b"["))

    @classmethod
    def __looks_like_login_page(cls, raw: bytes) -> bool:
        """复核内容有密码输入框且没有已登录标记才算打回登录页，判据与宿主站点连接测试同源。"""
        if not raw:
            return False
        try:
            html = etree.HTML(cls.__maybe_decompress(raw).decode("utf-8", "ignore"))
            if html is None or not html.xpath(cls._login_form_xpath):
                return False
            return not any(html.xpath(xpath) for xpath in cls._logged_in_xpaths)
        except Exception:
            return False

    def __refetch_torrent(self, url: str, site: dict, use_cookie: bool) -> Optional[bytes]:
        """宿主解析失败后按同一地址重取一次完整内容，用于区分错误页与可解析内容。"""
        if not url:
            return None
        try:
            request = RequestUtils(cookies=site.get("cookie") if use_cookie else None,
                                   ua=self.__site_ua(site), timeout=self._probe_timeout,
                                   proxies=settings.PROXY if site.get("proxy") else None)
            res = request.get_res(url)
            if not res or res.status_code != 200:
                return None
            return (res.content or b"")[:self._refetch_max_bytes] or None
        except Exception:
            return None

    def __site_healthy(self, site: dict, domain: str) -> Optional[bool]:
        """
        站点自身连接测试，含 API 站专属接口；每站每轮只测一次

        返回 True 可访问、False 不可访问；检测本身不可用时返回 None，调用方按不可访问处理。

        :param site: 站点配置，含 cookie、ua、proxy
        :param domain: 站点域名，作为本轮缓存键
        """
        cache = self.__dict__.setdefault("_site_healthy", {})
        if domain in cache:
            return cache[domain]
        notes = self.__dict__.setdefault("_site_probe_note", {})
        ok: Optional[bool] = None
        last_error: Optional[Exception] = None
        url = (site.get("url") or site.get("domain") or "").strip()
        if url:
            try:
                from app.chain.site import SiteChain
            except Exception as exc:
                notes[domain] = f"导入失败 {type(exc).__name__}"
                logger.debug(f"{domain} 站点连接测试不可用：{type(exc).__name__}")
                SiteChain = None
            # 测试本身异常时再试一次，避免一次偶发失败就把站点判成不可达
            for attempt in range(2 if SiteChain else 0):
                try:
                    status, message = SiteChain().test(url)
                    ok = bool(status)
                    notes[domain] = (str(message or "").strip() or "无返回说明")[:80]
                    break
                except Exception as exc:
                    last_error = exc
                    notes[domain] = f"{type(exc).__name__}: {exc}"[:80]
                    if attempt == 0:
                        logger.debug(f"{domain} 站点连接测试异常，重试一次：{type(exc).__name__}")
            if ok is None:
                logger.debug(f"{domain} 站点连接测试无法给出结果：{notes.get(domain)}")
        cache[domain] = ok
        return ok

    def __resolve_precheck_site(self, raw_domain: str, sid: Any, sites_helper: Any) -> tuple:
        """
        把 IYUU 入口域名解析成本机站点及其规范域名，供预检缓存键复用

        :param raw_domain: IYUU 站点入口域名
        :param sid: IYUU 站点 ID
        :param sites_helper: 站点助手
        :return: (规范域名, 站点配置)；无法匹配或不在勾选范围时返回 (None, None)
        """
        site_info = sites_helper.get_indexer(raw_domain)
        domain = raw_domain
        if not site_info or not site_info.get("url"):
            # 域名对不上时按 IYUU 站点信息兜底，与取种分支同口径
            site_info = self.__get_site_by_iyuu(sid, sites_helper)
            if site_info and site_info.get("url"):
                domain = StringUtils.get_url_domain(
                    site_info.get("domain") or site_info.get("url"))
        if not site_info or not site_info.get("url"):
            return None, None
        if self._sites and site_info.get("id") not in self._sites:
            return None, None
        return domain, site_info

    def __precheck_sites(self, seed_list: dict) -> None:
        """
        批前站点连通性预检：本批涉及的站点各测一次，不可达的整站本轮跳过

        预检结果写入站点健康缓存与停站集合，后续取种直接短路，不再逐种子撞同一面墙。

        :param seed_list: IYUU 返回的 hash → torrent 列表
        """
        if not seed_list:
            return
        started = time.time()
        sites_helper = SitesHelper()
        known = self.__dict__.setdefault("_site_domain_map", {})
        pending: dict = {}
        for seed_info in seed_list.values():
            if not seed_info:
                continue
            items = seed_info.get("torrent")
            if not isinstance(items, list):
                items = [items]
            for seed in items:
                if not isinstance(seed, dict):
                    continue
                site_url, _ = self.iyuu_helper.get_torrent_url(seed.get("sid"))
                if not site_url:
                    continue
                raw_domain = StringUtils.get_url_domain(site_url)
                if not raw_domain:
                    continue
                if raw_domain not in known:
                    known[raw_domain] = self.__resolve_precheck_site(
                        raw_domain, seed.get("sid"), sites_helper)
                domain, site_info = known[raw_domain]
                if (not domain or not site_info or domain in pending
                        or domain in self._site_healthy or domain in self._site_down
                        or self.__site_held(domain)):
                    continue
                pending[domain] = site_info
        if not pending:
            # 本批站点本轮都测过，直接复用结果，不再重复探测也不再刷日志
            return
        down_notices = self.__dict__.setdefault("_precheck_down", set())
        new_down: set = set()
        if self.__dict__.get("_precheck_announced"):
            logger.debug(f"站点连通性预检：新增 {len(pending)} 个站点 ...")
        else:
            self._precheck_announced = True
            logger.info(f"站点连通性预检：{len(pending)} 个站点 ...")
        probed = 0
        skipped = 0
        limited = 0
        for domain, site_info in pending.items():
            if self._event.is_set():
                return
            name = site_info.get("name") or domain
            if self.__site_held(domain) or domain in self._site_down or not self.__site_cooldown_ready(domain):
                skipped += 1
                continue
            # 达限时只允许本地缓存命中，预检也不应向该站发请求。
            _, _, cache_only_reason = self.__site_budget_status(site_info, domain)
            if cache_only_reason:
                limited += 1
                continue
            probed += 1
            if self.__site_healthy(site_info, domain) is not True:
                note = self.__dict__.get("_site_probe_note", {}).get(domain) or "无返回说明"
                self.__mark_site_down(domain, "server")
                down_notices.add(name)
                new_down.add(name)
                logger.warning(f"{name} 预检未通过（{note}），本轮跳过该站全部种子")
        spent = time.time() - started
        if new_down:
            logger.info(f"预检完成：{len(new_down)} 站不可达，已整站跳过（耗时 {spent:.1f} 秒）")
        elif probed:
            suffix = f"，{skipped} 站冷却中跳过" if skipped else ""
            if limited:
                suffix += f"，{limited} 站仅查缓存"
            logger.info(f"预检完成：{probed} 站均可达{suffix}（耗时 {spent:.1f} 秒）")
        else:
            logger.debug(f"预检完成：{skipped + limited} 站冷却中或已跳过，未探测（耗时 {spent:.1f} 秒）")

    def auto_seed(self):
        """
        开始辅种
        """
        if not self._round_lock.acquire(blocking=False):
            logger.info("已有辅种任务运行中，跳过重复触发")
            return
        try:
            self._site_budget = None
            self.__run_auto_seed()
        finally:
            self._round_lock.release()

    def __run_auto_seed(self):
        """
        所有下载器和批次共用同一轮的站点预算。
        """
        if not self.iyuu_helper or self._request_rules is None:
            return
        services = self.service_infos
        if not services:
            return
        logger.info("开始辅种任务 ...")
        # 站点清单每次任务重拉，IYUU 更新站点地址后无需重载插件
        self.iyuu_helper.reset_sites()
        # 只上报本机已配置的站点，未维护的站点即便上报也取不到种
        self.iyuu_helper.set_report_sids(self.__report_sids())
        # 端点失败、rsskey 与 passkey 缓存只在单次任务内有效，避免一次失败固化为长期失败
        self._api_bases = {key: value for key, value in self._api_bases.items() if isinstance(value, str)}
        self._rss_keys = {}
        self._passkeys = {}
        # 暂态失败同样每轮重开，站点恢复后就能重试；确认失效的种子仍留在永久桶
        self._error_caches = {}
        self._iyuu_aborted = False
        self._abort_reason = None
        # 可恢复失败容忍次数每轮清零，避免跨轮累积到直接中止
        self._iyuu_soft_fails = 0
        self._skip_reasons = {}
        self._site_skips = {}
        self._repeat_skip_logs = {}
        self._site_round_counts = {}
        # 站点要求的等待时间可能跨轮，下一轮预检也要遵守尚未到期的窗口。
        now = time.time()
        self._site_cooldown = {domain: until for domain, until in self._site_cooldown.items() if until > now}
        # 站点连接测试结果按轮缓存，每站每轮最多测一次
        self._site_healthy = {}
        self._site_domain_map = {}
        self._site_probe_note = {}
        self._precheck_down = set()
        self._precheck_announced = False
        self._fallback_stats_logged = False
        self._site_down = set()
        self._site_down_reason = {}
        self._dead_samples = []
        self._hold_notices = []
        self.__dict__.setdefault("_site_fail_rounds", {})
        self.__dict__.setdefault("_site_hold_until", {})
        self.__dict__.setdefault("_site_alerted", set())
        self._round_seq = int(getattr(self, "_round_seq", 0)) + 1
        self._site_fail_streak = {}
        self._site_ok = set()
        self._credential_sites = set()
        self._failure_reasons = {}
        self._site_fail_counts = {}

        # 计数器初始化
        self.total = 0
        self.realtotal = 0
        self.success = 0
        self.exist = 0
        self.fail = 0
        self.cached = 0
        self.dead = 0
        self.skipped = 0
        # 扫描下载器辅种
        for service in services.values():
            if self._iyuu_aborted:
                logger.warning("IYUU 接口异常，剩余下载器本轮跳过 ...")
                break
            downloader = service.name
            downloader_obj = service.instance
            logger.info(f"开始扫描下载器 {downloader} ...")
            # 获取下载器中已完成的种子
            torrents = downloader_obj.get_completed_torrents()
            if torrents:
                logger.info(f"下载器 {downloader} 已完成种子数：{len(torrents)}")
            else:
                logger.info(f"下载器 {downloader} 没有已完成种子")
                continue
            hash_strs = []
            # 当前下载器中所有已完成种子
            completed_hashes_downloader = set()
            for torrent in torrents:
                if self._event.is_set():
                    logger.info(f"辅种服务停止")
                    return
                # 获取种子hash
                hash_str = self.__get_hash(torrent=torrent, dl_type=service.type)
                completed_hashes_downloader.add(hash_str)
                # 记录种子名称，站点 API 按标题换取下载凭证时使用
                torrent_name = self.__get_torrent_name(torrent=torrent, dl_type=service.type)
                if hash_str and torrent_name:
                    self._hash_names[hash_str] = torrent_name
                if self.__cache_hit(self._error_caches, hash_str) \
                        or self.__retry_blocked(hash_str):
                    logger.info(f"种子 {hash_str} 辅种失败且暂不重试，跳过 ...")
                    continue
                save_path = self.__get_save_path(torrent=torrent, dl_type=service.type)

                if self._nopaths and save_path:
                    # 过滤不需要转移的路径
                    nopath_skip = False
                    for nopath in self._nopaths.split('\n'):
                        if os.path.normpath(save_path).startswith(os.path.normpath(nopath)):
                            logger.info(f"种子 {hash_str} 保存路径 {save_path} 不需要辅种，跳过 ...")
                            nopath_skip = True
                            break
                    if nopath_skip:
                        continue

                # 获取种子标签
                torrent_labels = self.__get_label(torrent=torrent, dl_type=service.type)
                if torrent_labels and self._nolabels:
                    is_skip = False
                    for label in self._nolabels.split(','):
                        if label in torrent_labels:
                            logger.info(f"种子 {hash_str} 含有不辅种标签 {label}，跳过 ...")
                            is_skip = True
                            break
                    if is_skip:
                        continue
                # 体积排除辅种
                torrent_size = self.__get_torrent_size(torrent=torrent, dl_type=service.type) / 1024 / 1024 / 1024
                if self._size and torrent_size < self._size:
                    logger.info(f"种子 {hash_str} 大小:{torrent_size:.2f}GB，小于设定 {self._size}GB，跳过 ...")
                    continue
                # 拆包种子排除辅种：availability 是网络侧副本数，孤本常年为 0，不能用来判本地完整性
                if service.type == "qbittorrent" and torrent.total_size != torrent.completed:
                    logger.info(f"种子 {hash_str} 完成字节数与总体积不一致，跳过 ...")
                    continue
                category = self.__get_category(torrent=torrent, dl_type=service.type) if self._auto_category else None
                hash_strs.append({
                    "hash": hash_str,
                    "save_path": save_path,
                    "category": category or self._categoryafterseed
                })
            if hash_strs:
                # 失败过的排到队尾，限额小的站点也能先轮到新种子，避免同一批永远占前面
                hash_strs.sort(key=lambda item: 1 if self._permanent_error_caches.get(item["hash"]) else 0)
                logger.info(f"总共需要辅种的种子数：{len(hash_strs)}")
                # 分组处理，减少 IYUU API 请求次数
                chunk_size = 50
                total_batches = (len(hash_strs) + chunk_size - 1) // chunk_size
                stats = {"batches": 0, "queried": 0, "returned": 0, "empty": 0}
                success_before, skipped_before = self.success, self.skipped
                last_tick = time.time()
                for i in range(0, len(hash_strs), chunk_size):
                    if self._iyuu_aborted:
                        logger.warning(f"IYUU 接口异常，{downloader} 剩余批次本轮跳过 ...")
                        break
                    # 切片操作
                    chunk = hash_strs[i:i + chunk_size]
                    # 处理分组
                    batch = self.__seed_torrents(hash_strs=chunk,
                                                 service=service,
                                                 completed_hashes_downloader=completed_hashes_downloader,
                                                 batch_index=i // chunk_size + 1,
                                                 batch_total=total_batches) or {}
                    stats["batches"] += 1
                    stats["queried"] += len(chunk)
                    stats["returned"] += int(batch.get("returned") or 0)
                    stats["empty"] += int(batch.get("empty") or 0)
                    if time.time() - last_tick >= self._progress_heartbeat_seconds:
                        logger.info(f"辅种进度：第 {i // chunk_size + 1}/{total_batches} 批")
                        last_tick = time.time()
                if self._iyuu_aborted:
                    # 接口异常时不再补发校验，交给下一轮
                    break
                # 触发校验检查
                logger.info(f"下载器 {downloader} 辅种完成：{stats['batches']} 批 / {stats['queried']} 个种子，"
                            f"IYUU 返回 {stats['returned']} 条，空批 {stats['empty']}，"
                            f"成功 {self.success - success_before}，跳过 {self.skipped - skipped_before}")
                self.check_recheck()
            else:
                logger.info(f"没有需要辅种的种子")

        # 轮末结算站点级失败，给出跨轮熔断
        self.__escalate_site_failures()
        # 轮末把逐候选跳过收成一条汇总
        self.__log_skip_summary()
        # 保存缓存
        self.__persist_cache(force=True)
        # 发送消息
        result = self.__build_result_message()
        if result:
            self.post_message(mtype=NotificationType.SiteMessage, title=result[0], text=result[1])
        logger.info("辅种任务执行完成")

    def __log_skip_summary(self) -> None:
        """轮末把逐候选跳过收成一条日志：原因给总数，站点跳过按站给合计与明细。"""
        if not self.skipped:
            return
        reasons = self.__dict__.get("_skip_reasons") or {}
        site_skips = self.__dict__.get("_site_skips") or {}
        site_totals: Dict[str, int] = {}
        for site_reasons in site_skips.values():
            for reason, count in site_reasons.items():
                site_totals[reason] = site_totals.get(reason, 0) + count
        parts = [f"{reason} {count}" for reason, count in
                 sorted(((r, c) for r, c in reasons.items() if r not in site_totals),
                        key=lambda item: -item[1])]
        if site_skips:
            sites = []
            for site, site_reasons in sorted(site_skips.items(),
                                             key=lambda item: -sum(item[1].values())):
                detail = "、".join(f"{reason} {count}" for reason, count in
                                   sorted(site_reasons.items(), key=lambda item: -item[1]))
                sites.append(f"{site} {sum(site_reasons.values())}（{detail}）")
            parts.append("按站点：" + "；".join(sites))
        logger.info(f"本轮跳过候选 {self.skipped} 条" + (f"：{'；'.join(parts)}" if parts else ""))

    def __build_result_message(self) -> Optional[Tuple[str, str]]:
        """组装轮末通知文案：返回 (标题, 正文)，无需发送时返回 None。"""
        if not self._notify:
            return None
        # 全站预检未通过时没有任何取种结果，仍要发一条，否则整轮静默看起来像没运行
        if not (self.success or self.fail or self._iyuu_aborted or self._precheck_down
                or getattr(self, "_iyuu_soft_fails", 0)):
            return None
        title = "【IYUU自动辅种任务中止】" if self._iyuu_aborted else "【IYUU自动辅种任务完成】"
        text = (f"服务器返回可辅种总数：{self.total}\n"
                f"实际可辅种数：{self.realtotal}\n"
                f"已存在：{self.exist}\n"
                f"成功：{self.success}\n"
                f"失败：{self.fail}（其中 {self.dead} 条判定失效，"
                f"{self.cached} 条待重试）")
        if self.skipped:
            reasons = self.__dict__.get("_skip_reasons") or {}
            detail = "、".join(f"{name} {count}" for name, count in
                               sorted(reasons.items(), key=lambda item: -item[1]))
            text += f"\n跳过：{self.skipped} 条" + (f"（{detail}）" if detail else "")
        if getattr(self, "_precheck_down", None):
            names = "、".join(sorted(self._precheck_down))
            text += f"\n站点连通性预检未通过：{names}（本轮跳过该站）"
        if self._credential_sites:
            names = "、".join(sorted(self._credential_sites))
            text += f"\n站点取种被拒或链接获取失败：{names}（请检查站点 Cookie、apikey 与下载链接配置）"
        if self._iyuu_aborted:
            reasons = {
                "auth": "本轮因 IYUU 鉴权失败中止，请检查插件内的 IYUU 令牌",
                "api": "本轮因 IYUU 接口异常中止，下一轮会重试",
                "soft": "本轮因 IYUU 接口连续抖动超过容忍次数（2 次）中止，下一轮会重试",
            }
            text += "\n" + reasons.get(self._abort_reason, reasons["api"])
        elif getattr(self, "_iyuu_soft_fails", 0):
            # 抖动被容忍时整轮可能一个结果都没有，补一行说明，避免看起来像没运行
            text += f"\nIYUU 接口抖动 {self._iyuu_soft_fails} 次，已跳过对应批次，本轮其余批次继续"
        if self._site_fail_counts:
            items = sorted(self._site_fail_counts.items(), key=lambda item: -item[1])
            text += "\n失败站点分布：" + "、".join(f"{name} {count}" for name, count in items)
        if self._failure_reasons:
            samples = list(self._failure_reasons.items())[:3]
            text += "\n失败原因示例：" + "、".join(f"{reason}（{name}）"
                                            for reason, name in samples)
        if getattr(self, "_dead_samples", None):
            text += "\n判定失效示例：" + "；".join(self._dead_samples)
        if getattr(self, "_hold_notices", None):
            text += "\n站点连续失败已暂停请求：" + "、".join(self._hold_notices)
        return title, text

    def check_recheck(self):
        """
        定时检查下载器中种子是否校验完成，校验完成且完整的自动开始辅种
        """
        if not self._recheck_torrents:
            return
        if self._is_recheck_running:
            return
        self._is_recheck_running = True
        try:
            auto_service = self.auto_service_info if self._auto_downloader else None
            if auto_service:
                # 检查指定下载器
                self.check_recheck_service(auto_service)
                return
            # 未配置主辅分离或该下载器暂不可用时回退检查全部下载器，避免校验队列停摆
            services = self.service_infos
            if not services:
                return
            for service in services.values():
                # 需要检查的种子
                self.check_recheck_service(service)
        finally:
            self._is_recheck_running = False

    def check_recheck_service(self, service: ServiceInfo):
        """
        检查指定下载器中种子是否校验完成，校验完成且完整的自动开始辅种
        """
        # 需要检查的种子
        downloader = service.name
        downloader_obj = service.instance
        pending = self._recheck_torrents.get(downloader)
        if not pending:
            return
        logger.info(f"开始检查下载器 {downloader} 的校验任务 ...")
        # 辅种仍可能并行追加任务，本轮只查询和更新取到的这段队列。
        queried = pending.copy()
        torrents, error = downloader_obj.get_torrents(ids=queried)
        if error or torrents is None:
            logger.info(f"下载器 {downloader} 查询校验任务失败，将在下次继续查询 ...")
            return
        if torrents:
            queried_hashes = set(queried)
            can_seeding_torrents = []
            finished = set()
            need_recheck_torrents = []
            for torrent in torrents:
                # 获取种子hash
                hash_str = self.__get_hash(torrent=torrent, dl_type=service.type)
                if hash_str not in queried_hashes:
                    continue
                if self.__can_seeding(torrent=torrent, dl_type=service.type):
                    # 暂停做种也可能只完成了勾选的文件。未确认整种完整时留队，不按已做种出队。
                    if service.type == "qbittorrent" and not self.__qb_recheck_complete(torrent, downloader_obj):
                        continue
                    can_seeding_torrents.append(hash_str)
                elif self.__is_seeding(torrent=torrent, dl_type=service.type):
                    # 已在做种，无需再校验或开始，出队避免队列只增不减
                    finished.add(hash_str)
                elif (service.type == "qbittorrent"
                      and torrent.get("state") in ("stoppedDL", "pausedDL")
                      and not torrent.get("progress")
                      and hash_str not in self._auto_rechecked):
                    # qBittorrent 5.3+ 的 WebAPI 移除了 skip_checking 参数，
                    # 跳过校验添加的种子不再被标记为已完成，而是停在未校验状态；
                    # 此处主动补发一次校验，校验完成后即可自动开始辅种
                    need_recheck_torrents.append(hash_str)
            if can_seeding_torrents:
                logger.info(f"共 {len(can_seeding_torrents)} 个任务校验完成，开始辅种 ...")
                if downloader_obj.start_torrents(ids=can_seeding_torrents) is False:
                    logger.warning(f"下载器 {downloader} 启动辅种失败，将在下次重试")
                else:
                    finished.update(can_seeding_torrents)
            if finished:
                pending[:len(queried)] = [h for h in queried if h not in finished]
            if need_recheck_torrents:
                logger.info(f"共 {len(need_recheck_torrents)} 个任务未校验，自动补发校验 ...")
                if downloader_obj.recheck_torrents(ids=need_recheck_torrents) is False:
                    logger.warning(f"下载器 {downloader} 补发校验失败，将在下次重试")
                else:
                    self._auto_rechecked.update(need_recheck_torrents)
        else:
            logger.info(f"下载器 {downloader} 中已不存在本轮查询的校验任务，移出队列 ...")
            del pending[:len(queried)]

    @staticmethod
    def __local_content_exists(path: str) -> Optional[bool]:
        """只把明确的路径不存在判为缺失。无权访问、I/O 异常和符号链接均不作判断。"""
        try:
            mode = os.stat(path, follow_symlinks=False).st_mode
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return None
        return True if stat.S_ISREG(mode) or stat.S_ISDIR(mode) else None

    def __clean_dead_cross_seeds(self):
        """
        周期巡检死辅种：本插件添加的辅种若本地文件已缺失，删除任务（保留文件）。
        背景：辅种沿用原种保存路径共享文件，原种被其它插件/手动连文件删除后，
        辅种可能长期停留在 stalledUP（无 peer 读盘故 qB 不报 missingFiles）或 stoppedDL，
        校验队列只关注 progress/state 不查盘，无法发现此类死种，导致堆积与虚假做种数。
        仅清理超过保护期、完整匹配辅种标签且同目录仍有其他可见辅种的缺失任务。
        若下载路径未挂载或整目录不可见，保留任务；删除请求始终保留文件。
        注意：不可用 recheck 代替查盘——暂停态 recheck 缺文件仅转 stoppedDL，
        运行态 recheck 会触发重新下载。
        """
        if not self._enabled or not self._labelsafterseed or not self._dead_seed_clean:
            return
        seed_labels = {label.strip() for label in self._labelsafterseed.split(",") if label.strip()}
        if not seed_labels:
            return
        protect_seconds = float(self._dead_protect_hours or 6) * 3600
        cutoff = time.time() - protect_seconds
        services = self.service_infos
        if not services:
            return
        for service in services.values():
            downloader_obj = service.instance
            # 仅 qB 提供这里依赖的 content_path 和 added_on。
            if service.type != "qbittorrent" or not downloader_obj:
                continue
            torrents, error = downloader_obj.get_torrents(tags=list(seed_labels))
            if error or not torrents:
                continue
            visible_by_dir = {}
            missing = {}
            for torrent in torrents:
                if not seed_labels.issubset(self.__get_label(torrent=torrent, dl_type=service.type)):
                    continue
                path = torrent.get("content_path")
                if not isinstance(path, str) or not os.path.isabs(path):
                    continue
                exists = self.__local_content_exists(path)
                if exists:
                    visible_by_dir[os.path.dirname(path)] = path
                if exists is not False:
                    continue
                if torrent.get("state") not in ("stalledUP", "stoppedUP", "pausedUP",
                                                 "stoppedDL", "pausedDL", "missingFiles"):
                    continue
                added_on = torrent.get("added_on")
                if type(added_on) not in (int, float) or not 0 < added_on <= cutoff:
                    continue
                torrent_hash = torrent.get("hash")
                if isinstance(torrent_hash, str) and re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", torrent_hash):
                    missing[torrent_hash] = path

            # 挂载掉线后空挂载点仍可能存在。删除前复核目标缺失且同目录仍有可见内容。
            dead_ids = []
            for tid, path in missing.items():
                sibling = visible_by_dir.get(os.path.dirname(path))
                if sibling and self.__local_content_exists(path) is False and self.__local_content_exists(sibling):
                    dead_ids.append(tid)
            if len(dead_ids) < len(missing):
                logger.warning(f"下载器 {service.name} 无法确认本地文件缺失，保留 {len(missing) - len(dead_ids)} 个任务")
            if dead_ids:
                if downloader_obj.delete_torrents(delete_file=False, ids=dead_ids):
                    logger.info(f"已提交清理死辅种请求 {len(dead_ids)} 个（保留文件）")
                else:
                    logger.warning(f"下载器 {service.name} 清理死辅种请求失败，共 {len(dead_ids)} 个任务")

    def __iyuu_recoverable(self, code: Optional[Union[int, str]], msg: Optional[str]) -> bool:
        """
        判断 IYUU 接口失败是否属于可恢复抖动

        时间戳过期（400）与读超时只跳过当前批次；同一轮累计两次仍失败则放弃容忍，
        避免接口整体不可用时每批都白等一个超时窗口。

        :param code: 接口返回的业务码或 HTTP 状态码
        :param msg: 接口返回的错误信息
        :return: True 表示本批跳过、本轮继续；False 交给调用方中止整轮
        """
        text = str(msg or "")
        recoverable = (code == 400 and "时间戳" in text) \
            or (code is None and "未获取到返回信息" in text)
        if not recoverable:
            return False
        fails = int(getattr(self, "_iyuu_soft_fails", 0)) + 1
        self._iyuu_soft_fails = fails
        if fails > 2:
            return False
        logger.warning(f"IYUU 接口临时失败（本轮第 {fails} 次），本批跳过，下一批继续：{text}")
        return True

    def __seed_torrents(self, hash_strs: list, service: ServiceInfo,
                        completed_hashes_downloader: set[str],
                        batch_index: int = 0, batch_total: int = 0) -> dict:
        """
        执行一批种子的辅种，排除当前下载器全部已完成种子。

        :param hash_strs: 本批次参与查询的源种子。
        :param service: 当前扫描的下载器服务。
        :param completed_hashes_downloader: 当前下载器中所有的已完成种子
        :param batch_index: 本批在该下载器内的批号，从 1 开始，0 表示调用方未提供
        :param batch_total: 该下载器本轮总批数
        :return: 本批统计：returned 可辅种条目数，empty 是否空批次（1/0）
        """
        empty_result = {"returned": 0, "empty": 0}
        if not hash_strs:
            return empty_result
        logger.debug(f"下载器 {service.name} 开始查询辅种，数量：{len(hash_strs)} ...")
        # 主辅分离时整批复用一个实例，避免逐种子重复获取，也避免实例为空时中断本批
        auto_service = self.auto_service_info if self._auto_downloader else None
        if self._auto_downloader and not auto_service:
            logger.warning(f"主辅分离下载器 {self._auto_downloader} 不可用，本批 {len(hash_strs)} 个种子本轮跳过 ...")
            return empty_result
        # 下载器中的本批次 Hashs
        hashs = [item.get("hash") for item in hash_strs]
        # 每个Hash的保存目录
        save_paths = {}
        save_category = {}
        for item in hash_strs:
            save_paths[item.get("hash")] = item.get("save_path")
            save_category[item.get("hash")] = item.get("category")
        # 查询可辅种数据
        seed_list, msg, code = self.iyuu_helper.get_seed_info(hashs)
        if not isinstance(seed_list, dict):
            # code 为 0 表示接口正常但没有可辅种数据；其余情况一律按失败处理，
            # 包括未知业务码，避免限流或鉴权失败被当成“没有可辅种”静默跳过
            if code in (401, 403) or "缺少token" in (msg or ""):
                # 中文子串只是补充判断，401/403 本身就是鉴权问题的可靠信号
                logger.error(f"IYUU 鉴权失败（令牌无效或无权限），本轮辅种中止，请检查插件内的 IYUU 令牌：{msg}")
                self._iyuu_aborted = True
                self._abort_reason = "auth"
            elif code == 0:
                logger.warning(f"当前种子列表没有可辅种的站点：{msg}")
            elif code == 404:
                # 业务 404 只表示本批 hash 未查到可辅种数据，50/批后空批次常见
                logger.debug(f"本批未查询到可辅种数据，跳过该批继续：{msg}")
                return {"returned": 0, "empty": 1}
            elif self.__iyuu_recoverable(code, msg):
                # 时间戳过期与读超时属于可恢复抖动：跳过本批，下一批继续
                pass
            else:
                logger.error(f"IYUU 接口异常，本轮辅种中止，下一轮重试：{msg}")
                self._iyuu_aborted = True
                # 抖动累计超限与真正的接口异常分开归因，通知里能看出是抖动还是故障
                self._abort_reason = "soft" if getattr(self, "_iyuu_soft_fails", 0) else "api"
            return empty_result
        else:
            logger.debug(f"IYUU 返回可辅种数：{len(seed_list)}")
            self.__log_fallback_candidate_stats(seed_list)
        # 取种前先确认站点连通性，不可达的整站本轮跳过
        self.__precheck_sites(seed_list)
        # 批内候选处理单独计时，预检与接口查询的耗时由各自的日志体现
        started = time.time()
        # 遍历
        for current_hash, seed_info in seed_list.items():
            if not seed_info:
                continue
            seed_torrents = seed_info.get("torrent")
            if not isinstance(seed_torrents, list):
                seed_torrents = [seed_torrents]

            # 本次辅种成功的种子
            success_torrents = []

            source_files = None
            for seed in seed_torrents:
                if not seed:
                    continue
                if not isinstance(seed, dict):
                    continue
                if not seed.get("sid") or not seed.get("info_hash"):
                    continue
                if seed.get("info_hash") in completed_hashes_downloader:
                    logger.debug(f"{seed.get('info_hash')} 已在下载器中，跳过 ...")
                    continue
                if self.__cache_hit(self._success_caches, seed.get("info_hash")):
                    logger.debug(f"{seed.get('info_hash')} 已处理过辅种，跳过 ...")
                    continue
                if self.__cache_hit(self._error_caches, seed.get("info_hash")) \
                        or self.__retry_blocked(seed.get("info_hash")):
                    logger.debug(f"种子 {seed.get('info_hash')} 辅种失败且暂不重试，跳过 ...")
                    self.__skip("等待重试")
                    continue
                # 同一原种只查一次。主辅分离时文件清单必须从原下载器读取。
                target = auto_service or service
                if self._reuse_save_path and service.type == target.type == "qbittorrent" and source_files is None:
                    try:
                        files = service.instance.get_files(current_hash)
                        source_files = {f["name"]: f["size"] for f in files or []}
                    except Exception as err:
                        logger.warning(f"读取原种 {current_hash} 文件清单失败：{err}")
                        source_files = {}
                    if not source_files:
                        self.__skip("原种文件清单不可用")
                        break
                success = self.__download_torrent(seed=seed,
                                                  service=target,
                                                  source_files=source_files,
                                                  save_path=save_paths.get(current_hash),
                                                  save_category=save_category.get(current_hash))
                if success:
                    success_torrents.append(seed.get("info_hash"))

            # 辅种成功的去重放入历史
            if len(success_torrents) > 0:
                self.__save_history(current_hash=current_hash,
                                    downloader=service.name,
                                    success_torrents=success_torrents)

        elapsed = time.time() - started
        if batch_index and elapsed >= self._slow_batch_seconds:
            logger.info(f"批次 {batch_index}/{batch_total} 处理耗时 {elapsed:.1f} 秒")
        logger.debug(f"下载器 {service.name} 辅种本批次完成")
        return {"returned": len(seed_list), "empty": 0 if seed_list else 1}

    def __save_history(self, current_hash: str, downloader: str, success_torrents: []):
        """
        [
            {
                "downloader":"2",
                "torrents":[
                    "248103a801762a66c201f39df7ea325f8eda521b",
                    "bd13835c16a5865b01490962a90b3ec48889c1f0"
                ]
            },
            {
                "downloader":"3",
                "torrents":[
                    "248103a801762a66c201f39df7ea325f8eda521b",
                    "bd13835c16a5865b01490962a90b3ec48889c1f0"
                ]
            }
        ]
        """
        try:
            # 查询当前Hash的辅种历史
            seed_history = self.get_data(key=current_hash) or []

            new_history = True
            if len(seed_history) > 0:
                for history in seed_history:
                    if not history:
                        continue
                    if not isinstance(history, dict):
                        continue
                    if not history.get("downloader"):
                        continue
                    # 如果本次辅种下载器之前有过记录则继续添加
                    if str(history.get("downloader")) == downloader:
                        history_torrents = history.get("torrents") or []
                        history["torrents"] = list(set(history_torrents + success_torrents))
                        new_history = False
                        break

            # 本次辅种下载器之前没有成功记录则新增
            if new_history:
                seed_history.append({
                    "downloader": downloader,
                    "torrents": list(set(success_torrents))
                })

            # 保存历史
            self.save_data(key=current_hash,
                           value=seed_history)
        except Exception as e:
            logger.error(f"保存辅种历史失败：{e}")

    def __lookup_torrents(self, service: ServiceInfo, torrent_hash: str) -> Optional[Sequence]:
        """
        按哈希查重。空列表表示确认不存在，None 表示查询失败，仅跳过本次候选。
        """
        try:
            result = service.instance.get_torrents(ids=[torrent_hash])
            # 兼容直接返回任务列表的旧宿主。qB 的 TorrentInfoList 继承自 UserList。
            torrents, error = result if isinstance(result, tuple) else (result, False)
            if not error and isinstance(torrents, Sequence) and not isinstance(torrents, (str, bytes)):
                return torrents
        except Exception as exc:
            logger.debug(f"{service.name} 查询种子异常：{type(exc).__name__}")
        self.__skip("下载器查重失败")
        logger.warning(f"{service.name} 查重失败，本轮跳过种子 {torrent_hash}")
        return None

    def __download(self, service: ServiceInfo, content: bytes,
                   save_path: str, save_category: str, site_name: str) -> Tuple[Optional[str], bool]:

        torrent_tags = self._labelsafterseed.split(',')

        # 辅种 tag 叠加站点名
        if self._addhosttotag:
            torrent_tags.append(site_name)

        """
        添加下载任务
        :return: 任务标识与任务是否已提交到下载器；已提交但未取到标识时不应记入失败缓存
        """
        if service.type == "qbittorrent":
            # 生成随机Tag
            tag = StringUtils.generate_random_str(10)

            torrent_tags.append(tag)

            # 沿用原种保存路径：强制关闭 qB 自动种子管理(ATM)。
            # 开启自动分类管理时 ATM 会覆盖 save_path，辅种落到分类目录而非原种路径，
            # 原种文件不复用即表现为“文件丢失”。
            force_reuse = bool(self._reuse_save_path)
            added, torrent_ids = service.instance.add_torrent(content=content,
                                                              download_dir=save_path,
                                                              is_paused=True,
                                                              tag=torrent_tags,
                                                              category=None if force_reuse else save_category,
                                                              is_skip_checking=self._skipverify,
                                                              ignore_category_check=not force_reuse)
            if not added:
                logger.error(f"{service.name} 下载任务添加失败")
                return None, False
            # 优先取用添加响应里的任务标识，取不到再按标签轮询
            torrent_hash = torrent_ids[0] if torrent_ids else ""
            if not torrent_hash:
                torrent_hash = service.instance.get_torrent_id_by_tag(tags=tag)
            if not torrent_hash:
                logger.error(f"{service.name} 下载任务已添加，但获取任务信息失败！")
                # 任务已入库只是取不到标识，删全局定义同样会把标签从任务上摘掉，不能留着
                self.__drop_temp_tag(service.instance, service.name, "", tag)
                return None, True
            # 强制复用路径时分类未在添加时下发(ATM已关闭)，此处补设；
            # ATM 关闭下修改分类不会触发文件移动，save_path 保持不变
            if force_reuse and save_category:
                service.instance.set_torrent_category(hash_string=torrent_hash,
                                                      category=save_category)
            # 随机标签只用于定位本次添加的任务，定位完成后连同标签定义一起删除，避免在下载器标签栏累积
            self.__drop_temp_tag(service.instance, service.name, torrent_hash, tag)
            return torrent_hash, True
        elif service.type == "transmission":
            # 添加任务
            torrent = service.instance.add_torrent(content=content,
                                                   download_dir=save_path,
                                                   is_paused=True,
                                                   labels=torrent_tags)
            if not torrent:
                return None, False
            return torrent.hashString, True

        logger.error(f"不支持的下载器：{service.type}")
        return None, False

    def __drop_temp_tag(self, instance, name: str, torrent_hash: str, tag: str) -> None:
        """
        摘除本次添加用的临时标签，无法定位任务时退化为仅删除全局标签定义

        :param instance: 下载器客户端
        :param name: 下载器名称，用于日志
        :param torrent_hash: 任务标识
        :param tag: 临时标签
        """
        drop = getattr(instance, "delete_torrents_tag", None)
        if drop:
            # 带任务标识失败时只删全局定义，避免随机串留在下载器标签栏
            attempts = ([{"ids": torrent_hash, "tag": tag}, {"ids": None, "tag": tag}]
                        if torrent_hash else [{"ids": None, "tag": tag}])
            for index, kwargs in enumerate(attempts):
                try:
                    if not drop(**kwargs):
                        continue
                except Exception as err:
                    logger.debug(f"{name} 摘除临时标签失败：{err}")
                    continue
                if index == 0 and torrent_hash:
                    # 宿主删定义的结果不参与返回值，补删一次确保定义落地删除
                    try:
                        drop(ids=None, tag=tag)
                    except Exception as err:
                        logger.debug(f"{name} 补删临时标签定义失败：{err}")
                return
            logger.warning(f"{name} 临时标签 {tag} 未能确认删除")
            return
        remove = getattr(instance, "remove_torrents_tag", None)
        if not remove:
            return
        try:
            if not remove(ids=torrent_hash, tag=tag):
                logger.warning(f"{name} 临时标签 {tag} 未能确认移除")
        except Exception as err:
            logger.debug(f"{name} 移除临时标签失败：{err}")

    def __site_budget_status(self, site: dict, domain: str) -> tuple:
        """
        只检查额度，不预扣。返回目标站键、规则及只能使用本地缓存的原因。
        """
        key = str(site["id"]) if site.get("id") is not None else domain
        if self._request_rules is None:
            return key, None, "单站取种限频配置无效"
        limits = self._request_rules.get(key, self._request_rules.get("*"))
        if limits:
            try:
                if self._site_budget is None:
                    self._site_budget = SiteBudget(self.get_data_path())
                self._site_budget.check(key, limits)
            except OSError:
                return key, limits, "取种计数不可用"
            except SiteLimitReached as exc:
                return key, limits, str(exc)
        return key, limits, None

    def __skip_limit(self, site: dict, reason: str) -> None:
        """
        限频只记站点跳过，不增加种子失败或熔断计数。
        """
        label = site.get("name") or site.get("domain")
        if self.__skip_site(reason, label):
            logger.info(f"{label} {reason}，跳过取种")

    def __download_torrent(self, seed: dict, service: ServiceInfo, save_path: str, save_category: str,
                           source_files: Optional[Dict[str, int]] = None):
        """
        下载种子
        torrent: {
                    "sid": 3,
                    "torrent_id": 377467,
                    "info_hash": "a444850638e7a6f6220e2efdde94099c53358159"
                }
        """

        self.total += 1
        # 站点级状态按实例隔离，类属性只作默认值
        self.__dict__.setdefault("_site_down", set())
        self.__dict__.setdefault("_site_fail_streak", {})
        self.__dict__.setdefault("_site_cooldown", {})
        self.__dict__.setdefault("_site_ok", set())
        self.__dict__.setdefault("_credential_sites", set())
        # 获取种子站点及下载地址模板
        site_url, download_page = self.iyuu_helper.get_torrent_url(seed.get("sid"))
        if not site_url or not download_page:
            logger.warning(f"IYUU 未返回该站点的下载模板（sid={seed.get('sid')}），跳过：{seed.get('torrent_id')}")
            # IYUU 缺少站点模板属于站点层面问题，不判种子失效
            self.__skip("站点无下载模板")
            return False
        # 查询站点
        site_domain = StringUtils.get_url_domain(site_url)
        # 站点信息
        sites_helper = SitesHelper()
        site_info = sites_helper.get_indexer(site_domain)
        if not site_info or not site_info.get('url'):
            # 域名对不上时按 IYUU 站点信息兜底，站点改名换域名后无需改代码
            site_info = self.__get_site_by_iyuu(seed.get("sid"), sites_helper)
            if site_info and site_info.get('url'):
                # domain 键实为站点地址，按主分支同口径归一后再作键使用
                site_domain = StringUtils.get_url_domain(site_info.get('domain') or site_info.get('url'))
                logger.debug(f"辅种站点按 IYUU 站点信息匹配：{site_domain}")
            else:
                site_info = None
        if not site_info or not site_info.get('url'):
            logger.debug(f"没有维护种子对应的站点：{site_url}")
            return False
        if self._sites and site_info.get('id') not in self._sites:
            logger.info("当前站点不在选择的辅种站点范围，跳过 ...")
            return False
        # 跨轮熔断区间内不再请求，区间结束当轮放行一次探测
        if self.__site_held(site_domain):
            self.__skip("站点熔断中", site_info.get('name'))
            logger.debug(f"{site_info.get('name')} 仍在熔断窗口内，跳过剩余候选 ...")
            return False
        # 站点层面本轮已确认不可用：跳过剩余候选，不判种子失效
        if site_domain in self._site_down:
            self.__skip("站点不可用", site_info.get('name'))
            logger.debug(f"{site_info.get('name')} 本轮已判定不可用，跳过剩余候选 ...")
            return False
        self.realtotal += 1
        target_hash = str(seed.get("info_hash") or "").strip().lower()
        if not target_hash:
            self.fail += 1
            logger.warning(f"{site_info.get('name')} 缺少目标 info_hash，跳过取种")
            return False
        downloader_obj = service.instance
        torrent_info = self.__lookup_torrents(service, target_hash)
        if torrent_info is None:
            return False
        if torrent_info:
            logger.info(f"{seed.get('info_hash')} 已在下载器中，跳过 ...")
            self.exist += 1
            self.__adopt_recheck_torrents(service=service, torrent=torrent_info[0])
            return False
        # 站点流控：冷却中只跳过本轮，不原地等待，避免一站拖住整轮
        if not self.__site_cooldown_ready(site_domain):
            if self.__skip_site("站点流控冷却", site_info.get('name') or site_domain):
                logger.info(f"{site_info.get('name')} 站点流控冷却中，本轮跳过该站剩余候选")
            return False
        check, checkmsg = sites_helper.check(site_domain)
        if check:
            self.__mark_rate_limited(site_domain, checkmsg or "")
            site_label = site_info.get('name') or site_domain
            if self.__skip_site("站点流控触发", site_label):
                logger.info(f"{site_info.get('name')} 触发站点流控，本轮跳过该站剩余候选")
            elif self.__repeat_skip_log_ready(site_label):
                times = ((self.__dict__.get("_site_skips") or {}).get(site_label) or {}).get("站点流控触发") or 0
                logger.info(f"{site_info.get('name')} 再次触发站点流控（本轮第 {times} 次），本轮跳过该站剩余候选")
            return False
        key, limits, cache_only_reason = self.__site_budget_status(site_info, site_domain)
        if not limits and (cache_only_reason or self.__touch_site_round_limit(site_domain)):
            self.__skip_limit(site_info, cache_only_reason or "单站本轮限额")
            return False
        # 达限时只解析能在本地拼出的链接，不能为查缓存访问站点。
        try:
            torrent_url, use_cookie = self.__get_download_url(
                seed=seed, site=site_info, base_url=download_page, local_only=bool(cache_only_reason))
        except _EnclosureRateLimited as exc:
            if exc.until is None:
                self.__mark_rate_limited(site_domain)
            else:
                self._site_cooldown[site_domain] = exc.until
            site_label = site_info.get('name') or site_domain
            if self.__skip_site("站点流控触发", site_label):
                logger.info(f"{site_info.get('name')} 获取下载链接遇到 HTTP 429，本轮跳过该站剩余候选")
            elif self.__repeat_skip_log_ready(site_label):
                times = ((self.__dict__.get("_site_skips") or {}).get(site_label) or {}).get("站点流控触发") or 0
                logger.info(f"{site_info.get('name')} 获取下载链接再次遇到 HTTP 429（本轮第 {times} 次），本轮跳过该站剩余候选")
            return False
        if not torrent_url:
            if cache_only_reason:
                self.__skip_limit(site_info, cache_only_reason)
                return False
            # 拿不到取种链接：凭据问题整站停手，其余交给统一判定，避免同一个种子每轮重打
            reason = self._enclosure_error or "未获取到取种链接"
            if self._enclosure_credential or self.__credential_error(reason):
                self.__skip("凭据或取种链接", site_info.get('name'))
                self._credential_sites.add(site_info.get("name") or site_domain)
                if self._enclosure_need_cookie:
                    # 只缺 Cookie：同站自带下载凭证的取种档还能命中，不必整站停手
                    if self.__repeat_skip_log_ready(f"{site_info.get('name')} 未配置Cookie"):
                        logger.error(f"{site_info.get('name')} 未配置站点Cookie，"
                                     f"依赖登录态的取种档本轮逐条跳过")
                    return False
                # 缺模板、缺令牌、缺 apikey、401/403 这类错误重试无法自愈，本轮不再请求该站
                self.__mark_site_down(site_domain, "credential")
                logger.error(f"{site_info.get('name')} 取种链接获取失败："
                             f"{reason}（本轮跳过该站剩余候选）")
                return False
            self.__note_site_failure(site_domain)
            if self.__site_healthy(site_info, site_domain) is not True:
                # 站点连不上或测不出结果时整站本轮停手，这笔账不算在种子上
                note = self.__dict__.get("_site_probe_note", {}).get(site_domain) or "无返回说明"
                self.__mark_site_down(site_domain, "server")
                self.__skip("站点不可用", site_info.get('name'))
                logger.warning(f"{site_info.get('name')} 取种链接获取失败且站点连接测试未通过"
                               f"（{note}），本轮跳过该站剩余候选，不判失效")
                return False
            self.__register_seed_failure(seed.get("info_hash"), site_info.get("name"), reason,
                                         site_domain,
                                         context=self.__failure_context(seed, download_page))
            return False
        # 详情页可能返回多条候选，优先使用 info_hash 一致的种子，保留首个可用的重打包版本。
        candidate_urls = torrent_url if isinstance(torrent_url, list) else [torrent_url]
        content, error_msg, magnet_only = None, "", False
        fallback, fallback_hash, fallback_url = None, "", ""
        for index, candidate_url in enumerate(candidate_urls):
            if index and not cache_only_reason:
                logger.info(f"{site_info.get('name')} 换下一条候选取种：{index + 1}/{len(candidate_urls)}")
            limit_reason = None
            try:
                helper = (LimitedTorrentHelper(self._site_budget, key, limits, cache_only_reason)
                          if limits else TorrentHelper())
                _, candidate, _, _, msg = helper.download_torrent(
                    url=candidate_url,
                    cookie=site_info.get("cookie") if use_cookie else None,
                    ua=self.__site_ua(site_info),
                    proxy=site_info.get("proxy"),
                    **({"site_id": site_info.get("id")} if limits else {}))
                if limits:
                    _check_enclosure_limit(helper.rate_response)
                    if msg and ("站点限流" in msg or "站点流控" in msg):
                        self.__mark_rate_limited(site_domain, msg)
                        limit_reason = "站点流控触发"
            except _EnclosureRateLimited as exc:
                self.__mark_rate_limited(site_domain, msg or "")
                if exc.until is not None:
                    self._site_cooldown[site_domain] = max(self._site_cooldown[site_domain], exc.until)
                limit_reason = "站点流控触发"
            except SiteLimitReached as exc:
                # 后续已知链接仍可能有精确匹配的缓存，但本次不再出站。
                cache_only_reason = str(exc)
                continue
            except OSError:
                # 只查缓存时连缓存目录都不可读，仍按原限额跳过。
                if not cache_only_reason:
                    raise
                continue
            if limit_reason is not None:
                # 达限只停止继续取种；已有内容仍按原流程查重、核对文件清单。
                if fallback:
                    break
                self.__skip_limit(site_info, limit_reason)
                return False
            # 磁力链接被宿主放在 content 位置返回（str），它没有文件清单，匹配不了原种目录
            if isinstance(candidate, str):
                magnet_only, error_msg = True, msg or error_msg
                continue
            if not candidate:
                error_msg = msg or error_msg
                continue
            candidate_hash = self.__torrent_info_hash(candidate)
            if candidate_hash == target_hash:
                content = candidate
                break
            # 站点种子与目标 hash 不同但内容可用：留给下载器自行校验与去重
            if candidate_hash and not fallback:
                fallback, fallback_hash, fallback_url = candidate, candidate_hash, candidate_url
            error_msg = "候选种子与目标 info_hash 不一致"
        if cache_only_reason and not content and not fallback:
            self.__skip_limit(site_info, cache_only_reason)
            return False
        if not content and fallback:
            # 目标 hash 查不到，但同内容种子可能已按站点 hash 加过；再查一次避免每轮重复提交
            existing = self.__lookup_torrents(service, fallback_hash)
            if existing is None:
                return False
            if existing:
                logger.info(f"{site_info.get('name')} 站点种子 {fallback_hash} 已在下载器中，跳过重复添加 "
                            f"{self.__failure_context(seed, fallback_url)}")
                self.exist += 1
                # 遍历阶段只按目标 hash 过滤，站点重打包后查不到这条任务，不记一笔下一轮还会来取种
                self.__append_seed_cache(self._success_caches, target_hash)
                return False
            logger.warning(f"{site_info.get('name')} 站点种子与目标 hash 不同，仍按站点种子添加 "
                           f"[candidate={fallback_hash} "
                           f"{self.__failure_context(seed, fallback_url)}]")
            content = fallback
        # 宿主报内容错误时自行复核一次：内容其实是种子就原样交给下载器，判删交给统一失败处置
        # 限频模式不再绕过宿主直接重取或探测同一链接，保留原始取种诊断。
        if not limits and not content and not magnet_only and error_msg and self._content_error_marker in error_msg:
            probe_url = candidate_urls[-1] if candidate_urls else ""
            raw = self.__refetch_torrent(probe_url, site_info, use_cookie)
            if raw and not self.__looks_like_error_page(raw):
                logger.warning(f"{site_info.get('name')} 宿主解析失败但内容可用，原样交给下载器 "
                               f"{self.__failure_context(seed, probe_url)}")
                content = raw
            elif raw and use_cookie and self.__looks_like_login_page(raw):
                # 复核到的是登录页：Cookie 已失效，站点还没说明这批种子的存亡
                self.__login_page_hit(site_info, site_domain, seed, probe_url)
                return False
        if not content:
            reason = "只返回磁力链接，无法匹配文件清单" if magnet_only else (error_msg or "未返回原因")
            status = self.__torrent_status_code(reason)
            # 探测只补充可读文案，原始失败原因保留状态码供分类使用
            detail = reason
            if not limits and not magnet_only and self.__probe_worthwhile(reason):
                detail = self.__probe_failure_reason(candidate_urls[-1], site_info, use_cookie, reason)
            text = f"{reason} {detail}" if detail != reason else reason
            # 先取站点连接测试结果：连不上则整站不判，可访问才按取种结果判删除种
            self.__site_healthy(site_info, site_domain)
            self.__register_seed_failure(seed.get("info_hash"), site_info.get("name"), reason,
                                         site_domain, dead=magnet_only, detail=text,
                                         context=self.__failure_context(
                                             seed, candidate_urls[-1] if candidate_urls else ""))
            return False
        # 核对最终提交的种子（包括站点重打包的候选）。允许单集复用整季的子集，
        # 但每个文件都必须能按完整相对路径和字节数匹配；内容仍交给 qB 校验。
        if source_files is not None:
            try:
                candidate_files = Torrent.from_string(content).files
                matches = candidate_files and all(
                    source_files.get(f.name.replace(os.sep, "/")) == f.length for f in candidate_files
                )
            except Exception as err:
                logger.warning(f"解析辅种 {target_hash} 文件清单失败：{err}")
                matches = False
            if not matches:
                logger.info(f"辅种 {target_hash} 文件清单与原种不匹配，跳过本次添加")
                self.__skip("辅种文件清单不匹配")
                return False

        # 添加下载，辅种任务默认暂停
        logger.info(f"{site_info.get('name')} 开始添加下载任务，种子：{seed.get('torrent_id')} ...")
        download_id, added = self.__download(service=service,
                                             content=content,
                                             save_path=save_path,
                                             save_category=save_category,
                                             site_name=site_info.get("name"))
        if not download_id:
            # 下载失败
            if not added:
                self.__register_seed_failure(seed.get("info_hash"), site_info.get("name"),
                                             f"{service.name} 拒绝添加任务", site_domain,
                                             context=self.__failure_context(seed),
                                             site_based=False)
            else:
                self.fail += 1
                # 任务已进入下载器只是未取到标识，交给下一轮的存在性检查兜底，不写缓存
                logger.warning(f"{site_info.get('name')} 辅种任务已添加但未取到标识，本条不写入失败缓存")
            return False
        else:
            self.success += 1
            self.__clear_site_failure(site_domain)
            self._site_ok.add(site_domain)
            if service.type == "qbittorrent":
                if self._skipverify:
                    if self._auto_start:
                        logger.info(f"{download_id} 跳过校验，开启自动开始，注意观察种子的完整性")
                        self.__add_recheck_torrents(service, download_id)
                    else:
                        # 跳过校验
                        logger.info(f"{download_id} 跳过校验，请自行检查手动开始任务...")
                else:
                    # 开始校验种子
                    downloader_obj.recheck_torrents(ids=[download_id])
                    self.__add_recheck_torrents(service, download_id)
            else:
                self.__add_recheck_torrents(service, download_id)
            # 下载成功
            logger.info(f"成功添加辅种下载，站点：{site_info.get('name')}，种子：{seed.get('info_hash')}")
            # 成功后清掉失败记录，避免残留计数压缩后续重试次数
            self._permanent_error_caches.pop(seed.get("info_hash"), None)
            self._error_caches.pop(seed.get("info_hash"), None)
            # 成功也加入缓存，有一些改了路径校验不通过的，手动删除后，下一次又会辅上
            self.__append_seed_cache(self._success_caches, seed.get("info_hash"))
            return True

    def __add_recheck_torrents(self, service: ServiceInfo, download_id: str):
        # 追加校验任务
        logger.info(f"添加校验检查任务：{download_id} ...")
        if not self._recheck_torrents.get(service.name):
            self._recheck_torrents[service.name] = []
        self._recheck_torrents[service.name].append(download_id)

    def __adopt_recheck_torrents(self, service: ServiceInfo, torrent: Any):
        """
        把此前已添加但未纳入校验轮询的辅种任务补回校验队列。
        必须匹配全部配置的辅种标签，避免仅凭“已整理”等通用标签认领普通任务。
        """
        # 与新增任务保持一致，qB 跳过校验且要求手动开始时不补登。
        if service.type == "qbittorrent" and self._skipverify and not self._auto_start:
            return
        try:
            hash_str = self.__get_hash(torrent=torrent, dl_type=service.type)
            if not hash_str:
                return
            if hash_str in (self._recheck_torrents.get(service.name) or []):
                return
            seed_labels = {label.strip() for label in (self._labelsafterseed or "").split(",") if label.strip()}
            if not seed_labels:
                return
            labels = self.__get_label(torrent=torrent, dl_type=service.type)
            if not seed_labels.issubset(label.strip() for label in labels):
                return
            if self.__is_seeding(torrent=torrent, dl_type=service.type):
                return
            logger.info(f"种子 {hash_str} 带辅种标签且未进入做种状态，补入校验队列 ...")
            self.__add_recheck_torrents(service, hash_str)
        except Exception as err:
            logger.warning(f"补登校验队列失败：{err}")

    @staticmethod
    def __get_hash(torrent: Any, dl_type: str):
        """
        获取种子hash
        """
        try:
            return torrent.get("hash") if dl_type == "qbittorrent" else torrent.hashString
        except Exception as e:
            logger.warning(f"获取种子 hash 失败：{e}")
            return ""

    @staticmethod
    def __get_label(torrent: Any, dl_type: str):
        """
        获取种子标签
        """
        try:
            return [str(tag).strip() for tag in torrent.get("tags").split(',')] \
                if dl_type == "qbittorrent" else torrent.labels or []
        except Exception as e:
            logger.warning(f"获取种子标签失败：{e}")
            return []

    @staticmethod
    def __get_category(torrent: Any, dl_type: str):
        """
        获取种子分类
        """
        try:
            return torrent.get("category") if dl_type == "qbittorrent" else None
        except Exception as e:
            logger.warning(f"获取种子分类失败：{e}")
            return []

    @staticmethod
    def __qb_recheck_complete(torrent: Any, downloader: Any) -> bool:
        """启动前确认整种完整，不能只看勾选文件的进度或网络可用性。"""
        if torrent.get("progress") != 1 or torrent.get("amount_left") != 0:
            return False
        if "pieces_num" in torrent or "pieces_have" in torrent:
            pieces = torrent.get("pieces_num")
            return isinstance(pieces, int) and pieces > 0 and torrent.get("pieces_have") == pieces

        # 旧版 qB 不返回分片数。填充文件计入 total_size 但不计入 completed，
        # 仅在字节数有差异时查询实际文件，避免误拦带填充的完整种子。
        total, completed = torrent.get("total_size"), torrent.get("completed")
        if not isinstance(total, int) or not isinstance(completed, int) or not 0 < completed <= total:
            return False
        if completed == total:
            return True
        try:
            files = downloader.get_files(torrent["hash"])
            return bool(files) and all(file.get("progress") == 1 for file in files)
        except Exception as err:
            logger.warning(f"核对辅种文件进度失败，将在下次重试：{err}")
            return False

    @staticmethod
    def __can_seeding(torrent: Any, dl_type: str):
        """
        判断种子是否可以做种并处于暂停状态
        """
        try:
            return torrent.get("state") in ["pausedUP", "stoppedUP"] if dl_type == "qbittorrent" \
                else (torrent.status.stopped and torrent.percent_done == 1)
        except Exception as e:
            logger.warning(f"获取种子做种状态失败：{e}")
            return False

    @staticmethod
    def __is_seeding(torrent: Any, dl_type: str):
        """
        判断种子是否已完成下载（含做种中与已暂停的做种），无需再补校验
        """
        try:
            if dl_type == "qbittorrent":
                return torrent.get("state") in ("uploading", "stalledUP", "pausedUP",
                                                "stoppedUP", "queuedUP", "forcedUP")
            # 校验中不视为已做种，避免校验完成后无人开始
            return bool(torrent.percent_done == 1
                        and not getattr(torrent.status, "checking", False))
        except Exception as e:
            logger.warning(f"判断种子做种状态失败：{e}")
            return False

    @staticmethod
    def __get_save_path(torrent: Any, dl_type: str):
        """
        获取种子保存路径
        """
        try:
            return torrent.get("save_path") if dl_type == "qbittorrent" else torrent.download_dir
        except Exception as e:
            logger.warning(f"获取种子保存路径失败：{e}")
            return ""

    @staticmethod
    def __get_torrent_size(torrent: Any, dl_type: str):
        """
        获取种子大小 int bytes
        """
        try:
            return torrent.get("total_size") if dl_type == "qbittorrent" else torrent.total_size
        except Exception as e:
            logger.warning(f"获取种子体积失败：{e}")
            return ""

    @staticmethod
    def __get_torrent_name(torrent: Any, dl_type: str):
        """
        获取种子名称
        """
        try:
            return torrent.get("name") if dl_type == "qbittorrent" else torrent.name
        except Exception as e:
            logger.warning(f"获取种子名称失败：{e}")
            return ""

    def __get_download_url(self, seed: dict, site: CommentedMap, base_url: str,
                           local_only: bool = False) -> Tuple[Optional[str], bool]:
        """
        按 IYUU 返回的下载地址模板拼装种子下载链接

        取种方式由模板形态决定，不按站点域名分派，站点更换域名时无需改代码；
        RSS 链接中的 passkey 仅在与站点配置域名同域时采用。

        :param local_only: 仅使用本地可解析的直连模板，禁止换票与详情页回退
        :return: 下载链接与下载时是否需要携带站点 Cookie
        """
        template = base_url or ""
        self._enclosure_error = ""
        self._enclosure_credential = None
        self._enclosure_need_cookie = False
        self._downhash_note = ""
        if not template:
            logger.warn(f"未获取到站点 {site.get('name')} 的下载地址模板")
            self._enclosure_error = "未获取到站点的下载地址模板"
            self._enclosure_credential = True
            return None, True

        # 只查缓存时不再向 IYUU 查询 API 入口。
        if not local_only:
            iyuu_base_url = (self.iyuu_helper.get_torrent_url(seed.get("sid")) or (None, None))[0]
            iyuu_api_base = self.__api_base(iyuu_base_url, seed.get("sid")) if iyuu_base_url else ""

        def __placeholders(text: str) -> set:
            """
            模板中的占位符集合，裸占位符 {} 视为种子ID
            """
            return {found.strip("{}") or "id" for found in re.findall(r"\{\w*\}", text or "")}

        def __fill(values: dict) -> Tuple[str, set]:
            """
            替换已知占位符，返回链接与仍未填充的占位符
            """
            url = template.replace("id={}", "id={id}")
            # 这类模板只要 id 即可取种，旧版同样整段丢弃
            url = url.replace("/{torrent_key}", "")
            if values.get("id"):
                url = url.replace("{}", str(values.get("id")))
            for key in ("id", "uid", "passkey", "hash", "downHash", "rsskey"):
                url = url.replace("{%s}" % key, str(values.get(key) or ""))
            return url, __placeholders(url)

        def __strip_empty_params(download_url: str, keys: Tuple[str, ...]) -> str:
            """
            只移除值为空的 passkey/uid 参数，保留已填充的 passkey 等真实凭据
            """
            pattern = r"[&?](?:" + "|".join(keys) + r")=(?=&|$)"
            download_url = re.sub(pattern, "", download_url, flags=re.IGNORECASE)
            if "?" not in download_url and "&" in download_url:
                download_url = download_url.replace("&", "?", 1)
            return download_url

        def __login_only_blocked(download_url: str = "") -> bool:
            """
            链接里没有站点凭证时取种全靠登录态，站点没配 Cookie 就不该再拿登录页当种子
            """
            if (site.get("cookie") or "").strip():
                return False
            if download_url and self.__has_download_credential(download_url):
                return False
            self._enclosure_error = "站点Cookie未配置"
            self._enclosure_credential = True
            self._enclosure_need_cookie = True
            return True

        def __page_torrent_url():
            """
            从详情页面取种，返回候选列表，由调用方逐个校验 info_hash
            """
            if local_only:
                return None, True
            if __login_only_blocked():
                return None, True
            return self.__get_torrent_urls_from_page(seed=seed, site=site), True

        def __dedupe(bases: list) -> list:
            """
            候选端点去末尾斜杠后按小写去重，跳过空白项
            """
            uniq = []
            for base in bases:
                if base and base.rstrip("/").lower() not in [item.rstrip("/").lower() for item in uniq]:
                    uniq.append(base)
            return uniq

        def __get_token_enclosure(tid: str, apikey: str, token: str, path: str):
            """
            对带 download-link 的模板，用站点存取令牌换取签名下载链接，端点按候选依次尝试
            """
            access_token = (apikey or "").strip() or (token or "").strip()
            if not access_token:
                logger.error("站点存取令牌未配置")
                self._enclosure_error = "站点存取令牌未配置"
                self._enclosure_credential = True
                return None
            site_key = site.get("domain") or site.get("url") or ""
            known_base = self._api_bases.get(site_key)
            if known_base is None and site_key in self._api_bases:
                # 本次任务内已确认该站点的 API 端点不可用，不再逐个种子重试
                self._enclosure_error = "本次任务内该站点 API 端点已确认不可用"
                self._enclosure_credential = False
                return None
            for api_base in __dedupe(([known_base] if known_base else [])
                                     + self.__api_base_candidates(site, iyuu_api_base)):
                res = RequestUtils(
                    headers={
                        'Content-Type': 'application/json',
                        'Accept': 'application/json',
                        'User-Agent': self.__site_ua(site),
                        'Authorization': f'Bearer {access_token}'
                    }
                ).post_res(f"{api_base}/{path.lstrip('/').replace('{}', str(tid))}", json={})
                _check_enclosure_limit(res)
                if not res:
                    logger.warn(f"站点获取签名下载链接失败：{tid}（{api_base}）")
                    self._enclosure_error = f"下载链接接口无响应：{api_base}"
                    self._enclosure_credential = False
                    continue
                try:
                    payload = res.json()
                except ValueError:
                    logger.warn(f"站点获取签名下载链接失败，响应解析失败：{tid}（{api_base}）")
                    self._enclosure_error = f"下载链接接口响应非 JSON：{api_base}（HTTP {res.status_code}）"
                    self._enclosure_credential = res.status_code in self._credential_status_codes
                    continue
                data = (payload.get("data") or {}).get("url")
                if data:
                    self._api_bases[site_key] = api_base
                    return data
                self._enclosure_error = (f"下载链接接口返回异常：code={payload.get('code')} "
                                         f"msg={payload.get('msg')}（{api_base}）")
                self._enclosure_credential = payload.get("code") in self._credential_status_codes
            self._api_bases[site_key] = None
            return None

        def __get_api_enclosure(tid: str, apikey: str, path: str):
            """
            对无占位符的 API 模板，用站点 apikey 换取种子下载链接
            """
            if not apikey:
                logger.error("站点的apikey未配置")
                self._enclosure_error = "站点的apikey未配置"
                self._enclosure_credential = True
                return None
            site_key = site.get("domain") or site.get("url") or ""
            known_base = self._api_bases.get(site_key)
            if known_base is None and site_key in self._api_bases:
                # 本次任务内已确认该站点的 API 端点不可用，不再逐个种子重试
                self._enclosure_error = "本次任务内该站点 API 端点已确认不可用"
                self._enclosure_credential = False
                return None
            # 依次试 MP 站点地址、IYUU 主机、跟随 IYUU 前缀的站点域名、注册域名与 api. 子域
            for api_base in __dedupe(([known_base] if known_base else [])
                                     + self.__api_base_candidates(site, iyuu_api_base)):
                # UA 走请求库参数，写进 headers 会被部分站点判为浏览器访问
                res = RequestUtils(ua=self.__site_ua(site),
                                   headers={'Accept': 'application/json, text/plain, */*',
                                            'x-api-key': apikey}
                                   ).post_res(f"{api_base}/{path.lstrip('/')}", params={'id': tid})
                _check_enclosure_limit(res)
                if not res:
                    logger.warn(f"获取种子下载链接失败：{tid}（{api_base}）")
                    self._enclosure_error = f"下载链接接口无响应：{api_base}"
                    self._enclosure_credential = False
                    continue
                try:
                    payload = res.json()
                except ValueError:
                    logger.warn(f"获取种子下载链接失败，响应解析失败：{tid}（{api_base}）")
                    self._enclosure_error = f"下载链接接口响应非 JSON：{api_base}（HTTP {res.status_code}）"
                    self._enclosure_credential = res.status_code in self._credential_status_codes
                    continue
                data = payload.get("data")
                if data:
                    self._api_bases[site_key] = api_base
                    return data
                self._enclosure_error = (f"下载链接接口返回异常：code={payload.get('code')} "
                                         f"msg={payload.get('msg')}（{api_base}）")
                self._enclosure_credential = payload.get("code") in self._credential_status_codes
            self._api_bases[site_key] = None
            return None

        try:
            placeholders = __placeholders(template)
            if local_only and ("download-link" in template or not placeholders):
                return None, True
            if "download-link" in template:
                # 用站点存取令牌换取签名下载链接
                return __get_token_enclosure(tid=seed.get("torrent_id"),
                                             apikey=site.get("apikey"),
                                             token=site.get("token"),
                                             path=template), True
            if not placeholders:
                # 没有占位符的模板是 API 端点，需要用站点 apikey 换取下载链接
                return __get_api_enclosure(tid=seed.get("torrent_id"),
                                           apikey=site.get("apikey"),
                                           path=template), True
            if "rsskey" in placeholders:
                # 用站点 RSS 的 rsskey 拼装下载链接，RSS 空白时从站点页面提取
                rsskey = self.__get_rss_key(site, local_only=local_only)
                if not rsskey:
                    if local_only:
                        return None, True
                    logger.info(f"{site.get('name')} 取不到 rsskey，回退详情页取种：{seed.get('torrent_id')}")
                    return __page_torrent_url()
                download_url, rest = __fill({"id": seed.get("torrent_id"), "rsskey": rsskey})
                if rest:
                    return __page_torrent_url()
                return urljoin(site.get('url') or "", download_url), True
            if placeholders & {"hash", "downHash"}:
                if local_only:
                    return None, True
                # 没有 id 的模板，hash 只能从详情页取，本地无法构造
                if "id" not in placeholders:
                    return __page_torrent_url()
                # 模板要求站点下载凭证，先用站点 API 换取，换到即免 Cookie 取种
                api_url = self.__get_downhash_torrent_url(seed=seed, site=site, base_url=template)
                if api_url:
                    return api_url, False
                if "uid" in placeholders:
                    # 退到站点用户ID + Cookie 取种，模板里空的凭证参数必须去掉
                    download_url, rest = __fill({"id": seed.get("torrent_id"),
                                                 "uid": self.__get_site_user_id(site),
                                                 "hash": "", "downHash": ""})
                    if not rest:
                        download_url = re.sub(r"[&?](?:downHash|hash)=", "", download_url, flags=re.IGNORECASE)
                        if __login_only_blocked(download_url):
                            return None, True
                        note = f"（{self._downhash_note}）" if self._downhash_note else ""
                        logger.info(f"{site.get('name')} 未取得下载凭证{note}，"
                                    f"改用站点用户ID取种：{seed.get('torrent_id')}")
                        return urljoin(site.get('url') or "", download_url), True
                return __page_torrent_url()
            if placeholders & {"sign", "cuhash", "authkey", "torrent_pass"}:
                # 模板带站点侧签名参数，本地生成不了，只能从详情页取种
                return __page_torrent_url()
            if "passkey" in placeholders and "download" not in template:
                # 非 download 形态的模板要带 passkey；站点配置没有时从本站域名下的 RSS 链接提取
                passkey = self.__get_passkey(site)
                if not passkey:
                    return __page_torrent_url()
                download_url, rest = __fill({"id": seed.get("torrent_id"),
                                             "passkey": passkey})
                if rest:
                    return __page_torrent_url()
                return urljoin(site.get('url') or "", download_url), True
            download_url, rest = __fill({
                "id": seed.get("torrent_id"),
                "uid": site.get("uid"),
                "passkey": self.__get_passkey(site),
            })
            if rest:
                if local_only:
                    return None, True
                logger.warn(f"当前站点的下载模板不支持，URL 转换失败：{seed}")
                return None
            download_url = __strip_empty_params(download_url, ("passkey", "uid"))
            if __login_only_blocked(download_url):
                return None, True
            return urljoin(site.get('url') or "", download_url), True
        except _EnclosureRateLimited:
            raise
        except Exception as e:
            if local_only:
                return None, True
            logger.warn(
                f"{site.get('name')} URL 转换失败（{str(e)}）：site_url={site.get('url')}，"
                f"base_url={base_url}，seed={seed}")
            return self.__get_torrent_urls_from_page(seed=seed, site=site), True

    def __api_base(self, host: Any, sid: Any = None) -> str:
        """
        按 IYUU 站点声明拼 API 基地址

        IYUU 清单的 is_https 标明站点入口协议：0 走 http，其余（1/2）走 https。

        :param host: IYUU 返回的站点入口，可能不带协议
        :param sid: IYUU 站点 ID
        :return: 带协议的基地址
        """
        host = str(host or "").strip().strip("/")
        if not host:
            return ""
        if re.match(r"^https?://", host, flags=re.IGNORECASE):
            return host
        meta = self.iyuu_helper.get_site_info(sid) if sid is not None and self.iyuu_helper else {}
        return f"{'http' if (meta or {}).get('is_https') == 0 else 'https'}://{host}"

    def __api_base_candidates(self, site: dict, iyuu_api_base: str) -> list:
        """
        返回换取下载链接时依次尝试的 API 基地址

        MP 站点地址优先，其次 IYUU 清单主机；站点地址填的就是注册域名时，再按 IYUU 主机的
        子域前缀换到站点域名，覆盖站点已换域名、IYUU 清单尚未跟上的窗口期。注册域名兜底之后
        再试 ``api.`` 子域：M-Team 这类站点的取种接口只在 API 子域上，网页域名对 /api 一律 403。

        :param site: MoviePilot 维护的站点信息，需包含 url 与 domain
        :param iyuu_api_base: 按 IYUU 清单拼出的带协议基地址
        :return: 候选基地址列表，去重由调用方处理
        """
        site_url = (site.get("url") or "").rstrip("/")
        registered = self.__registered_domain(site.get("domain") or site_url)
        scheme = iyuu_api_base.split("://")[0].lower() if "://" in (iyuu_api_base or "") else "https"
        # 前缀候选跟随 IYUU 声明的协议，注册域名兜底仍用 https
        candidates = [site_url, iyuu_api_base]
        iyuu_host = re.sub(r"^https?://", "", (iyuu_api_base or "").lower()).strip("/")
        iyuu_registered = self.__registered_domain(iyuu_host)
        prefix = ""
        if iyuu_host and iyuu_registered and iyuu_host != iyuu_registered \
                and iyuu_host.endswith(f".{iyuu_registered}"):
            prefix = iyuu_host[:-len(iyuu_registered) - 1]
        # 站点地址带镜像或入口子域时以用户填的为准，不再拼新主机
        labels = [label for label in re.sub(r"^https?://", "", site_url.lower()).split("/")[0].split(".")
                  if label]
        while len(labels) > 1 and labels[0] in ("api", "www"):
            labels = labels[1:]
        if prefix and registered and ".".join(labels) == registered:
            candidates.append(f"{scheme}://{prefix}.{registered}")
        if registered:
            candidates.append(f"https://{registered}")
            # M-Team 一类站点的取种接口在独立子域，网页域名只提供页面
            candidates.append(f"https://api.{registered}")
        return candidates

    @staticmethod
    def __registered_domain(url: Optional[str]) -> str:
        """
        取注册域名，忽略协议与子域并保留多级公共后缀

        :param url: 站点地址、域名或站点标识
        :return: 注册域名，无法解析时为空字符串
        """
        labels = [label for label in re.sub(r"^https?://", "", (url or "").lower()).split("/")[0].split(".")
                  if label]
        # api./www. 是常见入口前缀，去掉后 api.m-team.cc 与 m-team.cc 归一到同一注册域
        while len(labels) > 1 and labels[0] in ("api", "www"):
            labels = labels[1:]
        if len(labels) < 2:
            return "".join(labels)
        # 二级公共后缀（com.cn / co.uk / com.au…）要多取一段，ccTLD 固定为两字母
        suffix = 3 if len(labels) >= 3 and len(labels[-1]) == 2 \
            and labels[-2] in ("com", "net", "org", "edu", "co") else 2
        return ".".join(labels[-suffix:])

    @classmethod
    def __domain_body(cls, url: Optional[str]) -> str:
        """
        取域名主体，忽略协议、子域和公共后缀，便于跨后缀匹配同一站点

        :param url: 站点地址、域名或站点标识
        :return: 归一化后的域名主体，无法解析时为空字符串
        """
        registered = cls.__registered_domain(url)
        return registered.rsplit(".", 1)[0] if "." in registered else registered

    @staticmethod
    def __site_ua(site: Optional[dict]) -> str:
        """
        按「站点配置 > 通用站点配置 > 全局默认值」解析请求 User-Agent

        :param site: 站点配置
        :return: 实际使用的 User-Agent
        """
        return _resolve_site_user_agent(
            (site or {}).get("ua"),
            getattr(settings, "SITE_USER_AGENT", None),
            settings.USER_AGENT,
        )

    def __get_site_by_iyuu(self, sid: Any, sites_helper: Any) -> Optional[dict]:
        """
        按 IYUU 站点信息匹配 MoviePilot 站点，站点名称不同也能对上

        依次比较注册域名、域名主体、IYUU 站点标识、站点昵称，命中需唯一；
        已配置辅种站点范围时只在该范围内匹配。

        :param sid: IYUU 返回的站点 ID
        :param sites_helper: 站点助手
        :return: 命中的站点配置，未命中或命中不唯一时返回 None
        """
        meta = self.iyuu_helper.get_site_info(sid) or {}
        indexers = sites_helper.get_indexers() or []
        if self._sites:
            selected = {str(site_id) for site_id in self._sites}
            indexers = [site for site in indexers if str(site.get("id")) in selected]
        return self.__match_site_by_iyuu(meta, indexers)

    def __site_domains(self, site: dict) -> set:
        """本机站点的域名主体集合，兼顾站点标识与入口地址"""
        return {body for body in (self.__domain_body(site.get("domain")),
                                  self.__domain_body(site.get("url"))) if body}

    def __iyuu_domains(self, meta: dict) -> set:
        """IYUU 站点的域名主体集合，兼顾注册域名与站点标识"""
        return {body for body in (self.__domain_body(meta.get("base_url")),
                                  self.__domain_body(meta.get("site"))) if body}

    def __iyuu_site_matches(self, meta: dict, site: dict) -> bool:
        """按统一口径判断 IYUU 站点与本机站点是否命中"""
        if not isinstance(meta, dict) or not isinstance(site, dict):
            return False
        if self.__iyuu_domains(meta) & self.__site_domains(site):
            return True
        name = str(meta.get("nickname") or "").strip().lower()
        if name and name == str(site.get("name") or "").strip().lower():
            return True
        slug = self.__compact(meta.get("site"))
        return bool(slug and slug == self.__compact(site.get("name")))

    def __match_site_by_iyuu(self, meta: dict, indexers: list,
                             log_match: bool = True) -> Optional[dict]:
        """
        按 IYUU 站点信息匹配本机站点，供取种与站点上报共用同一口径

        :param meta: IYUU 站点信息（base_url / site / nickname）
        :param indexers: 候选本机站点列表
        :param log_match: 是否输出命中日志，批量匹配时可关闭
        :return: 命中的站点配置，未命中或命中不唯一时返回 None
        """
        if not isinstance(meta, dict) or not meta:
            return None
        base_url = meta.get("base_url") or ""
        slug = meta.get("site") or ""
        keys = {
            "domain": self.__domain_body(base_url),
            "slug": self.__domain_body(slug),
            "name": str(meta.get("nickname") or "").strip().lower(),
            "compact": self.__compact(slug),
        }
        for level, key, getter in (
                ("domain", keys["domain"], lambda site: self.__site_domains(site)),
                ("slug", keys["slug"], lambda site: self.__site_domains(site)),
                ("name", keys["name"], lambda site: {str(site.get("name") or "").strip().lower()}),
                # 站点名常写成 M-Team 这类，去掉分隔符后与 IYUU 标识比对
                ("compact", keys["compact"], lambda site: {self.__compact(site.get("name"))}),
        ):
            if not key:
                continue
            matched = [site for site in indexers if key in getter(site)]
            if len(matched) == 1:
                site = matched[0]
                if log_match:
                    # 同名不同域名可能是换域名，也可能是同名站点，留痕便于核对
                    across_domains = level == "name" and \
                        self.__domain_body(base_url) not in self.__site_domains(site)
                    logger.debug(f"辅种站点匹配：{meta.get('nickname')} {base_url} -> {site.get('domain')}"
                                 + ("（按名称匹配到不同域名）" if across_domains else ""))
                return site
        return None

    def __report_sids(self) -> list:
        """
        把本机已启用的站点映射为 IYUU 站点 ID，只上报实际会参与辅种的站点

        反向按取种同口径在勾选范围内反查本机站点，未覆盖的站点用同源规则正向兜底。

        :return: 命中的 IYUU 站点 ID 列表
        """
        all_sites = self.iyuu_helper.get_all_sites() if self.iyuu_helper else {}
        if not all_sites:
            return []
        indexers = SitesHelper().get_indexers() or []
        selected = {str(site_id) for site_id in self._sites} if self._sites else None
        selected_sites = [site for site in indexers
                          if not selected or str(site.get("id")) in selected]
        sids = []
        covered = set()
        for sid, meta in all_sites.items():
            site = self.__match_site_by_iyuu(meta, selected_sites, log_match=False)
            if not site:
                continue
            if sid not in sids:
                sids.append(sid)
            covered.add(str(site.get("id")))
        for site in selected_sites:
            site_id = str(site.get("id"))
            if site_id in covered:
                continue
            matched = [sid for sid, meta in all_sites.items()
                       if self.__iyuu_site_matches(meta, site)]
            if len(matched) == 1:
                if matched[0] not in sids:
                    sids.append(matched[0])
                covered.add(site_id)
        unmatched = [site.get("name") or site.get("domain")
                     for site in selected_sites if str(site.get("id")) not in covered]
        logger.debug(f"本次上报 IYUU 站点数：{len(sids)}/{len(selected_sites)}"
                     + (f"，未匹配 IYUU 站点：{'、'.join(str(name) for name in unmatched)}"
                        if unmatched else ""))
        return sids

    def __log_fallback_candidate_stats(self, seed_list: dict):
        """
        回退全量上报后按候选归属站点打一条 DEBUG 统计，区分本机缺站与未勾选站点

        :param seed_list: IYUU 返回的 hash → torrent 列表
        """
        if not getattr(self.iyuu_helper, "fallback_attempted", False) \
                or getattr(self, "_fallback_stats_logged", False):
            return
        if not isinstance(seed_list, dict) or not seed_list:
            return
        self._fallback_stats_logged = True
        selected = {str(site_id) for site_id in self._sites} if self._sites else None
        counts: dict = {}
        raw_sids: dict = {}
        for seed_info in seed_list.values():
            if not isinstance(seed_info, dict):
                continue
            items = seed_info.get("torrent")
            if not isinstance(items, list):
                items = [items]
            for seed in items:
                if isinstance(seed, dict) and seed.get("sid") is not None:
                    sid = seed.get("sid")
                    key = str(sid)
                    counts[key] = counts.get(key, 0) + 1
                    raw_sids.setdefault(key, sid)
        if not counts:
            return
        unmatched: dict = {}
        unselected: dict = {}
        indexers = SitesHelper().get_indexers() or []
        for key, count in counts.items():
            meta = self.iyuu_helper.get_site_info(raw_sids[key]) or {}
            site = self.__match_site_by_iyuu(meta, indexers, log_match=False)
            if not site:
                unmatched[key] = count
            elif selected and str(site.get("id")) not in selected:
                unselected[key] = count
        logger.debug(
            f"回退全量后候选来自 {len(counts)} 个站点、{sum(counts.values())} 条，"
            f"无法匹配本机站点 {len(unmatched)} 个/{sum(unmatched.values())} 条"
            + (f"，不在已勾选辅种站点 {len(unselected)} 个/{sum(unselected.values())} 条"
               if unselected else "")
        )

    @staticmethod
    def __compact(text: Optional[str]) -> str:
        """
        压缩空白与分隔符并小写，用于站点名与 IYUU 站点标识的宽松比对

        保留中文等非 ASCII 字符：「PT时间」压缩后是 "pt时间"，不会被削成 "pt" 误配到别的站。

        :param text: 站点名或站点标识
        :return: 归一化后的文本
        """
        return re.sub(r"[\s\-_.·]+", "", (text or "").lower())

    def __rss_passkey(self, rssurl: str, domains: set) -> Optional[str]:
        """
        从 RSS 链接中取属于站点配置域名的 passkey，第三方域名中的值不采用

        :param rssurl: 站点配置的 RSS 链接
        :param domains: 站点配置的域名主体集合
        :return: 属于本站的 passkey，未命中时返回 None
        """
        if not domains:
            return None
        for scheme in re.finditer(r"https?://", rssurl, flags=re.IGNORECASE):
            candidate = re.split(r"[\s\"'<>]", rssurl[scheme.start():], maxsplit=1)[0]
            parsed = urlparse(candidate)
            passkey = dict(parse_qsl(parsed.query, keep_blank_values=True)).get("passkey")
            if not passkey or not re.fullmatch(r"[A-Za-z0-9_-]{8,}", passkey):
                continue
            if self.__domain_body(parsed.hostname) in domains:
                return passkey
        return None

    def __get_passkey(self, site: dict) -> Optional[str]:
        """
        取站点的 passkey：优先读站点配置，缺失时从本站域名下的 RSS 链接提取

        MoviePilot 站点配置不保存 passkey，RSS 链接通常带有当前账号的 passkey；
        只采用与站点配置 domain/url 同域（允许子域）的链接，不额外访问站点。

        :param site: MoviePilot 维护的站点信息，需包含 domain、url、rss
        :return: passkey，取不到时返回 None
        """
        configured = str(site.get("passkey") or "").strip()
        if configured:
            return configured
        domain = site.get("domain") or site.get("url") or ""
        cached = self.__dict__.setdefault("_passkeys", {})
        if domain and domain in cached:
            return cached.get(domain)
        domains = self.__site_domains(site)
        rssurl = str(site.get("rss") or "").strip()
        passkey = None
        for _ in range(3):
            passkey = self.__rss_passkey(rssurl, domains)
            if passkey:
                break
            decoded = unquote(rssurl)
            if decoded == rssurl:
                break
            rssurl = decoded
        if passkey and domain:
            cached[domain] = passkey
        return passkey

    def __get_rss_key(self, site: dict, local_only: bool = False) -> Optional[str]:
        """
        取站点的 rsskey：优先读配置的 RSS 链接，空白时从站点页面提取

        :param site: MoviePilot 维护的站点信息，需包含 rss、url
        :param local_only: 仅解析已配置链接或复用本轮缓存，不访问首页
        :return: rsskey，取不到时返回 None
        """
        rssurl = site.get("rss") or ""
        for pattern in (r"/rss/\d+\.(\w+)", r"rsskey=(\w{8,})"):
            match = re.search(pattern, rssurl)
            if match:
                return match.group(1)
        domain = site.get("domain") or ""
        if domain and domain in self._rss_keys:
            return self._rss_keys.get(domain)
        if local_only:
            return None
        site_url = (site.get("url") or "").rstrip("/")
        if not site_url:
            return None
        res = RequestUtils(cookies=site.get("cookie"),
                           ua=self.__site_ua(site),
                           proxies=settings.PROXY if site.get("proxy") else None
                           ).get_res(url=f"{site_url}/")
        _check_enclosure_limit(res)
        text = getattr(res, "text", "") or ""
        # 页面上的下载链接形如 torrents/download/123.<rsskey>
        for pattern in (r"/rss/\d+\.(\w+)", r"rsskey=(\w{8,})", r"download/\d+\.(\w{8,})"):
            match = re.search(pattern, text)
            if match:
                if domain:
                    self._rss_keys[domain] = match.group(1)
                return match.group(1)
        return None

    def __get_downhash_torrent_url(self, seed: dict, site: dict, base_url: str) -> Optional[str]:
        """
        用站点 API 按种子标题换取下载凭证（downhash），换到即可免 Cookie 取种

        详情页被站点两步验证拦截时，这条链路仍可用。

        站点重封装后 info_hash 会与 IYUU 记录不一致，此时按 IYUU 给的站点种子ID关联。

        :param seed: IYUU 返回的种子信息，需包含 torrent_id 与 info_hash
        :param site: MoviePilot 维护的站点信息，需包含 url 与 apikey
        :param base_url: IYUU 返回的种子下载地址模板
        :return: 下载链接，换取失败时返回 None
        """
        apikey = (site.get("apikey") or "").strip()
        site_url = (site.get("url") or "").rstrip("/")
        keyword = self._hash_names.get(seed.get("info_hash") or "") or seed.get("name")
        if not apikey:
            self._downhash_note = "站点apikey未配置"
            return None
        if not site_url:
            self._downhash_note = "站点地址未配置"
            return None
        if not keyword:
            # IYUU 不下发种子名称，本地也没扫到同 hash 的任务名
            self._downhash_note = "无可用种子名称"
            return None
        # 检索按标题匹配，长标题经常搜不到，从完整标题逐级缩到首个词
        keywords = [keyword, keyword[:40], keyword[:24], re.split(r"[.\s\[]", keyword)[0]]
        keywords = [item for item in dict.fromkeys(keywords) if item and len(item) >= 4]
        info_hash = str(seed.get("info_hash") or "").lower()
        torrent_id = str(seed.get("torrent_id") or "")
        for keyword in keywords:
            res = RequestUtils(
                headers={
                    "x-api-key": apikey,
                    "Accept": "application/json",
                    "Content-Type": "application/json"
                },
                ua=self.__site_ua(site)
            ).post_res(f"{site_url}/api/v1/torrent/search",
                       json={"keyword": keyword, "page_number": 0, "page_size": 50, "visible": 1})
            _check_enclosure_limit(res)
            if not res:
                logger.warn(f"{site.get('name')} 下载凭证接口无响应：{seed.get('torrent_id')}")
                self._downhash_note = "下载凭证接口无响应"
                return None
            try:
                torrents = res.json().get("data") or []
            except ValueError:
                logger.warn(f"{site.get('name')} 下载凭证接口响应解析失败：{seed.get('torrent_id')}")
                self._downhash_note = "下载凭证接口响应异常"
                return None
            picked = None
            for torrent in torrents if isinstance(torrents, list) else []:
                if not isinstance(torrent, dict) or not torrent.get("downhash"):
                    continue
                if str(torrent.get("info_hash") or "").lower() == info_hash:
                    picked = torrent
                    break
                if torrent_id and str(torrent.get("id") or "") == torrent_id:
                    # 先记下站点种子ID命中的候选，继续找 info_hash 一致的那条
                    picked = picked or torrent
            if not picked:
                continue
            if str(picked.get("info_hash") or "").lower() != info_hash:
                logger.info(f"{site.get('name')} 站点种子与目标 info_hash 不一致，"
                            f"按站点种子ID取下载凭证：{torrent_id}")
            download_url = (base_url or "").replace("id={}", "id={id}")
            for placeholder, value in (("{id}", picked.get("id")),
                                       ("{hash}", picked.get("downhash")),
                                       ("{downHash}", picked.get("downhash")),
                                       ("{uid}", ""),
                                       ("{passkey}", "")):
                download_url = download_url.replace(placeholder, str(value))
            if "{" in download_url:
                self._downhash_note = "下载模板存在未支持的占位符"
                return None
            download_url = re.sub(r"([&?])hash=", r"\1downhash=", download_url, flags=re.IGNORECASE)
            download_url = re.sub(r"[&?](?:uid|passkey)=", "", download_url, flags=re.IGNORECASE)
            return urljoin(f"{site_url}/", download_url)
        self._downhash_note = "站点上未搜到该种子"
        return None

    def __get_site_user_id(self, site: dict) -> Optional[str]:
        """
        取站点的用户ID，优先读站点配置，缺失时按域名查站点数据。

        :param site: MoviePilot 维护的站点信息
        :return: 纯数字的用户ID，取不到时返回 None
        """
        user_id = str(site.get("uid") or "").strip()
        if user_id.isdigit():
            return user_id
        if not self._site_user_ids:
            self._site_user_ids = {
                row.domain: row.userid
                for row in SiteOper().get_userdata_latest() or []
                if row.domain and row.userid
            }
        # 站点数据里的域名可能不带 www 或带子域，按域名后缀比对
        for host in (site.get("domain"), urlparse(site.get("url") or "").hostname):
            host = str(host or "").strip().lower()
            if not host:
                continue
            for domain, userid in self._site_user_ids.items():
                domain = str(domain or "").strip().lower()
                if domain and (host == domain or host.endswith(f".{domain}") or domain.endswith(f".{host}")):
                    found = str(userid or "").strip()
                    if found.isdigit():
                        return found
        return None

    def __get_torrent_urls_from_page(self, seed: dict, site: dict) -> list:
        """
        从详情页面获取候选种子链接

        详情页地址优先用 IYUU 声明的模板，缺失时回退 details.php；候选按 xpath 顺序收集，
        带 passkey/authkey/sign/torrent_pass 的链接排前面，由调用方逐个校验 info_hash。
        """
        if not site.get('url'):
            logger.warn(f"站点 {site.get('name')} 未获取站点地址，无法获取种子下载链接")
            return []
        try:
            page_url = self.__details_page_url(seed=seed, site=site)
            logger.info(f"正在获取种子下载链接：{page_url} ...")
            res = RequestUtils(
                cookies=site.get("cookie"),
                ua=self.__site_ua(site),
                proxies=settings.PROXY if site.get("proxy") else None
            ).get_res(url=page_url)
            _check_enclosure_limit(res)
            if res is None or res.status_code not in (200, 500):
                logger.error(f"获取种子下载链接失败，请求失败：{page_url}，{res.status_code if res else ''}")
                return []
            if "charset=utf-8" in res.text or "charset=UTF-8" in res.text:
                res.encoding = "UTF-8"
            else:
                res.encoding = res.apparent_encoding
            if not res.text:
                logger.warn(f"获取种子下载链接失败，页面内容为空：{page_url}")
                return []
            # 用 xpath 从页面里收集候选下载链接
            html = etree.HTML(res.text)
            candidates = []
            for xpath in self._torrent_xpaths:
                for found in html.xpath(xpath):
                    download_url = self.__absolute_url(found, site.get('url'))
                    if download_url and download_url not in candidates \
                            and self.__is_torrent_link(download_url, site.get('url')):
                        candidates.append(download_url)
            if not candidates:
                logger.warn(f"获取种子下载链接失败，未找到下载链接：{page_url}")
                return []
            # 带站点凭证的链接更可能直接对应目标种子，排在前面后交由 info_hash 校验
            candidates.sort(key=lambda item: 0 if self.__has_download_credential(item) else 1)
            logger.info(f"获取种子下载链接成功，候选 {len(candidates)} 条")
            return candidates[:self._page_candidate_limit]
        except _EnclosureRateLimited:
            raise
        except Exception as e:
            logger.warn(f"获取种子下载链接失败：{str(e)}")
            return []

    def __details_page_url(self, seed: dict, site: dict) -> str:
        """按 IYUU 详情页模板拼装详情页地址，模板缺失或残留占位符时回退默认形态。"""
        template = ""
        if self.iyuu_helper:
            template = (self.iyuu_helper.get_site_pages(seed.get("sid")) or {}).get("details_page") or ""
        template = template or "details.php?id={id}&hit=1"
        torrent_id = str(seed.get("torrent_id"))
        url = template.replace("id={}", "id={id}")
        url = url.replace("{}", torrent_id).replace("{id}", torrent_id)
        if "{" in url:
            url = f"details.php?id={torrent_id}&hit=1"
        return urljoin(site.get('url') or "", url)

    @staticmethod
    def __absolute_url(url: str, site_url: str) -> Optional[str]:
        """把页面里的相对链接补成绝对地址，空值与非 http 协议返回 None。"""
        url = str(url or "").strip()
        if not url or url.lower().startswith(("javascript:", "#", "mailto:")):
            return None
        if url.startswith("http"):
            return url
        return urljoin(site_url or "", url)

    @staticmethod
    def __is_torrent_link(url: str, site_url: str) -> bool:
        """排除跨域链接与静态资源，其余交给 info_hash 校验。"""
        host = urlparse(url).hostname or ""
        site_host = urlparse(site_url or "").hostname or ""
        if not host:
            return False
        if site_host and not (host == site_host or host.endswith(f".{site_host}")
                              or site_host.endswith(f".{host}")):
            return False
        return not re.search(r"\.(?:css|js|png|jpe?g|gif|svg|ico|woff2?)$", urlparse(url).path.lower())

    @staticmethod
    def __has_download_credential(url: str) -> bool:
        """判断链接是否带站点下载凭证。"""
        return bool(re.search(r"[?&](?:passkey|authkey|sign|torrent_pass)=", url, flags=re.IGNORECASE))

    @staticmethod
    def __torrent_info_hash(content: bytes) -> str:
        """
        从种子文件内容计算 info_hash：只认顶层字典里键为 info 的值，
        避免 announce/comment 等处出现的 "4:info" 造成误判。
        """
        try:
            if content[:1] != b"d":
                return ""
            pos = 1
            while pos < len(content):
                if content[pos:pos + 1] == b"e":
                    return ""
                colon = content.index(b":", pos)
                key_length = int(content[pos:colon])
                key = content[colon + 1:colon + 1 + key_length]
                value_start = colon + 1 + key_length
                value_end = IYUUAutoSeed.__bencode_end(content, value_start)
                if not value_end:
                    return ""
                if key == b"info":
                    return hashlib.sha1(content[value_start:value_end]).hexdigest()
                pos = value_end
            return ""
        except (ValueError, IndexError):
            return ""

    @staticmethod
    def __bencode_end(content: bytes, pos: int) -> int:
        """返回 pos 处 bencode 值结束后的偏移，无法解析时返回 0。"""
        char = content[pos:pos + 1]
        if char == b"i":
            return content.index(b"e", pos) + 1
        if char.isdigit():
            colon = content.index(b":", pos)
            return colon + 1 + int(content[pos:colon])
        if char not in (b"l", b"d"):
            return 0
        depth, index = 0, pos
        while index < len(content):
            current = content[index:index + 1]
            if current in (b"l", b"d"):
                depth += 1
                index += 1
            elif current == b"e":
                depth -= 1
                index += 1
                if depth == 0:
                    return index
            elif current == b"i":
                index = content.index(b"e", index) + 1
            elif current.isdigit():
                colon = content.index(b":", index)
                index = colon + 1 + int(content[index:colon])
            else:
                return 0
        return 0

    def stop_service(self):
        """
        退出插件
        """
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._event.set()
                    self._scheduler.shutdown()
                    self._event.clear()
                self._scheduler = None
        except Exception as e:
            logger.warning(f"停止辅种服务异常：{e}")

    def __custom_sites(self) -> List[Any]:
        custom_sites = []
        custom_sites_config = self.get_config("CustomSites")
        if custom_sites_config and custom_sites_config.get("enabled"):
            custom_sites = custom_sites_config.get("sites")
        return custom_sites

    @eventmanager.register(EventType.SiteDeleted)
    def site_deleted(self, event):
        """
        删除对应站点选中
        """
        site_id = event.event_data.get("site_id")
        config = self.get_config()
        if config:
            sites = config.get("sites")
            if sites:
                if isinstance(sites, str):
                    sites = [sites]

                # 删除对应站点
                if site_id:
                    sites = [site for site in sites if str(site) != str(site_id)]
                else:
                    # 清空
                    sites = []

                # 若无站点，则停止
                if len(sites) == 0:
                    self._enabled = False

                self._sites = sites
                # 保存配置
                self.__update_config()
