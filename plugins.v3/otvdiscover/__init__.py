import asyncio
import json
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import requests

from app import schemas
from app.sdk.cache import cached
from app.sdk.config import settings
from app.sdk.events import eventmanager, Event
from app.sdk.logging import logger
from app.sdk.media import MediaInfo, MetaInfo
from app.sdk.network import RequestUtils
from app.plugins import _PluginBase
from app.schemas import DiscoverMediaSource, DiscoverSourceEventData, RecommendSourceEventData, Response
from app.schemas.types import ChainEventType, MediaSource, MediaType


class EngineBase:
    """
    内部引擎基类：引擎不作为独立插件注册，由主插件托管数据存取与识别链。

    数据读写统一落到主插件的存储键（OTVDiscover）下；
    首次读取缺失时回退读取原独立插件（IqiyiDiscover/TencentVideoDiscover/
    YoukuDiscover）的历史数据，实现 Cookie 与身份缓存的无缝迁移。
    """

    # 原独立插件ID（数据库存储键），子类可覆盖
    _origin_plugin_id: Optional[str] = None
    # 新键 -> 原独立插件旧键 的回退映射（键名有改动的引擎需覆盖）
    _legacy_keys: Dict[str, str] = {}

    def __init__(self, host: "_PluginBase"):
        self._host = host

    def get_data(self, key: Optional[str] = None, *args, **kwargs) -> Any:
        value = self._host.get_data(key, *args, **kwargs)
        if value is None and key:
            if key in self._legacy_keys and self._origin_plugin_id:
                return self._host.get_data(
                    self._legacy_keys[key], plugin_id=self._origin_plugin_id
                )
            if self._origin_plugin_id:
                return self._host.get_data(key, plugin_id=self._origin_plugin_id)
        return value

    def save_data(self, key: str, value: Any, *args, **kwargs) -> None:
        return self._host.save_data(key, value, *args, **kwargs)

    async def async_get_data(self, key: Optional[str] = None, *args, **kwargs) -> Any:
        value = await self._host.async_get_data(key, *args, **kwargs)
        if value is None and key:
            if key in self._legacy_keys and self._origin_plugin_id:
                return await self._host.async_get_data(
                    self._legacy_keys[key], plugin_id=self._origin_plugin_id
                )
            if self._origin_plugin_id:
                return await self._host.async_get_data(
                    key, plugin_id=self._origin_plugin_id
                )
        return value

    async def async_save_data(self, key: str, value: Any, *args, **kwargs) -> None:
        return await self._host.async_save_data(key, value, *args, **kwargs)

    @property
    def chain(self):
        return self._host.chain





try:
    from cloakbrowser import launch_context
except ImportError:
    launch_context = None


# 爱奇艺频道映射：key 为频道标识，value 为频道名称与 channel_id
IQIYI_CHANNEL_PARAMS = {
    "tv": {"channel_id": "2", "name": "电视剧"},
    "movie": {"channel_id": "1", "name": "电影"},
    "anime": {"channel_id": "4", "name": "动漫"},
    "variety": {"channel_id": "6", "name": "综艺"},
}

# 筛选分组名称到 filter_params 参数名的映射
# 爱奇艺多个筛选分组共用相同的 query_param，需要映射为独立的参数名
GROUP_MODEL_MAP = {
    "排序": "mode",
    "类型": "type",
    "地区": "area",
    "时间": "year",
    "资费": "pay",
    "付费": "pay",
    "殿堂": "hall",
    "推荐": "recommend",
    "连载": "serial",
    "版本": "version",
    "风格": "style",
    "明星": "star",
    "奖项": "award",
    "剧场": "theater",
}

# 请求头
IQIYI_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.iqiyi.com/",
}

# 爱奇艺筛选数据接口
VIDEOLIB_DATA_URL = "https://mesh.if.iqiyi.com/portal/lw/videolib/data"
# 爱奇艺筛选标签接口
VIDEOLIB_TAG_URL = "https://mesh.if.iqiyi.com/portal/lw/videolib/tag"

# 请求基础参数
# device_id 与 pcv/version 由浏览器自动获取后覆盖，这里的值仅作为兜底
BASE_PARAMS = {
    "uid": "",
    "passport_id": "",
    "ret_num": "60",
    "pcv": "17.121.27187",
    "version": "17.121.27187",
    "device_id": "",
    "session": "",
    "token": "",
    "os": "10.0",
    "conduit_id": "",
    "vip": "0",
    "auth": "",
    "recent_selected_tag": "",
}

# 爱奇艺片库页面，用于获取 Cookie 与设备参数
DISCOVER_PAGE_URL = "https://www.iqiyi.com/list/tv/"
# 从浏览器页面中提取设备参数的脚本：优先读取页面已发出的 videolib 请求参数
DEVICE_PARAMS_SCRIPT = """
() => {
    const entries = performance.getEntriesByType('resource') || [];
    for (const entry of entries) {
        if (entry.name.indexOf('videolib/data') === -1) continue;
        const query = entry.name.split('?')[1] || '';
        const params = new URLSearchParams(query);
        const deviceId = params.get('device_id');
        if (deviceId) {
            return {
                device_id: deviceId,
                pcv: params.get('pcv') || '',
                version: params.get('version') || ''
            };
        }
    }
    return null;
}
"""

# 筛选标签缓存
IQIYI_BASE_UI: Optional[List] = None


def _iqiyi_init_base_ui() -> List[dict]:
    """
    初始化爱奇艺筛选 UI。

    通过 videolib/tag 接口获取各频道的筛选标签，生成 Vuetify 筛选组件。
    每个筛选分组的 model 使用 GROUP_MODEL_MAP 映射为独立的参数名。
    """
    ui = []
    for key, value in IQIYI_CHANNEL_PARAMS.items():
        params = {
            "channel_id": value["channel_id"],
            "tagAdd": "",
            "selected_tag_name": "免费",
            "version": "17.084.26143",
            "device": "4b0c3e7cb568d5e6ccc4bf823293e709",
            "uid": "",
        }
        try:
            res = RequestUtils(headers=IQIYI_HEADERS).get_res(VIDEOLIB_TAG_URL, params=params)
            if res is None or not res.ok:
                logger.warning(f"获取爱奇艺筛选标签失败: {key}")
                continue
            tag_groups = res.json()
        except Exception as err:
            logger.warning(f"获取爱奇艺筛选标签异常: {key} {err}")
            continue
        if not isinstance(tag_groups, list):
            continue
        for group in tag_groups:
            if not group.get("display"):
                continue
            group_name = group.get("group")
            tags = group.get("tags", [])
            if not tags:
                continue
            # 映射分组名称为独立的参数名
            model = GROUP_MODEL_MAP.get(group_name, group_name)
            chip_data = [
                {
                    "component": "VChip",
                    "props": {
                        "filter": True,
                        "tile": True,
                        "value": tag.get("query_value", ""),
                    },
                    "text": tag.get("text", ""),
                }
                for tag in tags
            ]
            ui.append(
                {
                    "component": "div",
                    "props": {
                        "class": "flex justify-start items-center",
                        "show": "{{mtype == '" + key + "'}}",
                    },
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "mr-5"},
                            "content": [
                                {"component": "VLabel", "text": group_name}
                            ],
                        },
                        {
                            "component": "VChipGroup",
                            "props": {"model": model},
                            "content": chip_data,
                        },
                    ],
                }
            )
    return ui


class _IqiyiEngine(EngineBase):
    """
    爱奇艺探索引擎（原 IqiyiDiscover 插件逻辑，由主插件托管）。
    """

    _origin_plugin_id = "IqiyiDiscover"
    _legacy_keys = {"iqiyi_media_identity": "media_identity"}
    """
    爱奇艺探索插件，让探索支持爱奇艺的数据浏览。
    """

    # 插件名称
    plugin_name = "爱奇艺探索"
    # 插件描述
    plugin_desc = "让探索支持爱奇艺的数据浏览。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/iqiyi_A.png"
    # 插件版本
    plugin_version = "2.1.6"
    # 插件作者
    plugin_author = "LLL001a"
    # 作者主页
    author_url = "https://github.com/LLL001a"
    # 插件配置项ID前缀
    plugin_config_prefix = "iqiyidiscover_"
    # 加载顺序
    plugin_order = 99
    # 可使用的用户级别
    auth_level = 1

    # 私有属性
    _enabled = False
    _cookie = ""
    _cookie_refresh_time = 0
    _identity_cache_key = "iqiyi_media_identity"
    _cookie_task = None
    _cookie_lock = threading.Lock()
    _refresh_cron = ""
    # 浏览器获取的设备参数（device_id/pcv/version），硬编码的 device_id 会被爱奇艺风控拦截
    _device_params = {}

    def setup(self, config: dict = None):
        """
        根据配置初始化插件启用状态。

        :param config: 插件配置字典
        """
        global IQIYI_BASE_UI
        if config:
            self._enabled = config.get("enabled")
            # 解析用户提供的 Cookie，兼容标准格式、表格格式和 JSON 格式
            self._cookie = self._parse_cookie(config.get("cookie") or "")
            self._refresh_cron = config.get("refresh_cron") or ""
        if "iqiyipic.com" not in settings.SECURITY_IMAGE_DOMAINS:
            settings.SECURITY_IMAGE_DOMAINS.append("iqiyipic.com")
        IQIYI_BASE_UI = _iqiyi_init_base_ui()
        # 启用插件时，优先复用持久化的 Cookie 与设备参数，避免首次加载慢
        if self._enabled:
            if not self._cookie:
                self._cookie = self.get_data("iqiyi_cookie") or ""
            self._device_params = self.get_data("iqiyi_device_params") or {}
            # 无有效 Cookie 或设备参数时后台预获取，不阻塞插件加载
            if not self._cookie or not self._device_params.get("device_id"):
                self._cookie_task = threading.Thread(target=self._auto_refresh_cookie, daemon=True)
                self._cookie_task.start()

    def get_state(self) -> bool:
        """
        返回插件是否已启用。

        :return: 插件启用状态
        """
        return self._enabled

    def get_module(self) -> Dict[str, Any]:
        """
        返回爱奇艺媒体识别模块。

        :return: 模块方法映射
        """
        return {
            "recognize_media": self.recognize_media,
            "async_recognize_media": self.async_recognize_media,
        }

    @staticmethod
    def get_media_source() -> List[Dict[str, Any]]:
        """
        返回爱奇艺媒体数据源声明。

        :return: 媒体数据源声明列表
        """
        return [
            {
                "name": "爱奇艺",
                "media_source": MediaSource("iqiyi"),
                "media_types": [MediaType.MOVIE, MediaType.TV],
            }
        ]

    async def _save_media_identities(self, items: List[Dict[str, Any]]) -> None:
        """
        保存媒体身份缓存。

        :param items: 媒体数据列表
        """
        identities = await self.async_get_data(self._identity_cache_key) or {}
        for item in items:
            media_id = str(item.get("album_id") or item.get("entity_id") or "")
            title = item.get("display_name") or item.get("title")
            if not media_id or not title:
                continue
            identities[media_id] = {
                "title": title,
                "year": self.__get_year(item),
            }
        await self.async_save_data(self._identity_cache_key, dict(list(identities.items())[-2000:]))

    def _get_media_identity(self, media_id: str) -> Dict[str, Any]:
        """
        获取媒体身份缓存。

        :param media_id: 爱奇艺媒体ID
        :return: 媒体身份字典
        """
        identities = self.get_data(self._identity_cache_key) or {}
        return identities.get(str(media_id)) or {}

    def _remember_media_identity(
        self, media_id: str, title: str, year: Optional[str]
    ) -> None:
        """
        记住媒体身份。

        :param media_id: 爱奇艺媒体ID
        :param title: 标题
        :param year: 年份
        """
        identities = self.get_data(self._identity_cache_key) or {}
        identities[str(media_id)] = {
            "title": title,
            "year": year,
        }
        self.save_data(self._identity_cache_key, dict(list(identities.items())[-2000:]))

    @staticmethod
    def _normalize_media_type(mtype: Any) -> Optional[MediaType]:
        """
        规范化媒体类型。

        :param mtype: 媒体类型
        :return: MediaType 枚举或 None
        """
        if isinstance(mtype, MediaType):
            return mtype
        try:
            return MediaType(mtype) if mtype else None
        except (TypeError, ValueError):
            return None

    def recognize_media(
        self,
        meta: Any = None,
        mtype: Any = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        episode_group: Optional[str] = None,
        cache: bool = True,
        **kwargs: Any,
    ) -> Any:
        """
        通过爱奇艺媒体ID识别媒体信息。

        :param meta: 已知媒体元数据
        :param mtype: 媒体类型
        :param media_source: 媒体来源
        :param media_id: 爱奇艺媒体ID
        :param episode_group: 剧集组
        :param cache: 是否使用 MoviePilot 识别缓存
        :return: 识别成功返回媒体信息，否则返回 None
        """
        if (
            str(media_source or "").lower()
            not in {
                "iqiyi",
                "iqiyidiscover",
            }
            or not media_id
        ):
            return None
        media_type = self._normalize_media_type(mtype or getattr(meta, "type", None))
        source_media = self._get_media_identity(str(media_id))
        title = source_media.get("title") or getattr(meta, "title", None)
        year = source_media.get("year") or getattr(meta, "year", None)
        if not title:
            return None
        self._remember_media_identity(str(media_id), title, str(year) if year else None)
        recognize_meta = MetaInfo(title=title)
        recognize_meta.year = str(year) if year else None
        recognize_meta.type = media_type
        mediainfo = self.chain.run_module(
            "recognize_media",
            meta=recognize_meta,
            mtype=media_type,
            media_source=MediaSource.TMDB,
            media_id=None,
            episode_group=episode_group,
            cache=cache,
        )
        if not mediainfo:
            return None
        mediainfo.media_source = MediaSource("iqiyi")
        mediainfo.media_id = str(media_id)
        return mediainfo

    async def async_recognize_media(
        self,
        meta: Any = None,
        mtype: Any = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        episode_group: Optional[str] = None,
        cache: bool = True,
        **kwargs: Any,
    ) -> Any:
        """
        异步通过爱奇艺媒体ID识别媒体信息。

        :param meta: 已知媒体元数据
        :param mtype: 媒体类型
        :param media_source: 媒体来源
        :param media_id: 爱奇艺媒体ID
        :param episode_group: 剧集组
        :param cache: 是否使用 MoviePilot 识别缓存
        :return: 识别成功返回媒体信息，否则返回 None
        """
        if (
            str(media_source or "").lower()
            not in {
                "iqiyi",
                "iqiyidiscover",
            }
            or not media_id
        ):
            return None
        media_type = self._normalize_media_type(mtype or getattr(meta, "type", None))
        source_media = self._get_media_identity(str(media_id))
        title = source_media.get("title") or getattr(meta, "title", None)
        year = source_media.get("year") or getattr(meta, "year", None)
        if not title:
            return None
        identities = await self.async_get_data(self._identity_cache_key) or {}
        identities[str(media_id)] = {
            "title": title,
            "year": str(year) if year else None,
        }
        await self.async_save_data(
            self._identity_cache_key, dict(list(identities.items())[-2000:])
        )
        recognize_meta = MetaInfo(title=title)
        recognize_meta.year = str(year) if year else None
        recognize_meta.type = media_type
        mediainfo = await self.chain.async_run_module(
            "async_recognize_media",
            meta=recognize_meta,
            mtype=media_type,
            media_source=MediaSource.TMDB,
            media_id=None,
            episode_group=episode_group,
            cache=cache,
        )
        if not mediainfo:
            return None
        mediainfo.media_source = MediaSource("iqiyi")
        mediainfo.media_id = str(media_id)
        return mediainfo

    def _auto_refresh_cookie(self) -> bool:
        """
        使用 CloakBrowser 自动获取爱奇艺 Cookie。

        通过浏览器访问爱奇艺片库页面，自动完成验证并获取有效 Cookie（含 __dfp 设备指纹），
        用于绕过爱奇艺风控。使用并发锁确保同一时间只有一个获取任务，避免多个浏览器实例并发。

        :return: 是否成功获取 Cookie
        """
        if launch_context is None:
            logger.warning("CloakBrowser 不可用，无法自动获取 Cookie，请手动配置")
            return False
        # 并发锁：同一时间只允许一个 Cookie 获取任务，避免多个浏览器实例并发
        if not self._cookie_lock.acquire(blocking=False):
            # 已有获取任务在运行，等待其完成后复用结果
            logger.info("已有 Cookie 获取任务在运行，等待其完成")
            with self._cookie_lock:
                pass
            return bool(self._cookie)
        context = None
        page = None
        cookies = []
        try:
            logger.info("正在通过 CloakBrowser 自动获取爱奇艺 Cookie...")
            context = launch_context(headless=True)
            page = context.new_page()
            # 访问爱奇艺片库页面，触发验证并生成 Cookie（含 __dfp）
            # 只用 domcontentloaded：页面存在长连接请求，networkidle 永远不会达成
            page.goto(DISCOVER_PAGE_URL, timeout=120000, wait_until="domcontentloaded")
            # 等待 __dfp 设备指纹生成，这是绕过风控的关键 Cookie
            try:
                page.wait_for_function("document.cookie.indexOf('__dfp=') !== -1", timeout=20000)
            except Exception as err:
                logger.warning(f"等待爱奇艺 __dfp 生成超时，尝试使用当前 Cookie: {str(err)}")
            # 等待页面发出 videolib 请求，从中提取真实 device_id（硬编码值会被风控拦截）
            device_params = self._extract_device_params(page)
            cookies = context.cookies()
            if not cookies:
                logger.warning("未获取到爱奇艺 Cookie")
                return False
            # 拼接 Cookie 字符串
            cookie_str = "; ".join(
                f"{c.get('name')}={c.get('value')}" for c in cookies if c.get("name") and c.get("value")
            )
            if not cookie_str:
                logger.warning("爱奇艺 Cookie 为空")
                return False
            self._cookie = cookie_str
            self._cookie_refresh_time = time.time()
            # 持久化 Cookie 到插件数据存储，避免覆盖插件配置（enabled 等）
            try:
                self.save_data("iqiyi_cookie", cookie_str)
            except Exception as err:
                logger.warning(f"保存爱奇艺 Cookie 到数据存储失败: {str(err)}")
            self._apply_device_params(device_params)
            logger.info(f"成功获取爱奇艺 Cookie（{len(cookies)} 项）")
            return True
        except Exception as err:
            # 兜底：即使流程中途异常，也尝试使用已经拿到的 Cookie
            if self._apply_fallback_cookies(context, cookies):
                return True
            logger.error(f"自动获取爱奇艺 Cookie 失败: {str(err)}")
            return False
        finally:
            if page:
                try:
                    page.close()
                except Exception:
                    pass
            if context:
                try:
                    context.close()
                except Exception:
                    pass
            # 释放并发锁
            try:
                self._cookie_lock.release()
            except RuntimeError:
                pass

    @staticmethod
    def _extract_device_params(page: Any) -> Dict[str, str]:
        """
        从浏览器页面中提取爱奇艺真实设备参数。

        爱奇艺会校验 device_id，硬编码的固定值会被风控拦截并返回空数据，
        因此需要复用页面自身发出的 videolib 请求中的 device_id、pcv、version。

        注意：页面首次发出的 videolib 请求携带的 device_id 尚未被激活，直接复用仍会返回空数据；
        必须等页面第二次请求（此时已能拿到数据）后再提取，实测该值可稳定复用。

        :param page: Playwright 页面对象
        :return: 设备参数字典，提取失败时返回空字典
        """
        try:
            page.wait_for_function(
                "() => (performance.getEntriesByType('resource') || [])"
                ".filter(e => e.name.indexOf('videolib/data') !== -1).length >= 2",
                timeout=20000,
            )
        except Exception as err:
            logger.warning(f"等待爱奇艺页面完成数据请求超时，设备参数可能未激活: {str(err)}")
        try:
            params = page.evaluate(DEVICE_PARAMS_SCRIPT)
        except Exception as err:
            logger.warning(f"提取爱奇艺设备参数失败: {str(err)}")
            return {}
        if not isinstance(params, dict) or not params.get("device_id"):
            logger.warning("未能从页面提取爱奇艺 device_id，将使用已有设备参数")
            return {}
        return {key: value for key, value in params.items() if value}

    def _apply_device_params(self, params: Dict[str, str]) -> None:
        """
        应用并持久化浏览器获取的设备参数。

        :param params: 设备参数字典（device_id/pcv/version）
        """
        if not params or not params.get("device_id"):
            return
        self._device_params = dict(params)
        try:
            self.save_data("iqiyi_device_params", self._device_params)
        except Exception as err:
            logger.warning(f"保存爱奇艺设备参数到数据存储失败: {str(err)}")

    def _apply_fallback_cookies(self, context: Any, cookies: List[Dict[str, Any]]) -> bool:
        """
        异常兜底：尝试使用浏览器上下文中已获取的 Cookie。

        浏览器访问爱奇艺时通常几秒内就会写入 __dfp 等关键 Cookie，即使后续等待步骤超时，
        这些 Cookie 依然有效，不应直接丢弃。

        :param context: Playwright 浏览器上下文
        :param cookies: 已获取的 Cookie 列表（可能为空）
        :return: 是否成功应用 Cookie
        """
        if not cookies and context is not None:
            try:
                cookies = context.cookies()
            except Exception:
                cookies = []
        if not cookies:
            return False
        cookie_str = "; ".join(
            f"{c.get('name')}={c.get('value')}" for c in cookies if c.get("name") and c.get("value")
        )
        if not cookie_str:
            return False
        self._cookie = cookie_str
        self._cookie_refresh_time = time.time()
        try:
            self.save_data("iqiyi_cookie", cookie_str)
        except Exception as err:
            logger.warning(f"保存爱奇艺 Cookie 到数据存储失败: {str(err)}")
        logger.info(f"使用已获取的爱奇艺 Cookie（{len(cookies)} 项）")
        return True

    async def _async_auto_refresh_cookie(self) -> bool:
        """
        异步使用 CloakBrowser 自动获取爱奇艺 Cookie。

        通过 asyncio.to_thread 将同步的浏览器操作放到线程中执行，
        避免在 asyncio 事件循环中使用 Playwright 同步 API 导致报错。

        :return: 是否成功获取 Cookie
        """
        return await asyncio.to_thread(self._auto_refresh_cookie)

    def get_service(self) -> List[Dict[str, Any]]:
        """
        返回插件定时服务列表。

        根据用户配置的定时刷新周期（refresh_cron）后台预刷新爱奇艺 Cookie，
        避免 Cookie 失效后阻塞请求。未配置时不注册定时服务。

        :return: 定时服务列表
        """
        if not self.get_state():
            return []
        if not self._refresh_cron:
            return []
        from apscheduler.triggers.cron import CronTrigger
        try:
            trigger = CronTrigger.from_crontab(self._refresh_cron)
        except Exception as err:
            logger.warning(f"爱奇艺探索定时刷新周期配置无效：{self._refresh_cron} - {err}")
            return []
        return [
            {
                "id": "IqiyiDiscover.RefreshCookie",
                "name": "爱奇艺探索Cookie定时刷新",
                "trigger": trigger,
                "func": self._auto_refresh_cookie,
                "kwargs": {},
            }
        ]

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        返回插件命令列表。

        :return: 命令列表
        """
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        """
        返回插件 API 端点列表。

        :return: API 端点列表
        """
        return [
            {
                "path": "/iqiyi_discover",
                "endpoint": self.iqiyi_discover,
                "methods": ["GET"],
                "summary": "爱奇艺探索数据源",
                "description": "获取爱奇艺探索数据",
                "response_model": schemas.Response[List[schemas.MediaInfo]],
            }
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构。
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cookie",
                                            "label": "爱奇艺 Cookie",
                                            "placeholder": "从爱奇艺浏览器复制 Cookie（含 __dfp）",
                                            "hint": "用于绕过爱奇艺风控，访问 iqiyi.com/list/tv/ 后从浏览器开发者工具复制，支持表格格式",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "props": {"class": "mt-2"},
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "refresh_cron",
                                            "label": "定时刷新 Cookie 周期（Cron 表达式）",
                                            "placeholder": "例如 0 */2 * * *（每 2 小时）",
                                            "hint": "留空则不启用定时刷新；建议每 2 小时刷新一次",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "props": {"class": "mt-1"},
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "div",
                                        "props": {"class": "d-flex align-center flex-wrap"},
                                        "content": [
                                            {
                                                "component": "div",
                                                "props": {"class": "mr-3 text-body-2"},
                                                "text": "快捷周期：",
                                            },
                                            {
                                                "component": "VChip",
                                                "props": {
                                                    "class": "mr-2",
                                                    "onClick": "refresh_cron = '0 */1 * * *'",
                                                },
                                                "text": "每 1 小时",
                                            },
                                            {
                                                "component": "VChip",
                                                "props": {
                                                    "class": "mr-2",
                                                    "onClick": "refresh_cron = '0 */2 * * *'",
                                                },
                                                "text": "每 2 小时",
                                            },
                                            {
                                                "component": "VChip",
                                                "props": {
                                                    "class": "mr-2",
                                                    "onClick": "refresh_cron = '0 */3 * * *'",
                                                },
                                                "text": "每 3 小时",
                                            },
                                            {
                                                "component": "VChip",
                                                "props": {
                                                    "onClick": "refresh_cron = ''",
                                                },
                                                "text": "关闭",
                                            },
                                        ],
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VCard",
                        "props": {
                            "variant": "flat",
                            "class": "mt-3",
                            "color": "surface",
                        },
                        "content": [
                            {
                                "component": "VCardItem",
                                "props": {"class": "px-6 pb-0"},
                                "content": [
                                    {
                                        "component": "VCardTitle",
                                        "props": {"class": "d-flex align-center text-h6"},
                                        "content": [
                                            {
                                                "component": "VIcon",
                                                "props": {
                                                    "style": "color: #16b1ff;",
                                                    "class": "mr-2",
                                                },
                                                "text": "mdi-information",
                                            },
                                            {
                                                "component": "span",
                                                "text": "使用说明",
                                            },
                                        ],
                                    }
                                ],
                            },
                            {"component": "VDivider"},
                            {
                                "component": "VCardText",
                                "props": {"class": "px-6"},
                                "content": [
                                    {
                                        "component": "div",
                                        "props": {"class": "text-body-1"},
                                        "text": "爱奇艺接口有风控，插件会通过浏览器自动获取 Cookie（含 __dfp 设备指纹）以绕过风控。爱奇艺 Cookie 有效时间极短（约 2-3 小时），失效后需重新获取（约 20-30 秒），会导致探索页首次加载变慢。启用「定时刷新 Cookie 周期」（建议每 2 小时）可在后台提前刷新 Cookie，有效改善探索页加载时间。如需手动配置，可访问 iqiyi.com/list/tv/ 后从浏览器开发者工具复制 Cookie 填入上方。",
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
        ], {"enabled": False, "cookie": "", "refresh_cron": ""}

    def get_page(self) -> List[dict]:
        """
        返回插件静态页面列表。

        :return: 静态页面列表
        """
        pass

    async def __request(self, channel_id: str, page: int, filter_params: str = None) -> List[dict]:
        """
        请求爱奇艺筛选数据接口。

        :param channel_id: 频道ID
        :param page: 页码
        :param filter_params: 筛选参数JSON字符串
        :return: 媒体数据列表
        """
        params = dict(BASE_PARAMS)
        params["channel_id"] = channel_id
        params["page_id"] = str(page)
        params["filter"] = filter_params or '{"mode":"11"}'
        headers = dict(IQIYI_HEADERS)
        # 若 Cookie 或设备参数缺失，等待后台预获取完成（共享同一个刷新任务，避免重复抓取）
        if not self._cookie or not self._device_params.get("device_id"):
            if self._cookie_task and self._cookie_task.is_alive():
                await asyncio.to_thread(self._cookie_task.join)
            else:
                # 无进行中的刷新任务时，同步获取（用 asyncio.to_thread 避免阻塞事件循环）
                await asyncio.to_thread(self._auto_refresh_cookie)
            self._cookie_task = None
        self.__apply_request_identity(params, headers)
        try:
            res = RequestUtils(headers=headers).get_res(VIDEOLIB_DATA_URL, params=params)
            if res is None:
                raise ConnectionError("无法连接爱奇艺，请检查网络连接！")
            if not res.ok:
                raise ValueError(f"请求爱奇艺 API失败：{res.text}")
            data = res.json()
            # 风控拦截时返回空数据：若 Cookie 刚同步获取，重试一次；否则后台预刷新，下次请求复用
            if data.get("code") == 0 and not data.get("data"):
                logger.warning("爱奇艺接口返回空数据，可能被风控拦截")
                # 同步获取 Cookie 后重试一次，避免首次打开 404
                if not self._cookie_refresh_time or time.time() - self._cookie_refresh_time < 60:
                    if await self._async_auto_refresh_cookie():
                        self.__apply_request_identity(params, headers)
                        res = RequestUtils(headers=headers).get_res(VIDEOLIB_DATA_URL, params=params)
                        if res is not None and res.ok:
                            data = res.json()
                else:
                    # Cookie 已存在但失效，后台预刷新，下次请求复用
                    threading.Thread(target=self._auto_refresh_cookie, daemon=True).start()
            return data.get("data") or []
        except Exception as err:
            logger.error(f"获取爱奇艺数据失败: {str(err)}")
            raise

    def __apply_request_identity(self, params: Dict[str, str], headers: Dict[str, str]) -> None:
        """
        为请求填充 Cookie 与设备参数。

        设备参数优先使用浏览器获取的真实 device_id，缺失时回退到 Cookie 中的 QC005，
        最后才使用 BASE_PARAMS 的兜底值。

        :param params: 请求参数（会被就地修改）
        :param headers: 请求头（会被就地修改）
        """
        if self._cookie:
            headers["Cookie"] = self._cookie
        device_id = (self._device_params or {}).get("device_id")
        if not device_id and self._cookie:
            device_id = self.__extract_device_id(self._cookie)
        if device_id:
            params["device_id"] = device_id
        for key in ("pcv", "version"):
            value = (self._device_params or {}).get(key)
            if value:
                params[key] = value

    @staticmethod
    def _parse_cookie(raw: str) -> str:
        """
        解析用户提供的 Cookie，转换为标准请求头格式。

        支持以下格式：
        1. 标准格式：``name=value; name=value``
        2. 浏览器开发者工具表格格式：Tab 分隔，第 1 列为 name，第 2 列为 value
        3. JSON 格式：``[{"name": "...", "value": "..."}]``

        :param raw: 用户提供的原始 Cookie 字符串
        :return: 标准 Cookie 字符串（``name=value; name=value``）
        """
        if not raw:
            return ""
        text = raw.strip()
        # JSON 数组格式
        if text.startswith("[") and text.endswith("]"):
            try:
                items = json.loads(text)
                pairs = [
                    f"{item.get('name')}={item.get('value')}"
                    for item in items
                    if isinstance(item, dict) and item.get("name") and item.get("value") is not None
                ]
                if pairs:
                    return "; ".join(pairs)
            except (ValueError, TypeError):
                pass
        # 表格格式：包含 Tab 分隔的多列
        if "\t" in text:
            pairs = []
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                cols = line.split("\t")
                if len(cols) >= 2 and cols[0].strip() and cols[1].strip():
                    pairs.append(f"{cols[0].strip()}={cols[1].strip()}")
            if pairs:
                return "; ".join(pairs)
        # 标准格式：直接返回（去掉多余换行）
        return " ".join(text.split())

    @staticmethod
    def __extract_device_id(cookie: str) -> Optional[str]:
        """
        从 Cookie 中提取设备ID（QC005）。

        :param cookie: Cookie 字符串
        :return: 设备ID，未找到时返回 None
        """
        if not cookie:
            return None
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith("QC005="):
                return part.split("=", 1)[1].strip()
        return None

    async def iqiyi_discover(
        self,
        apikey: str = None,
        mtype: str = "tv",
        mode: str = None,
        type: str = None,
        area: str = None,
        year: str = None,
        pay: str = None,
        hall: str = None,
        recommend: str = None,
        award: str = None,
        theater: str = None,
        page: int = 1,
        count: int = 60,
    ) -> Response[List[schemas.MediaInfo]]:
        """
        获取爱奇艺探索数据。

        :param apikey: API密钥
        :param mtype: 频道类型，tv/movie/anime/variety
        :param mode: 排序方式，11最热/4最新/8高分
        :param type: 类型筛选
        :param area: 地区筛选
        :param year: 年份筛选
        :param pay: 资费筛选，0免费
        :param hall: 殿堂筛选
        :param recommend: 推荐筛选
        :param award: 奖项筛选
        :param theater: 剧场筛选
        :param page: 页码
        :param count: 每页数量
        """
        # 无效令牌不访问爱奇艺，按探索组件合同返回空的统一响应
        if apikey != settings.API_TOKEN:
            return Response(success=True, data=[])
        if mtype not in IQIYI_CHANNEL_PARAMS:
            logger.warning(f"未知的爱奇艺频道类型: {mtype}")
            return Response(success=True, data=[])

        # 探索页面会将 None 参数以字符串 "None"、"null" 或空字符串传递，需清理为 None
        def __clean(value):
            """
            将字符串 "None"、"null" 或空字符串转换为 None。
            """
            if value is None or value == "None" or value == "null" or value == "":
                return None
            return value

        mode = __clean(mode)
        type = __clean(type)
        area = __clean(area)
        year = __clean(year)
        pay = __clean(pay)
        hall = __clean(hall)
        recommend = __clean(recommend)
        award = __clean(award)
        theater = __clean(theater)

        def __movie_to_media(movie_info: dict) -> schemas.MediaInfo:
            """
            电影数据转换为MediaInfo。
            """
            return schemas.MediaInfo(
                type="电影",
                title=movie_info.get("display_name") or movie_info.get("title"),
                year=self.__get_year(movie_info),
                title_year=self.__get_title_year(movie_info),
                media_source=MediaSource("iqiyi"),
                media_id=str(movie_info.get("album_id") or movie_info.get("entity_id")),
                poster_path=self.__get_poster(movie_info),
            )

        def __series_to_media(series_info: dict) -> schemas.MediaInfo:
            """
            电视剧数据转换为MediaInfo。
            """
            return schemas.MediaInfo(
                type="电视剧",
                title=series_info.get("display_name") or series_info.get("title"),
                year=self.__get_year(series_info),
                title_year=self.__get_title_year(series_info),
                media_source=MediaSource("iqiyi"),
                media_id=str(series_info.get("album_id") or series_info.get("entity_id")),
                poster_path=self.__get_poster(series_info),
            )

        try:
            filter_params = {}
            if mode:
                filter_params["mode"] = mode
            if type:
                filter_params["three_category_id_v2"] = type
            if area:
                filter_params["three_category_id_v2"] = area
            if year:
                filter_params["market_release_date_level"] = year
            if pay:
                filter_params["is_purchase"] = pay
            if hall:
                filter_params["smart_tag_v2"] = hall
            if recommend:
                filter_params["smart_tag_v2"] = recommend
            if award:
                filter_params["structure_id"] = award
            if theater:
                filter_params["smart_tag_v2"] = theater
            if not filter_params:
                filter_params = {"mode": "11"}
            result = await self.__request(
                IQIYI_CHANNEL_PARAMS[mtype]["channel_id"],
                page,
                json.dumps(filter_params, ensure_ascii=False),
            )
        except Exception as err:
            logger.error(str(err))
            return Response(success=True, data=[])
        if not result:
            return Response(success=True, data=[])
        # 根据 channel_id 过滤，确保只返回当前频道的准确数据
        target_channel_id = IQIYI_CHANNEL_PARAMS[mtype]["channel_id"]
        result = [item for item in result if str(item.get("channel_id")) == target_channel_id]
        # 剔除"单集"条目：爱奇艺接口会在剧集列表里混入正在更新的单集，
        # 其 display_name 与剧集同名但 album_id 不同，会导致同一部剧重复显示，
        # 且单集只有横版剧照（image_cover 为 /v_ 开头），会被当作海报。
        result = [item for item in result if not self.__is_episode_item(item)]
        if mtype == "movie":
            results = [__movie_to_media(movie) for movie in result]
        else:
            results = [__series_to_media(series) for series in result]
        # 保存媒体身份缓存，供媒体识别使用
        await self._save_media_identities(result)
        return Response(success=True, data=results[:count])

    @staticmethod
    def __is_episode_item(media_info: dict) -> bool:
        """
        判断是否为"单集"条目。

        爱奇艺剧集列表接口会混入正在更新的单集条目，其特征为：
        1. title 带"第N集"（display_name 已被剥离集数，与剧集同名）；
        2. 无高清海报字段，image_cover 为 /v_ 开头的横版剧照；
        3. album_id 与 entity_id 不一致（单集条目两者不同，剧集条目相同）。

        满足任一特征即视为单集条目，避免同一部剧重复显示。

        :param media_info: 爱奇艺媒体数据
        :return: 是否为单集条目
        """
        import re

        title = media_info.get("title") or ""
        if re.search(r"第\s*\d+\s*集", title):
            return True
        cover = media_info.get("image_cover") or ""
        if not (media_info.get("image_url_2x") or media_info.get("image_url_normal")) and "/v_" in cover:
            return True
        album_id = media_info.get("album_id")
        entity_id = media_info.get("entity_id")
        if album_id and entity_id and str(album_id) != str(entity_id):
            return True
        return False

    @staticmethod
    def __get_year(media_info: dict) -> Optional[str]:
        """
        从媒体数据中提取年份。

        :param media_info: 爱奇艺媒体数据
        :return: 年份字符串
        """
        date = media_info.get("date") or {}
        if isinstance(date, dict) and date.get("year"):
            return str(date.get("year"))
        if media_info.get("showDate"):
            return str(media_info.get("showDate")).split("-")[0]
        return None

    @staticmethod
    def __get_title_year(media_info: dict) -> Optional[str]:
        """
        生成标题（年份）格式。

        :param media_info: 爱奇艺媒体数据
        :return: 标题（年份）
        """
        title = media_info.get("display_name") or media_info.get("title")
        year = _IqiyiEngine.__get_year(media_info)
        if title and year:
            return f"{title} ({year})"
        return title

    @staticmethod
    def __get_poster(media_info: dict) -> Optional[str]:
        """
        获取高清海报地址。

        优先使用接口返回的高清字段 image_url_2x（318x424），
        其次从 image_cover 基础地址构造 300x450 高清竖版海报（JPEG），
        最后回退到 image_cover（120x160）。

        :param media_info: 爱奇艺媒体数据
        :return: 海报地址
        """
        # 优先使用接口直接返回的高清海报
        poster = media_info.get("image_url_2x") or media_info.get("image_url_normal")
        if poster:
            return poster
        # 从 image_cover 基础地址构造高清竖版海报
        cover = media_info.get("image_cover")
        if cover:
            import re
            # 去掉尺寸后缀和格式后缀，例如 a_xxx_m_601_m7.avif -> a_xxx_m_601_m7
            base = re.sub(r"_\d+_\d+\.\w+$", "", cover)
            base = re.sub(r"\.\w+$", "", base)
            if base:
                return f"{base}_300_450.jpg"
        return cover

    @staticmethod
    def iqiyi_filter_ui() -> List[dict]:
        """
        爱奇艺过滤参数UI配置。
        """
        mtype_ui = [
            {
                "component": "VChip",
                "props": {"filter": True, "tile": True, "value": key},
                "text": value["name"],
            }
            for key, value in IQIYI_CHANNEL_PARAMS.items()
        ]
        ui = [
            {
                "component": "div",
                "props": {"class": "flex justify-start items-center"},
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "mr-5"},
                        "content": [{"component": "VLabel", "text": "种类"}],
                    },
                    {
                        "component": "VChipGroup",
                        "props": {"model": "mtype"},
                        "content": mtype_ui,
                    },
                ],
            },
        ]
        if IQIYI_BASE_UI:
            for i in IQIYI_BASE_UI:
                ui.append(i)
        return ui

    def discover_source_data(self):
        """
        构建爱奇艺探索数据源定义（由主插件统一注入探索事件）。
        """
        if not self.get_state():
            return None
        iqiyi_source = schemas.DiscoverMediaSource(
            name="爱奇艺",
            media_source=MediaSource("iqiyi"),
            mediaid_prefix="iqiyi",
            api_path=f"plugin/OTVDiscover/iqiyi_discover?apikey={settings.API_TOKEN}",
            filter_params={
                "mtype": "tv",
                "mode": None,
                "type": None,
                "area": None,
                "year": None,
                "pay": None,
                "hall": None,
                "recommend": None,
                "award": None,
                "theater": None,
                "page": 1,
                "count": 60,
            },
            filter_ui=self.iqiyi_filter_ui(),
            depends={
                "mode": ["mtype"],
                "type": ["mtype"],
                "area": ["mtype"],
                "year": ["mtype"],
                "pay": ["mtype"],
                "hall": ["mtype"],
                "recommend": ["mtype"],
                "award": ["mtype"],
                "theater": ["mtype"],
                "page": ["mtype"],
                "count": ["mtype"],
            },
        )
        return iqiyi_source

    def stop_service(self):
        """
        退出插件。
        """
        pass





TENCENT_BASE_UI: Optional[List[Dict[str, Any]]] = None
TENCENT_VIDEO_MEDIA_SOURCE = MediaSource("tencentvideo")

TENCENT_CHANNEL_PARAMS = {
    "tv": {"Id": "100113", "Name": "电视剧"},
    "movie": {"Id": "100173", "Name": "电影"},
    "variety": {"Id": "100109", "Name": "综艺"},
    "anime": {"Id": "100119", "Name": "动漫"},
    "children": {"Id": "100150", "Name": "少儿"},
    "documentary": {"Id": "100105", "Name": "纪录片"},
}

PARAMS = {
    "video_appid": "1000005",
    "vplatform": "2",
    "vversion_name": "8.9.10",
    "new_mark_label_enabled": "1",
}

TENCENT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://v.qq.com/",
}


def _tencent_init_base_ui() -> List[Dict[str, Any]]:
    """
    获取腾讯视频动态筛选 UI

    :return List: 筛选 UI 配置列表
    """

    def get_page_data(channel_id):
        """
        获取指定频道页面的数据

        :param channel_id: 频道 ID
        :return: 频道条目数据列表
        """
        body = {
            "page_params": {
                "channel_id": channel_id,
                "page_type": "channel_operation",
                "page_id": "channel_list_second_page",
            }
        }
        url = "https://pbaccess.video.qq.com/trpc.universal_backend_service.page_server_rpc.PageServer/GetPageData"
        try:
            response = requests.post(
                url,
                params=PARAMS,
                json=body,
                headers=TENCENT_HEADERS,
                timeout=15,
            )
            response.raise_for_status()
            data = response.json().get("data")
            if not data:
                logger.error(f"No data returned for channel_id {channel_id}")
                return []

            module_list_datas = data.get("module_list_datas", [])
            if len(module_list_datas) < 2:
                logger.error(
                    f"module_list_datas has insufficient length for channel_id {channel_id}: {module_list_datas}"
                )
                return []

            module_datas = module_list_datas[1].get("module_datas", [])
            if not module_datas:
                logger.error(f"No module_datas for channel_id {channel_id}")
                return []

            item_data_lists = module_datas[0].get("item_data_lists", {})
            item_datas = item_data_lists.get("item_datas", [])
            if not item_datas:
                logger.warning(f"No item_datas for channel_id {channel_id}")

            return item_datas
        except requests.RequestException as e:
            logger.error(f"Failed to fetch data for channel_id {channel_id}: {str(e)}")
            return []
        except (KeyError, IndexError) as e:
            logger.error(
                f"Invalid response structure for channel_id {channel_id}: {str(e)}"
            )
            return []

    ui = []
    for _key, _ in TENCENT_CHANNEL_PARAMS.items():
        data = []
        all_index = {}
        for item in get_page_data(TENCENT_CHANNEL_PARAMS[_key]["Id"]):
            if str(item.get("item_type")) == "11":
                if item.get("item_params", {}).get("index_name") not in all_index:
                    all_index[item["item_params"]["index_name"]] = []
                    all_index[item["item_params"]["index_name"]].append(item)
                else:
                    all_index[item["item_params"]["index_name"]].append(item)

        for _, value in all_index.items():
            data = [
                {
                    "component": "VChip",
                    "props": {
                        "filter": True,
                        "tile": True,
                        "value": j["item_params"]["option_value"],
                    },
                    "text": j["item_params"]["option_name"],
                }
                for j in value
                if str(j["item_params"].get("option_value", "")) != "-1"
            ]
            if str(value[0]["item_params"].get("option_value", "")) == "-1":
                text = value[0]["item_params"]["option_name"]
            else:
                text = value[0]["item_params"]["index_name"]
            ui.append(
                {
                    "component": "div",
                    "props": {
                        "class": "flex justify-start items-center",
                        "show": "{{mtype == '" + _key + "'}}",
                    },
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "mr-5"},
                            "content": [
                                {
                                    "component": "VLabel",
                                    "text": text,
                                }
                            ],
                        },
                        {
                            "component": "VChipGroup",
                            "props": {
                                "model": value[0]["item_params"]["index_item_key"]
                            },
                            "content": data,
                        },
                    ],
                }
            )

    return ui


class _TencentEngine(EngineBase):
    """
    腾讯视频探索引擎（原 TencentVideoDiscover 插件逻辑，由主插件托管）。
    """

    _origin_plugin_id = "TencentVideoDiscover"
    _legacy_keys = {"tencentvideo_media_identity": "media_identity"}
    """
    腾讯视频探索插件，让探索支持腾讯视频的数据浏览
    """

    # 插件名称
    plugin_name = "腾讯视频探索"
    # 插件描述
    plugin_desc = "让探索支持腾讯视频的数据浏览。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/DDSRem-Dev/MoviePilot-Plugins/main/icons/tencentvideo_A.png"
    # 插件版本
    plugin_version = "3.0.1"
    # 插件作者
    plugin_author = "DDSRem"
    # 作者主页
    author_url = "https://github.com/DDSRem"
    # 插件配置项ID前缀
    plugin_config_prefix = "tencentvideodiscover_"
    # 加载顺序
    plugin_order = 99
    # 可使用的用户级别
    auth_level = 1

    # 私有属性
    _enabled = False
    _identity_cache_key = "tencentvideo_media_identity"

    def setup(self, config: dict = None):
        """
        根据配置初始化插件启用状态

        :param config: 插件配置字典
        """
        global TENCENT_BASE_UI
        if config:
            self._enabled = config.get("enabled")
        if "puui.qpic.cn" not in settings.SECURITY_IMAGE_DOMAINS:
            settings.SECURITY_IMAGE_DOMAINS.append("puui.qpic.cn")
        TENCENT_BASE_UI = _tencent_init_base_ui()

    def get_state(self) -> bool:
        """
        返回插件是否已启用

        :return: 插件启用状态
        """
        return self._enabled

    def get_module(self) -> Dict[str, Any]:
        """
        返回腾讯视频媒体识别模块

        :return Dict: 模块方法映射
        """
        return {
            "recognize_media": self.recognize_media,
            "async_recognize_media": self.async_recognize_media,
        }

    @staticmethod
    def get_media_source() -> List[Dict[str, Any]]:
        """
        返回腾讯视频媒体数据源声明

        :return List: 媒体数据源声明列表
        """
        return [
            {
                "name": "腾讯视频",
                "media_source": TENCENT_VIDEO_MEDIA_SOURCE,
                "media_types": [MediaType.MOVIE, MediaType.TV],
            }
        ]

    def _save_media_identities(self, items: List[Dict[str, Any]]) -> None:
        identities = self.get_data(self._identity_cache_key) or {}
        for item in items:
            media_id = str(item.get("cid") or "")
            title = item.get("title")
            if not media_id or not title:
                continue
            identities[media_id] = {
                "title": title,
                "year": str(item.get("year") or "").strip() or None,
            }
        self.save_data(self._identity_cache_key, dict(list(identities.items())[-2000:]))

    def _get_media_identity(self, media_id: str) -> Dict[str, Any]:
        identities = self.get_data(self._identity_cache_key) or {}
        return identities.get(str(media_id)) or {}

    def _remember_media_identity(
        self, media_id: str, title: str, year: Optional[str]
    ) -> None:
        identities = self.get_data(self._identity_cache_key) or {}
        identities[str(media_id)] = {"title": title, "year": year}
        self.save_data(self._identity_cache_key, dict(list(identities.items())[-2000:]))

    @staticmethod
    def _normalize_media_type(mtype: Any) -> Optional[MediaType]:
        if isinstance(mtype, MediaType):
            return mtype
        try:
            return MediaType(mtype) if mtype else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _fetch_tencent_media(media_id: str) -> Optional[Dict[str, Any]]:
        try:
            response = requests.get(
                "https://node.video.qq.com/x/api/float_vinfo2",
                params={"cid": media_id},
                headers=TENCENT_HEADERS,
                timeout=15,
            )
            response.raise_for_status()
            data = response.json().get("c") or {}
            if not data.get("title"):
                return None
            return {
                "title": data.get("title"),
                "year": str(data.get("year") or "").strip() or None,
                "overview": data.get("description"),
            }
        except (requests.RequestException, ValueError) as err:
            logger.warning(f"腾讯视频媒体详情查询失败：{media_id} - {err}")
            return None

    def recognize_media(
        self,
        meta: Any = None,
        mtype: Any = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        episode_group: Optional[str] = None,
        cache: bool = True,
        **kwargs: Any,
    ) -> Any:
        """
        通过腾讯视频 CID 识别媒体信息

        :param meta (Any): 已知媒体元数据
        :param mtype (MediaType): 媒体类型
        :param media_source (MediaSource): 媒体来源
        :param media_id (str): 腾讯视频 CID
        :param episode_group (str): 剧集组
        :param cache (bool): 是否使用 MoviePilot 识别缓存
        :param kwargs (Any): 兼容 MoviePilot 模块参数

        :return Any: 识别成功返回媒体信息，否则返回 None
        """
        if (
            str(media_source or "").lower()
            not in {
                "tencentvideo",
                "tencentvideodiscover",
            }
            or not media_id
        ):
            return None
        media_type = self._normalize_media_type(mtype or getattr(meta, "type", None))
        source_media = self._fetch_tencent_media(
            str(media_id)
        ) or self._get_media_identity(str(media_id))
        title = source_media.get("title") or getattr(meta, "title", None)
        year = source_media.get("year") or getattr(meta, "year", None)
        if not title:
            return None
        self._remember_media_identity(str(media_id), title, str(year) if year else None)
        recognize_meta = MetaInfo(title)
        recognize_meta.year = str(year) if year else None
        recognize_meta.type = media_type
        mediainfo = self.chain.run_module(
            "recognize_media",
            meta=recognize_meta,
            mtype=media_type,
            media_source=MediaSource.TMDB,
            media_id=None,
            episode_group=episode_group,
            cache=cache,
        )
        if not mediainfo:
            return None
        mediainfo.media_source = TENCENT_VIDEO_MEDIA_SOURCE
        mediainfo.media_id = str(media_id)
        if source_media.get("overview") and not mediainfo.overview:
            mediainfo.overview = source_media["overview"]
        return mediainfo

    async def async_recognize_media(
        self,
        meta: Any = None,
        mtype: Any = None,
        media_source: Optional[MediaSource] = None,
        media_id: Optional[str] = None,
        episode_group: Optional[str] = None,
        cache: bool = True,
        **kwargs: Any,
    ) -> Any:
        """
        异步通过腾讯视频 CID 识别媒体信息

        :param meta (Any): 已知媒体元数据
        :param mtype (MediaType): 媒体类型
        :param media_source (MediaSource): 媒体来源
        :param media_id (str): 腾讯视频 CID
        :param episode_group (str): 剧集组
        :param cache (bool): 是否使用 MoviePilot 识别缓存
        :param kwargs (Any): 兼容 MoviePilot 模块参数

        :return Any: 识别成功返回媒体信息，否则返回 None
        """
        if (
            str(media_source or "").lower()
            not in {
                "tencentvideo",
                "tencentvideodiscover",
            }
            or not media_id
        ):
            return None
        media_type = self._normalize_media_type(mtype or getattr(meta, "type", None))
        source_media = await asyncio.to_thread(self._fetch_tencent_media, str(media_id))
        source_media = source_media or self._get_media_identity(str(media_id))
        title = source_media.get("title") or getattr(meta, "title", None)
        year = source_media.get("year") or getattr(meta, "year", None)
        if not title:
            return None
        identities = await self.async_get_data(self._identity_cache_key) or {}
        identities[str(media_id)] = {
            "title": title,
            "year": str(year) if year else None,
        }
        await self.async_save_data(
            self._identity_cache_key, dict(list(identities.items())[-2000:])
        )
        recognize_meta = MetaInfo(title)
        recognize_meta.year = str(year) if year else None
        recognize_meta.type = media_type
        mediainfo = await self.chain.async_run_module(
            "async_recognize_media",
            meta=recognize_meta,
            mtype=media_type,
            media_source=MediaSource.TMDB,
            media_id=None,
            episode_group=episode_group,
            cache=cache,
        )
        if not mediainfo:
            return None
        mediainfo.media_source = TENCENT_VIDEO_MEDIA_SOURCE
        mediainfo.media_id = str(media_id)
        if source_media.get("overview") and not mediainfo.overview:
            mediainfo.overview = source_media["overview"]
        return mediainfo

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        返回插件命令列表

        :return: 命令列表
        """
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        """
        返回插件 API 端点列表

        :return: API 端点列表
        """
        return [
            {
                "path": "/tencentvideo_discover",
                "endpoint": self.tencentvideo_discover,
                "methods": ["GET"],
                "summary": "腾讯视频探索数据源",
                "description": "获取腾讯视频探索数据",
            }
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ], {"enabled": False}

    def get_page(self) -> List[dict]:
        """
        返回插件静态页面列表

        :return: 静态页面列表
        """
        pass

    @cached(region="tencentvideo_discover", ttl=1800, skip_none=True)
    def __request(self, page: int, mtype: str, **kwargs: Any) -> List[Dict]:
        """
        请求腾讯视频 API
        """
        page = max(int(page), 1)
        body = {
            "page_params": {
                "channel_id": TENCENT_CHANNEL_PARAMS[mtype]["Id"],
                "page_type": "channel_operation",
                "page_id": "channel_list_second_page",
            }
        }
        if kwargs:
            body["page_params"]["filter_params"] = "&".join(
                [f"{k}={v}" for k, v in kwargs.items()]
            )
        url = "https://pbaccess.video.qq.com/trpc.universal_backend_service.page_server_rpc.PageServer/GetPageData"

        def request_data() -> Dict[str, Any]:
            response = requests.post(url, params=PARAMS, json=body, headers=TENCENT_HEADERS)
            response.raise_for_status()
            return response.json().get("data") or {}

        try:
            data = request_data()
            if not data:
                logger.error(f"No data returned for mtype {mtype}, page {page}")
                return []

            if page > 1:
                next_page_context = data.get("next_page_context", {})
                page_context_key = next(
                    (
                        key
                        for key in next_page_context
                        if key.startswith("_ds_cli_") and key.endswith("_page")
                    ),
                    None,
                )
                if not page_context_key:
                    logger.error(
                        f"No page context returned for mtype {mtype}, page {page}"
                    )
                    return []
                body["page_context"] = {page_context_key: str(page - 1)}
                data = request_data()
                if not data:
                    logger.error(f"No data returned for mtype {mtype}, page {page}")
                    return []

            for module_list_data in data.get("module_list_datas", []):
                for module_data in module_list_data.get("module_datas", []):
                    item_datas = module_data.get("item_data_lists", {}).get(
                        "item_datas", []
                    )
                    if any(str(item.get("item_type")) == "2" for item in item_datas):
                        return item_datas

            logger.warning(f"No media item data for mtype {mtype}, page {page}")
            return []
        except requests.RequestException as e:
            logger.error(
                f"Failed to fetch data for mtype {mtype}, page {page}: {str(e)}"
            )
            return []
        except (KeyError, IndexError) as e:
            logger.error(
                f"Invalid response structure for mtype {mtype}, page {page}: {str(e)}"
            )
            return []

    def tencentvideo_discover(
        self,
        mtype: str = "tv",
        recommend_3: str = None,
        itrailer: str = None,
        exclusive: str = None,
        child_ip: str = None,
        characteristic: str = None,
        anime_status: str = None,
        recommend: str = None,
        language: str = None,
        iregion: str = None,
        iyear: str = None,
        all: str = None,
        sort: str = None,
        ipay: str = None,
        producer: str = None,
        iarea: str = None,
        pay: str = None,
        attr: str = None,
        item: str = None,
        itype: str = None,
        recommend_2: str = None,
        recommend_1: str = None,
        award: str = None,
        theater: str = None,
        gender: str = None,
        page: int = 1,
        count: int = 10,
    ) -> Response[List[MediaInfo]]:
        """
        获取腾讯视频探索数据

        :return Response: 媒体信息响应
        """

        def __movie_to_media(movie_info: dict) -> MediaInfo:
            """
            电影数据转换为MediaInfo
            """
            # 尝试获取 new_pic_vt 字段
            poster_url = movie_info.get("new_pic_vt", "")
            if not poster_url or not poster_url.startswith(("http://", "https://")):
                logger.warning(
                    f"Invalid or missing poster URL for {movie_info.get('title')}: {poster_url}"
                )
                # 尝试从 item_params 中寻找备用图片字段
                poster_url = (
                    movie_info.get("item_params", {}).get("pic_url")
                    or movie_info.get("item_params", {}).get("image_url")
                    or "https://v.qq.com/assets/default_poster.jpg"
                )  # 默认图片 URL
            else:
                # 移除 /350 后验证 URL
                poster_url = re.sub(r"/350", "", poster_url)
                if not poster_url.startswith(("http://", "https://")):
                    logger.warning(
                        f"Processed poster URL invalid for {movie_info.get('title')}: {poster_url}"
                    )
                    poster_url = "https://v.qq.com/assets/default_poster.jpg"

            logger.debug(
                f"Final poster URL for {movie_info.get('title')}: {poster_url}"
            )
            return MediaInfo(
                type=MediaType.MOVIE,
                media_source=TENCENT_VIDEO_MEDIA_SOURCE,
                title=movie_info.get("title"),
                year=movie_info.get("year"),
                media_id=str(movie_info.get("cid")),
                poster_path=poster_url,
            )

        def __series_to_media(series_info: dict) -> MediaInfo:
            """
            电视剧数据转换为MediaInfo
            """
            # 尝试获取 new_pic_vt 字段
            poster_url = series_info.get("new_pic_vt", "")
            if not poster_url or not poster_url.startswith(("http://", "https://")):
                logger.warning(
                    f"Invalid or missing poster URL for {series_info.get('title')}: {poster_url}"
                )
                # 尝试从 item_params 中寻找备用图片字段
                poster_url = (
                    series_info.get("item_params", {}).get("pic_url")
                    or series_info.get("item_params", {}).get("image_url")
                    or "https://v.qq.com/assets/default_poster.jpg"
                )  # 默认图片 URL
            else:
                # 移除 /350 后验证 URL
                poster_url = re.sub(r"/350", "", poster_url)
                if not poster_url.startswith(("http://", "https://")):
                    logger.warning(
                        f"Processed poster URL invalid for {series_info.get('title')}: {poster_url}"
                    )
                    poster_url = "https://v.qq.com/assets/default_poster.jpg"

            logger.debug(
                f"Final poster URL for {series_info.get('title')}: {poster_url}"
            )
            return MediaInfo(
                type=MediaType.TV,
                media_source=TENCENT_VIDEO_MEDIA_SOURCE,
                title=series_info.get("title"),
                year=series_info.get("year"),
                media_id=str(series_info.get("cid")),
                poster_path=poster_url,
            )

        try:
            params = {}
            if recommend_3:
                params.update({"recommend_3": recommend_3})
            if itrailer:
                params.update({"itrailer": itrailer})
            if exclusive:
                params.update({"exclusive": exclusive})
            if child_ip:
                params.update({"child_ip": child_ip})
            if characteristic:
                params.update({"characteristic": characteristic})
            if anime_status:
                params.update({"anime_status": anime_status})
            if recommend:
                params.update({"recommend": recommend})
            if language:
                params.update({"language": language})
            if iregion:
                params.update({"iregion": iregion})
            if iyear:
                params.update({"iyear": iyear})
            if all:
                params.update({"all": all})
            if sort:
                params.update({"sort": sort})
            if ipay:
                params.update({"ipay": ipay})
            if producer:
                params.update({"producer": producer})
            if iarea:
                params.update({"iarea": iarea})
            if pay:
                params.update({"pay": pay})
            if attr:
                params.update({"attr": attr})
            if item:
                params.update({"item": item})
            if itype:
                params.update({"itype": itype})
            if recommend_2:
                params.update({"recommend_2": recommend_2})
            if recommend_1:
                params.update({"recommend_1": recommend_1})
            if award:
                params.update({"award": award})
            if theater:
                params.update({"theater": theater})
            if gender:
                params.update({"gender": gender})
            result = self.__request(page, mtype, **params)
        except Exception as err:
            logger.error(f"Error fetching Tencent Video data: {str(err)}")
            return Response(success=True, data=[])
        if not result:
            return Response(success=True, data=[])
        media_items = [
            item.get("item_params", {})
            for item in result
            if str(item.get("item_type", "")) == "2"
        ]
        self._save_media_identities(media_items)
        if mtype == "movie":
            results = [__movie_to_media(movie_info) for movie_info in media_items]
        else:
            results = [__series_to_media(series_info) for series_info in media_items]
        return Response(success=True, data=results)

    @staticmethod
    def tencentvideo_filter_ui() -> List[dict]:
        """
        腾讯视频过滤参数UI配置
        """
        mtype_ui = [
            {
                "component": "VChip",
                "props": {"filter": True, "tile": True, "value": key},
                "text": value["Name"],
            }
            for key, value in TENCENT_CHANNEL_PARAMS.items()
        ]
        ui = [
            {
                "component": "div",
                "props": {"class": "flex justify-start items-center"},
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "mr-5"},
                        "content": [{"component": "VLabel", "text": "种类"}],
                    },
                    {
                        "component": "VChipGroup",
                        "props": {"model": "mtype"},
                        "content": mtype_ui,
                    },
                ],
            }
        ]
        for i in TENCENT_BASE_UI or []:
            ui.append(i)

        return ui

    def discover_source_data(self):
        """
        构建腾讯视频探索数据源定义（由主插件统一注入探索事件）。
        """
        if not self.get_state():
            return None
        tencentvideo_source = DiscoverMediaSource(
            name="腾讯视频",
            media_source=TENCENT_VIDEO_MEDIA_SOURCE,
            mediaid_prefix="tencentvideo",
            api_path=f"plugin/OTVDiscover/tencentvideo_discover?apikey={settings.API_TOKEN}",
            filter_params={
                "mtype": "tv",
                "recommend_3": None,
                "itrailer": None,
                "exclusive": None,
                "child_ip": None,
                "characteristic": None,
                "anime_status": None,
                "recommend": None,
                "language": None,
                "iregion": None,
                "iyear": None,
                "all": None,
                "sort": None,
                "ipay": None,
                "producer": None,
                "iarea": None,
                "pay": None,
                "attr": None,
                "item": None,
                "itype": None,
                "recommend_2": None,
                "recommend_1": None,
                "award": None,
                "theater": None,
                "gender": None,
            },
            filter_ui=self.tencentvideo_filter_ui(),
            depends={
                "recommend_3": ["mtype"],
                "itrailer": ["mtype"],
                "exclusive": ["mtype"],
                "child_ip": ["mtype"],
                "characteristic": ["mtype"],
                "anime_status": ["mtype"],
                "recommend": ["mtype"],
                "language": ["mtype"],
                "iregion": ["mtype"],
                "iyear": ["mtype"],
                "all": ["mtype"],
                "sort": ["mtype"],
                "ipay": ["mtype"],
                "producer": ["mtype"],
                "iarea": ["mtype"],
                "pay": ["mtype"],
                "attr": ["mtype"],
                "item": ["mtype"],
                "itype": ["mtype"],
                "recommend_2": ["mtype"],
                "recommend_1": ["mtype"],
                "award": ["mtype"],
                "theater": ["mtype"],
                "gender": ["mtype"],
            },
        )
        return tencentvideo_source

    def stop_service(self):
        """
        退出插件
        """
        pass





# 优酷频道映射：key 为频道标识，value 为中文名与 MediaInfo 类型
YOUKU_CHANNEL_PARAMS = {
    "tv": {"name": "电视剧", "type": "电视剧"},
    "movie": {"name": "电影", "type": "电影"},
    "variety": {"name": "综艺", "type": "电视剧"},
    "anime": {"name": "动漫", "type": "电视剧"},
}

# 地区筛选（value 需与优酷接口一致）
YOUKU_AREA_OPTIONS = [
    ("", "全部地区"),
    ("中国内地", "内地"),
    ("中国香港", "中国香港"),
    ("中国台湾", "中国台湾"),
    ("韩国", "韩国"),
    ("美国", "美国"),
    ("英国", "英国"),
    ("日本", "日本"),
    ("泰国", "泰国"),
]

# 排序筛选
YOUKU_SORT_OPTIONS = [
    ("", "综合排序"),
    ("7", "热度最高"),
    ("1", "最新上线"),
    ("3", "最好评"),
    ("2", "最多播放"),
]


def _year_options() -> List[Tuple[str, str]]:
    """
    生成年份筛选选项（近6年 + 全部）。
    """
    current = datetime.now().year
    options = [("", "全部年份")]
    for y in range(current, current - 6, -1):
        options.append((str(y), str(y)))
    return options


# 优酷片库分类页，用于引导获取 csrfToken
BOOTSTRAP_URL = "https://www.youku.com/category/"
# 优酷片库数据接口
DATA_URL = "https://www.youku.com/category/data"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


class _YoukuEngine(EngineBase):
    """
    优酷探索引擎（原 YoukuDiscover 插件逻辑，由主插件托管）。
    """

    _origin_plugin_id = "YoukuDiscover"
    """
    优酷探索插件，让探索支持优酷的数据浏览。
    """

    # 插件名称
    plugin_name = "优酷探索"
    # 插件描述
    plugin_desc = "让探索支持优酷的数据浏览。"
    # 插件图标
    plugin_icon = "https://www.youku.com/favicon.ico"
    # 插件版本
    plugin_version = "1.0.0"
    # 插件作者
    plugin_author = "WorkBuddy"
    # 作者主页
    author_url = ""
    # 插件配置项ID前缀
    plugin_config_prefix = "youkudiscover_"
    # 加载顺序
    plugin_order = 99
    # 可使用的用户级别
    auth_level = 1

    # 私有属性
    _enabled = False
    _csrf_token = ""
    _token_time = 0.0
    _token_lock = threading.Lock()
    # 会话缓存：key 为筛选参数 JSON，value 为 {"session": str}，用于链式翻页
    _session_cache: Dict[str, Dict[str, Any]] = {}

    def setup(self, config: dict = None):
        """
        根据配置初始化插件启用状态。

        :param config: 插件配置字典
        """
        if config:
            self._enabled = bool(config.get("enabled"))
        # 优酷图片域名加入安全域名白名单，避免海报被防盗链代理拒绝
        for domain in ("ykimg.com", "m.ykimg.com"):
            if domain not in settings.SECURITY_IMAGE_DOMAINS:
                settings.SECURITY_IMAGE_DOMAINS.append(domain)
        if self._enabled:
            cached = self.get_data("youku_csrf_token")
            if cached:
                self._csrf_token = str(cached)
                self._token_time = time.time()

    def get_state(self) -> bool:
        """
        返回插件是否已启用。

        :return: 插件启用状态
        """
        return self._enabled

    @staticmethod
    def get_media_source() -> List[Dict[str, Any]]:
        """
        返回优酷媒体数据源声明。

        :return: 媒体数据源声明列表
        """
        return [
            {
                "name": "优酷",
                "media_source": MediaSource("youku"),
                "media_types": [MediaType.MOVIE, MediaType.TV],
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        """
        返回插件 API 端点列表。

        :return: API 端点列表
        """
        return [
            {
                "path": "/youku_discover",
                "endpoint": self.youku_discover,
                "methods": ["GET"],
                "summary": "优酷探索数据源",
                "description": "获取优酷探索数据",
                "response_model": schemas.Response[List[schemas.MediaInfo]],
            }
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面。

        :return: 页面配置与数据结构
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "启用后探索页将增加优酷数据源。受优酷风控限制，每个筛选视图最多显示约24条数据，翻页能力有限。",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                ],
            },
        ], {
            "enabled": False,
        }

    def get_page(self) -> Optional[List[dict]]:
        """
        无自定义页面。
        """
        return None

    def stop_service(self):
        """
        退出插件。
        """
        pass

    @staticmethod
    def _clean(value: Any) -> Optional[str]:
        """
        清理探索页面传入的参数，"None"、"null" 或空字符串统一转为 None。
        """
        if value is None or value in ("None", "null", ""):
            return None
        return str(value)

    def _refresh_token(self) -> bool:
        """
        访问优酷片库分类页，引导获取 csrfToken（优酷数据接口的必要 Cookie）。

        :return: 是否获取成功
        """
        with self._token_lock:
            try:
                s = requests.Session()
                s.headers.update({"User-Agent": UA})
                s.get(BOOTSTRAP_URL, timeout=15, allow_redirects=True)
                token = None
                for c in s.cookies:
                    if c.name == "csrfToken" and c.value:
                        token = c.value
                        break
                if not token:
                    logger.warning("优酷引导页未返回 csrfToken")
                    return False
                self._csrf_token = token
                self._token_time = time.time()
                self.save_data("youku_csrf_token", token)
                return True
            except Exception as err:
                logger.error(f"获取优酷 Cookie 失败: {str(err)}")
                return False

    def _request_list(
        self,
        params: Dict[str, str],
        page: int,
        session_str: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        请求优酷片库数据接口。

        :param params: 筛选参数字典（type/main_area/year/sort）
        :param page: 页码
        :param session_str: 翻页会话（来自上一页响应），首页传 None
        :return: {"list": [...], "session": ..., "hasMore": ...} 或 None（请求失败）
        """
        if not self._csrf_token and not self._refresh_token():
            return None
        query = {
            "params": json.dumps(params, ensure_ascii=False, separators=(",", ":")),
            "pageNo": str(page),
        }
        if session_str:
            query["session"] = session_str
        else:
            # optionRefresh=1 是首页数据的必要参数，缺失会被风控返回空数据
            query["optionRefresh"] = "1"
        headers = {
            "User-Agent": UA,
            "Referer": "https://www.youku.com/category/",
            "Accept": "application/json, text/plain, */*",
            "Cookie": f"csrfToken={self._csrf_token}",
        }
        try:
            resp = requests.get(DATA_URL, params=query, headers=headers, timeout=20)
        except Exception as err:
            logger.error(f"请求优酷数据失败: {str(err)}")
            return None
        if resp.status_code != 200:
            logger.warning(f"优酷数据接口返回 {resp.status_code}，可能触发风控")
            return None
        try:
            data = resp.json()
        except ValueError:
            logger.warning("优酷数据接口返回非 JSON 内容，可能触发风控")
            return None
        filter_data = ((data or {}).get("data") or {}).get("filterData") or {}
        if not isinstance(filter_data, dict):
            return None
        return {
            "list": filter_data.get("listData") or [],
            "session": filter_data.get("session"),
            "hasMore": filter_data.get("hasMore"),
        }

    def _get_list(
        self,
        params: Dict[str, str],
        page: int,
        session_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        带重试的列表获取：优酷风控会随机拦截无痕请求（返回空数据或 403），
        失败时刷新 Cookie 重试。

        :return: {"list": [...], "session": ..., "hasMore": ...}
        """
        result = None
        for attempt in range(3):
            result = self._request_list(params, page, session_str)
            if result and result.get("list"):
                return result
            # 空数据或请求失败：强制刷新 Cookie 后重试
            self._refresh_token()
            time.sleep(1)
        return result or {"list": [], "session": None, "hasMore": None}

    @staticmethod
    def _extract_show_id(item: Dict[str, Any]) -> Optional[str]:
        """
        从列表项的 videoLink 中提取优酷剧集 ID（media_id）。

        优先取 s= 参数（稳定的剧集 ID），否则回退解析 id_ 段。
        """
        link = item.get("videoLink") or ""
        match = re.search(r"[?&]s=([0-9a-zA-Z]+)", link)
        if match:
            return match.group(1)
        match = re.search(r"id_([0-9a-zA-Z]+)\.html", link)
        if match:
            return match.group(1)
        return None

    def youku_discover(
        self,
        apikey: str = None,
        mtype: str = "tv",
        area: str = None,
        year: str = None,
        sort: str = None,
        page: int = 1,
        count: int = 30,
    ) -> Response[List[schemas.MediaInfo]]:
        """
        获取优酷探索数据。

        :param apikey: API密钥
        :param mtype: 频道类型，tv/movie/variety/anime
        :param area: 地区筛选
        :param year: 年份筛选
        :param sort: 排序筛选
        :param page: 页码
        :param count: 每页数量
        """
        # 无效令牌不访问优酷，按探索组件合同返回空的统一响应
        if apikey != settings.API_TOKEN:
            return Response(success=True, data=[])
        channel = YOUKU_CHANNEL_PARAMS.get(mtype)
        if not channel:
            logger.warning(f"未知的优酷频道类型: {mtype}")
            return Response(success=True, data=[])

        area = self._clean(area)
        year = self._clean(year)
        sort = self._clean(sort)

        params = {"type": channel["name"]}
        if area:
            params["main_area"] = area
        if year:
            params["year"] = year
        if sort:
            params["sort"] = sort

        cache_key = json.dumps(params, ensure_ascii=False, sort_keys=True)
        # 翻页尝试链式传递上一页返回的 session（优酷浏览器翻页行为）；
        # 优酷风控对脚本客户端的翻页限制较严，失败时返回空列表
        session_str = None
        if int(page or 1) > 1:
            cached = self._session_cache.get(cache_key) or {}
            session_str = cached.get("session")
            if not session_str:
                return Response(success=True, data=[])

        result = self._get_list(params, int(page or 1), session_str)
        # 缓存本次响应的会话，供下一页链式翻页使用
        self._session_cache[cache_key] = {"session": result.get("session")}
        if len(self._session_cache) > 64:
            self._session_cache.clear()

        items = []
        for info in result.get("list") or []:
            show_id = self._extract_show_id(info)
            if not show_id:
                continue
            items.append(
                schemas.MediaInfo(
                    type=channel["type"],
                    title=info.get("title"),
                    media_source=MediaSource("youku"),
                    media_id=show_id,
                    poster_path=info.get("img"),
                )
            )
        return Response(success=True, data=items[:count])

    @staticmethod
    def youku_filter_ui() -> List[dict]:
        """
        优酷过滤参数UI配置。

        :return: 筛选组件列表
        """
        def _group(label: str, model: str, options: List[Tuple[str, str]]) -> dict:
            chips = [
                {
                    "component": "VChip",
                    "props": {"filter": True, "tile": True, "value": value},
                    "text": text,
                }
                for value, text in options
            ]
            return {
                "component": "div",
                "props": {"class": "flex justify-start items-center"},
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "mr-5"},
                        "content": [{"component": "VLabel", "text": label}],
                    },
                    {
                        "component": "VChipGroup",
                        "props": {"model": model},
                        "content": chips,
                    },
                ],
            }

        return [
            _group(
                "种类",
                "mtype",
                [(key, value["name"]) for key, value in YOUKU_CHANNEL_PARAMS.items()],
            ),
            _group("排序", "sort", YOUKU_SORT_OPTIONS),
            _group("地区", "area", YOUKU_AREA_OPTIONS),
            _group("年份", "year", _year_options()),
        ]

    def discover_source_data(self):
        """
        构建优酷探索数据源定义（由主插件统一注入探索事件）。
        """
        if not self.get_state():
            return None
        youku_source = schemas.DiscoverMediaSource(
            name="优酷",
            media_source=MediaSource("youku"),
            mediaid_prefix="youku",
            api_path=f"plugin/OTVDiscover/youku_discover?apikey={settings.API_TOKEN}",
            filter_params={
                "mtype": "tv",
                "area": None,
                "year": None,
                "sort": None,
                "page": 1,
                "count": 30,
            },
            filter_ui=self.youku_filter_ui(),
            depends={
                "area": ["mtype"],
                "year": ["mtype"],
                "sort": ["mtype"],
                "page": ["mtype"],
                "count": ["mtype"],
            },
        )
        return youku_source



class OTVDiscover(_PluginBase):
    """
    爱优腾探索插件：爱奇艺、腾讯视频、优酷三个探索数据源合并为一个插件。
    """

    # 插件名称
    plugin_name = "爱优腾探索"
    # 插件描述
    plugin_desc = "爱奇艺、腾讯视频、优酷三站合一的探索数据源，同时把热播榜单注入推荐页，可分别开关。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/iqiyi_A.png"
    # 插件版本
    plugin_version = "1.2.1"
    # 插件作者
    plugin_author = "WorkBuddy"
    # 作者主页
    author_url = ""
    # 插件配置项ID前缀
    plugin_config_prefix = "otvdiscover_"
    # 加载顺序
    plugin_order = 98
    # 可使用的用户级别
    auth_level = 1

    _enabled = False
    _enable_iqiyi = True
    _enable_tencent = True
    _enable_youku = True
    _iqiyi_cookie = ""
    _iqiyi_refresh_cron = ""
    _recommend_enabled = True
    _recommend_iqiyi = True
    _recommend_tencent = True
    _recommend_mango = True
    _recommend_youku = True
    _recommend_iqiyi_movie = True
    _recommend_tencent_movie = True
    _recommend_mango_movie = True
    _recommend_youku_movie = True

    def init_plugin(self, config: dict = None):
        """
        根据配置初始化主插件与三个引擎。
        """
        if config:
            self._enabled = bool(config.get("enabled"))
            self._enable_iqiyi = bool(config.get("enable_iqiyi", True))
            self._enable_tencent = bool(config.get("enable_tencent", True))
            self._enable_youku = bool(config.get("enable_youku", True))
            self._iqiyi_cookie = str(config.get("iqiyi_cookie") or "")
            self._iqiyi_refresh_cron = str(config.get("iqiyi_refresh_cron") or "")
            self._recommend_enabled = bool(config.get("recommend_enabled", True))
            self._recommend_iqiyi = bool(config.get("recommend_iqiyi", True))
            self._recommend_tencent = bool(config.get("recommend_tencent", True))
            self._recommend_mango = bool(config.get("recommend_mango", True))
            self._recommend_youku = bool(config.get("recommend_youku", True))
            self._recommend_iqiyi_movie = bool(config.get("recommend_iqiyi_movie", True))
            self._recommend_tencent_movie = bool(config.get("recommend_tencent_movie", True))
            self._recommend_mango_movie = bool(config.get("recommend_mango_movie", True))
            self._recommend_youku_movie = bool(config.get("recommend_youku_movie", True))
        # 三个站点的图片域名加入安全域名白名单
        for domain in ("iqiyipic.com", "puui.qpic.cn", "ykimg.com", "m.ykimg.com"):
            if domain not in settings.SECURITY_IMAGE_DOMAINS:
                settings.SECURITY_IMAGE_DOMAINS.append(domain)
        self._iqiyi = _IqiyiEngine(self)
        self._tencent = _TencentEngine(self)
        self._youku = _YoukuEngine(self)
        if self._enable_iqiyi:
            self._iqiyi.setup(
                {
                    "enabled": True,
                    "cookie": self._iqiyi_cookie,
                    "refresh_cron": self._iqiyi_refresh_cron,
                }
            )
        if self._enable_tencent:
            self._tencent.setup({"enabled": True})
        if self._enable_youku:
            self._youku.setup({"enabled": True})

    def get_state(self) -> bool:
        return self._enabled and (
            self._enable_iqiyi or self._enable_tencent or self._enable_youku
        )

    @staticmethod
    def get_media_source() -> List[Dict[str, Any]]:
        return (
            _IqiyiEngine.get_media_source()
            + _TencentEngine.get_media_source()
            + _YoukuEngine.get_media_source()
        )

    def get_api(self) -> List[Dict[str, Any]]:
        endpoints = []
        if self._enable_iqiyi:
            endpoints += self._iqiyi.get_api()
        if self._enable_tencent:
            endpoints += self._tencent.get_api()
        if self._enable_youku:
            endpoints += self._youku.get_api()
        endpoints.append({
            "path": "/mango_movie_discover",
            "endpoint": self.mango_movie_discover,
            "methods": ["GET"],
            "summary": "芒果TV电影榜单",
            "description": "芒果TV电影热播榜，媒体识别由 ExploreServices 的 mangguo 源提供",
            "response_model": schemas.Response[List[schemas.MediaInfo]],
        })
        return endpoints

    def mango_movie_discover(self, page: int = 1, count: int = 60) -> schemas.Response:
        """
        获取芒果TV电影热播榜单（公开榜单接口，媒体身份沿用 ExploreServices 的 mangguo）。

        :param page: 页码
        :param count: 条数
        :return: 电影列表
        """
        url = "https://pianku.api.mgtv.com/rider/list/pcweb/v3"
        params = {
            "allowedRC": 1,
            "platform": "pcweb",
            "channelId": 3,  # 3 = 电影
            "pn": page,
            "pc": max(1, min(int(count or 60), 80)),
            "hudong": 1,
            "_support": 10000000,
            "kind": "a1",
            "area": "a1",
            "year": "all",
            "chargeInfo": "a1",
            "sort": "c2",
            "feature": "all",
        }
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.mgtv.com/",
        }
        items = []
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=15)
            result = resp.json() or {}
            docs = ((result.get("data") or {}).get("hitDocs")) or []
            for doc in docs:
                clip_id = doc.get("clipId")
                if not clip_id:
                    continue
                items.append(
                    schemas.MediaInfo(
                        type="电影",
                        title=doc.get("title"),
                        year=str(doc.get("year")) if doc.get("year") else None,
                        media_source="mangguo",
                        media_id=str(clip_id),
                        poster_path=doc.get("imgUrlH") or doc.get("img"),
                    )
                )
        except Exception as err:
            logger.error(f"获取芒果TV电影榜单失败: {err}")
        return Response(success=True, data=items[:count])

    def get_module(self) -> Dict[str, Any]:
        return {
            "recognize_media": self.recognize_media,
            "async_recognize_media": self.async_recognize_media,
        }

    def recognize_media(self, *args, **kwargs):
        for engine in (self._iqiyi, self._tencent):
            if not engine.get_state():
                continue
            try:
                result = engine.recognize_media(*args, **kwargs)
            except Exception as err:
                logger.error(f"{engine.__class__.__name__} 媒体识别失败: {err}")
                continue
            if result:
                return result
        return None

    async def async_recognize_media(self, *args, **kwargs):
        for engine in (self._iqiyi, self._tencent):
            if not engine.get_state():
                continue
            try:
                result = await engine.async_recognize_media(*args, **kwargs)
            except Exception as err:
                logger.error(f"{engine.__class__.__name__} 媒体识别失败: {err}")
                continue
            if result:
                return result
        return None

    def get_service(self) -> List[Dict[str, Any]]:
        services = []
        if self._enable_iqiyi:
            services += self._iqiyi.get_service()
        return services

    def get_command(self) -> List[Dict[str, Any]]:
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装配置页面：总开关 + 三个子开关 + 爱奇艺 Cookie/刷新周期。
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "爱奇艺、腾讯视频、优酷三个探索数据源合并为一个插件管理，可分别开关探索与推荐。",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enable_iqiyi",
                                            "label": "启用爱奇艺",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enable_tencent",
                                            "label": "启用腾讯视频",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enable_youku",
                                            "label": "启用优酷",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "推荐页：把爱奇艺/腾讯/优酷/芒果TV的剧集与电影热播榜注入推荐页；芒果相关源来自公开榜单，剧集识别归 ExploreServices。",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recommend_enabled",
                                            "label": "启用推荐页",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recommend_iqiyi",
                                            "label": "推荐爱奇艺",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recommend_tencent",
                                            "label": "推荐腾讯视频",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recommend_youku",
                                            "label": "推荐优酷",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recommend_mango",
                                            "label": "推荐芒果TV剧集",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recommend_iqiyi_movie",
                                            "label": "推荐爱奇艺电影",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recommend_tencent_movie",
                                            "label": "推荐腾讯电影",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recommend_youku_movie",
                                            "label": "推荐优酷电影",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "recommend_mango_movie",
                                            "label": "推荐芒果电影",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "iqiyi_cookie",
                                            "label": "爱奇艺Cookie（选填）",
                                            "rows": 3,
                                            "placeholder": "浏览器登录爱奇艺后复制的Cookie，留空则自动获取",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "iqiyi_refresh_cron",
                                            "label": "爱奇艺Cookie定时刷新周期（选填）",
                                            "placeholder": "Crontab格式，如 0 */6 * * *",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "enable_iqiyi": True,
            "enable_tencent": True,
            "enable_youku": True,
            "iqiyi_cookie": "",
            "iqiyi_refresh_cron": "",
            "recommend_enabled": True,
            "recommend_iqiyi": True,
            "recommend_tencent": True,
            "recommend_mango": True,
            "recommend_youku": True,
            "recommend_iqiyi_movie": True,
            "recommend_tencent_movie": True,
            "recommend_mango_movie": True,
            "recommend_youku_movie": True,
        }

    def get_page(self) -> Optional[List[dict]]:
        return None

    @eventmanager.register(ChainEventType.DiscoverSource)
    def discover_source(self, event: Event):
        """
        监听探索事件，把三个引擎的数据源统一注入探索页。
        """
        if not self._enabled:
            return
        event_data: DiscoverSourceEventData = event.event_data
        if not event_data:
            return
        for engine in (self._iqiyi, self._tencent, self._youku):
            try:
                source = engine.discover_source_data()
            except Exception as err:
                logger.error(f"{engine.__class__.__name__} 构建探索源失败: {err}")
                continue
            if not source:
                continue
            if not event_data.extra_sources:
                event_data.extra_sources = [source]
            else:
                event_data.extra_sources.append(source)

    @eventmanager.register(ChainEventType.RecommendSource)
    def recommend_source(self, event: Event):
        """
        监听推荐事件，把爱奇艺/腾讯/优酷热播榜与芒果TV热播注入推荐页。
        原 MediaRecommendBridge 合并至此，推荐源名称保持不变以兼容前端显示配置。
        """
        if not self._enabled or not self._recommend_enabled:
            return
        event_data: RecommendSourceEventData = event.event_data
        if not event_data:
            return

        sources: List[schemas.RecommendMediaSource] = []
        token = settings.API_TOKEN or ""

        # 展示顺序即本列表顺序：按平台分组，同一平台的电影在前、剧集在后。
        def _add(name: str, api_path: str, category: str):
            sources.append(schemas.RecommendMediaSource(
                name=name,
                api_path=api_path,
                type=f"recommend.category{category}",
            ))

        # 爱奇艺
        if self._enable_iqiyi:
            if self._recommend_iqiyi_movie:
                _add("爱奇艺电影热播",
                     f"plugin/OTVDiscover/iqiyi_discover?apikey={token}&mtype=movie&mode=11&page=1&count=60",
                     "Movie")
            if self._recommend_iqiyi:
                _add("爱奇艺热播剧",
                     f"plugin/OTVDiscover/iqiyi_discover?apikey={token}&mtype=tv&mode=11&page=1&count=60",
                     "TV")

        # 腾讯视频
        if self._enable_tencent:
            if self._recommend_tencent_movie:
                _add("腾讯视频电影热播",
                     f"plugin/OTVDiscover/tencentvideo_discover?apikey={token}&mtype=movie&page=1&count=60",
                     "Movie")
            if self._recommend_tencent:
                _add("腾讯视频热播剧",
                     f"plugin/OTVDiscover/tencentvideo_discover?apikey={token}&page=1&count=60",
                     "TV")

        # 优酷
        if self._enable_youku:
            if self._recommend_youku_movie:
                _add("优酷电影热播",
                     f"plugin/OTVDiscover/youku_discover?apikey={token}&mtype=movie&page=1&count=60",
                     "Movie")
            if self._recommend_youku:
                _add("优酷热播",
                     f"plugin/OTVDiscover/youku_discover?apikey={token}&mtype=tv&page=1&count=60",
                     "TV")

        # 芒果TV（探索源来自 ExploreServices，电影为插件自带榜单）
        if self._recommend_mango_movie:
            _add("芒果TV电影热播",
                 f"plugin/OTVDiscover/mango_movie_discover?apikey={token}&page=1&count=60",
                 "Movie")
        if self._recommend_mango:
            _add("芒果TV热播",
                 f"plugin/ExploreServices/mangguo_discover?apikey={token}&page=1&count=60",
                 "TV")

        if not sources:
            return
        if not event_data.extra_sources:
            event_data.extra_sources = sources
        else:
            event_data.extra_sources.extend(sources)
        logger.info(f"爱优腾探索：已注入 {len(sources)} 个推荐源")

    def stop_service(self):
        """
        退出插件。
        """
        for engine in (getattr(self, "_iqiyi", None), getattr(self, "_tencent", None),
                       getattr(self, "_youku", None)):
            if engine is None:
                continue
            try:
                engine.stop_service()
            except Exception:
                pass
