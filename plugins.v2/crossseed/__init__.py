import hashlib
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urlparse

import pytz
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

try:
    from bencode import bdecode, bencode
except ImportError:
    # MoviePilot Lite 不再预装 fast-bencode，复用宿主保留的 torrentool 编解码实现
    from torrentool.bencode import Bencode

    def bdecode(data):
        return Bencode.decode(data)

    def bencode(data):
        return Bencode.encode(data)

from app.core.config import settings
from app.core.event import eventmanager
from app.db.site_oper import SiteOper
from app.helper.downloader import DownloaderHelper
from app.helper.sites import SitesHelper
from app.helper.torrent import TorrentHelper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import NotificationType, ServiceInfo
from app.schemas.types import EventType
from app.utils.http import RequestUtils
from app.utils.string import StringUtils
from app.utils.timer import TimerUtils


# FluxTorrent 架构站点在 MoviePilot 站点列表里的**精确名称**。
# 站点名是上游主要的分派依据（上游对「憨憨」也是这么做的），
# 所以这些名字必须与站点列表里填的一致，大小写敏感。
#   - "FluxTorrent"：自建的 FluxTorrent 站
#   - "好学"：好学（hxpt.org）已由 NexusPHP 整体迁移到 FluxTorrent 架构，
#     对外契约与 FluxTorrent 完全一致，故复用同一条适配路径
FLUX_SITE_NAMES = ("FluxTorrent", "好学")

# FluxTorrent 开放 API 令牌前缀（站点【开放API】页签签发，形如 fxo_<uuid>）。
# 该前缀只有 FluxTorrent 架构的站点会签发，故也能用来判别架构：自定义站点
# 的名字可以任意填，只靠站点名会漏判，凭据形态则不会。
FLUX_TOKEN_PREFIX = "fxo_"

HDCHINA_SITE_NAME = "HDChina"
HDCHINA_DOMAIN = "hdwing.org"
HDCHINA_API_URL = "https://api.hdwing.org/v1/comp/pieces-hash"
# 查询与下载各自保留最少六秒间隔，避免连续请求触发动态流控。
HDCHINA_MIN_QUERY_GAP = 6
HDCHINA_MIN_DOWNLOAD_GAP = 6


class CSSiteConfig(object):
    """
    站点辅种配置类

    FluxTorrent 适配说明（本仓库改动）：
    上游对所有站点只有一套方言 —— 查询 `POST {url}api/pieces-hash`
    （body `{passkey, pieces_hash}`，resp `{"data":{sha1:torrent_id}}`）、
    下载 `GET {url}download.php?id=&passkey=`。FluxTorrent 走的是**站点
    原生开放 API**，形状不同，故此处按站点名分派：

    | | 上游方言 | FluxTorrent |
    |---|---|---|
    | 查询 | `POST {url}api/pieces-hash` | `POST {url}api/v1/crossseed/lookup` |
    | 凭据 | body 里的 `passkey` | 头 `Authorization: Token <fxo_>` |
    | 请求体 | `{passkey, pieces_hash:[...]}` | `{pieces_sha1:[...]}` |
    | 响应 | `{"data":{sha1:id}}` | `{"data":{"results":[...]}}` |
    | 下载 | `GET {url}download.php?id=&passkey=` | `GET {url}api/v1/crossseed/dl/{id}` |

    关键点：**FluxTorrent 侧不需要新增任何端点**，它用的是站点本来就
    提供的开放 API（`/api/v1/crossseed/*`，需 `crossseed` scope）。
    """

    def __init__(
            self,
            name: str = None,
            url: str = None,
            passkey: str = None,
            id: int = None,
            cookie: str = None,
            ua: str = None,
            proxy: bool = None,
            query_gap: int = 1,
    ) -> None:
        """保存站点查询凭据、代理与请求间隔。"""
        self.name = name
        self.url = url
        self.passkey = passkey
        self.id = id
        self.cookie = cookie
        self.ua = ua
        self.proxy = proxy
        self.query_gap = query_gap

    @property
    def is_flux(self) -> bool:
        """是否 FluxTorrent 架构站点。

        两条判据任一成立即认为是：

        1. 站点名精确命中白名单（``FLUX_SITE_NAMES``）；
        2. 凭据是 FluxTorrent 开放 API 令牌（``fxo_`` 前缀）——自定义站点名
           可任意填写，只靠站点名会漏判，凭据形态则不会。
        """
        if (self.name or "").strip() in FLUX_SITE_NAMES:
            return True
        return (self.passkey or "").strip().startswith(FLUX_TOKEN_PREFIX)

    @property
    def is_hdchina(self) -> bool:
        """按站点名称或官网域名识别 HDChina 查询协议。"""
        if (self.name or "").strip() == HDCHINA_SITE_NAME:
            return True
        host = (urlparse(self.url or "").hostname or "").lower()
        return host.removeprefix("www.") == HDCHINA_DOMAIN

    def get_api_url(self):
        """选择当前站点对应的辅种查询接口。"""
        if self.is_hdchina:
            return HDCHINA_API_URL
        if self.is_flux:
            return f"{self.url.rstrip('/')}/api/v1/crossseed/lookup"
        if self.name == "憨憨":
            return f"{self.url}nexusapi/pieces-hash"
        return f"{self.url}api/pieces-hash"

    def get_torrent_url(self, torrent_id: str):
        """按站点协议生成普通种子或开放 API 下载地址。"""
        if self.is_flux:
            return f"{self.url.rstrip('/')}/api/v1/crossseed/dl/{torrent_id}"
        return f"{self.url}download.php?id={torrent_id}&passkey={self.passkey}"


class TorInfo:
    """保存本地种子身份或远端命中结果及下载直链。"""

    def __init__(
            self,
            site_name: str = None,
            torrent_path: str = None,
            file_path: str = None,
            info_hash: str = None,
            pieces_hash: str = None,
            torrent_id: str = None,
            download_url: str = None,
    ) -> None:
        """初始化种子身份、存储路径和可选下载直链。"""
        self.site_name = site_name
        self.torrent_path = torrent_path
        self.file_path = file_path
        self.info_hash = info_hash
        self.pieces_hash = pieces_hash
        self.torrent_id = torrent_id
        self.download_url = download_url
        self.torrent_announce = None

    @staticmethod
    def local(torrent_path: str, info_hash: str, pieces_hash: str):
        """构造已读取文件内容的本地种子身份。"""
        return TorInfo(
            torrent_path=torrent_path, info_hash=info_hash, pieces_hash=pieces_hash
        )

    @staticmethod
    def remote(site_name: str, pieces_hash: str, torrent_id: str, download_url: str = None):
        """构造保留原始指纹的远端辅种命中结果。"""
        return TorInfo(
            site_name=site_name, pieces_hash=pieces_hash, torrent_id=torrent_id,
            download_url=download_url
        )

    @staticmethod
    def from_data(data: bytes) -> Tuple[Optional[Any], Optional[str]]:
        """解析种子元数据并计算内容身份与分片指纹。"""
        try:
            torrent = bdecode(data)
            info = torrent["info"]
            pieces = info["pieces"]
            # bdecode 会把合法 UTF-8 分片解为字符串，计算 SHA1 前恢复原始字节。
            if isinstance(pieces, str):
                pieces = pieces.encode("utf-8")
            info_hash = hashlib.sha1(bencode(info)).hexdigest()
            pieces_hash = hashlib.sha1(pieces).hexdigest()
            local_tor = TorInfo(info_hash=info_hash, pieces_hash=pieces_hash)
            # 从种子中获取 announce, qb可能存在获取不到的情况，会存在于fastresume文件中
            if "announce" in torrent:
                local_tor.torrent_announce = torrent["announce"]
            return local_tor, None
        except Exception as err:
            return None, str(err)

    def get_name_id_tag(self):
        """生成按站点和种子编号隔离的去重标识。"""
        return f"{self.site_name}:{self.torrent_id}"

    def get_name_pieces_tag(self):
        """生成按站点和分片指纹隔离的匹配标识。"""
        return f"{self.site_name}:{self.pieces_hash}"


class CrossSeedHelper(object):
    """读取本地种子并按站点协议查询辅种目标。"""
    _version = "0.2.0"

    @staticmethod
    def get_local_torrent_info(torrent_path: Path | str) -> Tuple[Optional[TorInfo], str]:
        """读取本地种子文件，返回身份或可读错误原因。"""
        try:
            if isinstance(torrent_path, Path):
                torrent_data = torrent_path.read_bytes()
            else:
                with open(torrent_path, "rb") as f:
                    torrent_data = f.read()
            local_tor, err = TorInfo.from_data(torrent_data)
            if not local_tor:
                return None, err
            local_tor.torrent_path = str(torrent_path)
            return local_tor, ""
        except Exception as err:
            return None, str(err)

    @staticmethod
    def get_target_torrent(
            site: CSSiteConfig,
            pieces_hash_set: List[str]
    ) -> Tuple[Optional[List[TorInfo]], Optional[str]]:
        """
        返回pieces_hash对应的种子信息，包括站点id,pieces_hash,种子id
        """
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "CrossSeedHelper",
        }
        data = {"passkey": site.passkey, "pieces_hash": pieces_hash_set}
        remote_torrent_infos = []
        if site.is_hdchina:
            headers["Authorization"] = f"Bearer {site.passkey}"
            data = {"pieces_hash": pieces_hash_set, "return_download_url": True}
        elif site.is_flux:
            # FluxTorrent：凭据走请求头（Token 形态），指纹字段名是
            # pieces_sha1，passkey 不进 body。
            headers["Authorization"] = f"Token {site.passkey}"
            data = {"pieces_sha1": pieces_hash_set}
        err_msg = None
        try:
            response = requests.post(
                site.get_api_url(),
                headers=headers,
                json=data,
                timeout=10,
                proxies=settings.PROXY if site.proxy else None,
            )
            response.raise_for_status()
            rsp_body = response.json()
            if site.is_hdchina:
                remote_torrent_infos, err_msg = CrossSeedHelper._parse_hdchina_results(
                    rsp_body, site.name)
            elif site.is_flux:
                remote_torrent_infos = CrossSeedHelper._parse_flux_results(
                    rsp_body, site.name)
            elif isinstance(rsp_body["data"], dict):
                for pieces_hash, torrent_id in rsp_body["data"].items():
                    remote_torrent_infos.append(
                        TorInfo.remote(site.name, pieces_hash, torrent_id)
                    )
            if not site.is_hdchina:
                time.sleep(site.query_gap)
        except (requests.exceptions.RequestException, ValueError) as e:
            return None, f"站点{site.name}请求失败：{e}"
        finally:
            if site.is_hdchina:
                time.sleep(max(site.query_gap, HDCHINA_MIN_QUERY_GAP))
        if err_msg:
            return None, f"站点{site.name}查询失败：{err_msg}"
        return remote_torrent_infos, None

    @staticmethod
    def _parse_hdchina_results(rsp_body: Any, site_name: str) -> Tuple[List[TorInfo], Optional[str]]:
        """解析 HDChina 指纹映射，保留直链并拒绝无效种子编号。"""
        if not isinstance(rsp_body, dict):
            return [], "响应格式错误"
        if rsp_body.get("ret") != 0:
            return [], str(rsp_body.get("msg") or rsp_body.get("message") or "未知错误")
        data = rsp_body.get("data")
        if not isinstance(data, dict):
            return [], None
        infos: List[TorInfo] = []
        for pieces_hash, value in data.items():
            if isinstance(value, dict):
                torrent_id, download_url = value.get("torrent_id"), value.get("download_url")
            else:
                torrent_id, download_url = value, None
            if (not isinstance(torrent_id, (str, int)) or isinstance(torrent_id, bool)
                    or not str(torrent_id).isdigit() or int(torrent_id) <= 0
                    or not isinstance(pieces_hash, str) or not pieces_hash):
                continue
            if not isinstance(download_url, str):
                download_url = None
            infos.append(TorInfo.remote(site_name, pieces_hash, str(torrent_id), download_url))
        return infos, None

    @staticmethod
    def _parse_flux_results(rsp_body: Any, site_name: str) -> List[TorInfo]:
        """解析 FluxTorrent 辅种查询响应。

        站点信封：`{"code":0,"message":"ok","data":{"results":[...]}}`。
        每条 result 含：`torrent_id` / `name` / `size` / `match` / `query`
        / `download_url`。

        `query` 是站点回标的**原指纹**（本次只发 `pieces_sha1`，故恒为
        pieces 的 sha1），用它当 pieces_hash —— 上游后续拿它跟本地指纹
        集合比对去重、并反查本地种子的保存路径。

        ⚠️ `match` 是**命中的是哪一类**（`"info_hash_v1"`/`"pieces_sha1"`），
        不是指纹本身，拿它当 pieces_hash 会得到一个查不到保存路径的假指纹。

        ⚠️ 也不能套用上游的 `data.items()`：FluxTorrent 的 `data` 里是
        `results` 数组，`items()` 会把 `"results"` 当成**指纹名**，产出
        一条 `pieces_hash="results"` 的假命中。

        站点未命中的指纹不会出现在 results 里（客户端按差集判未命中），
        与上游方言的语义一致。
        """
        if not isinstance(rsp_body, dict):
            return []
        data = rsp_body.get("data")
        if not isinstance(data, dict):
            return []
        results = data.get("results")
        if not isinstance(results, list):
            return []
        infos: List[TorInfo] = []
        for row in results:
            if not isinstance(row, dict):
                continue
            torrent_id = row.get("torrent_id")
            if torrent_id is None:
                continue
            # 只认 query（指纹值）；match 是命中类别，不能顶替
            pieces_hash = row.get("query") or ""
            infos.append(
                TorInfo.remote(site_name, pieces_hash, str(torrent_id))
            )
        return infos


class CrossSeed(_PluginBase):
    """按种子内容指纹查询站点并添加可校验的辅种任务。"""

    # 插件名称
    plugin_name = "青蛙辅种助手"
    # 插件描述
    plugin_desc = "参考ReseedPuppy和IYUU辅种插件实现自动辅种，支持站点：青蛙、AGSVPT、麒麟、UBits、聆音、憨憨、HDChina等。"
    # 插件图标
    plugin_icon = "qingwa.png"
    # 插件版本
    plugin_version = "3.0.10"
    # 插件作者
    plugin_author = "233@qingwa"
    # 作者主页
    author_url = "https://qingwapt.com/"
    # 插件配置项ID前缀
    plugin_config_prefix = "cross_seed_"
    # 加载顺序
    plugin_order = 17
    # 可使用的用户级别
    auth_level = 2

    # 私有属性
    _scheduler = None
    cross_helper = None
    # 开关
    _enabled = False
    _cron = None
    _onlyonce = False
    _token = None
    _downloaders = []
    _sites = []
    _torrentpath = None
    _notify = False
    _nolabels = None
    _nopaths = None
    _clearcache = False
    # 退出事件
    _event = Event()
    _torrent_tags = ["已整理", "辅种"]
    # 每个下载器待校验的种子哈希
    _recheck_torrents: Dict[str, set[str]] = {}
    _is_recheck_running = False
    # 辅种缓存，出错的种子不再重复辅种，可清除
    _error_caches = []
    # 辅种缓存，辅种成功的种子，可清除
    _success_caches = []
    # 辅种缓存，出错的种子不再重复辅种，且无法清除。种子被删除404等情况
    _permanent_error_caches = []
    # 辅种缓存最大保存条数，避免长期运行时配置缓存无限增长
    _seed_cache_max_items = 10000
    _torrentpaths = []
    _site_cs_infos = []
    # 辅种计数
    total = 0
    realtotal = 0
    success = 0
    exist = 0
    fail = 0
    cached = 0

    def init_plugin(self, config: dict = None):
        """重置运行状态，读取配置并启动选定下载器的辅种服务。"""
        self._error_caches = []
        self._success_caches = []
        self._permanent_error_caches = []
        self._torrentpaths = []
        self._site_cs_infos = []

        # 读取配置
        if config:
            self._enabled = config.get("enabled")
            self._onlyonce = config.get("onlyonce")
            self._cron = config.get("cron")
            self._token = config.get("token")  # passkey格式  青蛙:xxxxxx,站点名称:xxxxxxx

            self._downloaders = config.get("downloaders")
            self._torrentpath = config.get("torrentpath")  # 种子路径和下载器对应  /qb,/tr
            self._torrentpaths = self._torrentpath.strip().split(",")
            self._sites = config.get("sites") or []
            self._notify = config.get("notify")
            self._nolabels = config.get("nolabels")
            self._nopaths = config.get("nopaths")
            self._clearcache = config.get("clearcache")
            self._permanent_error_caches = (
                [] if self._clearcache else list(config.get("permanent_error_caches") or [])
            )
            self._error_caches = [] if self._clearcache else list(config.get("error_caches") or [])
            self._success_caches = [] if self._clearcache else list(config.get("success_caches") or [])
            self.__trim_seed_cache(self._permanent_error_caches)
            self.__trim_seed_cache(self._error_caches)
            self.__trim_seed_cache(self._success_caches)

            # 过滤掉已删除的站点
            inner_site_list = SiteOper().list_order_by_pri()
            all_sites = [(site.id, site.name) for site in inner_site_list] + [
                (site.get("id"), site.get("name")) for site in self.__custom_sites()
            ]
            self._sites = [site_id for site_id, site_name in all_sites if site_id in self._sites]

            # 整理所有可用内部站点信息
            all_site_cs_info_map: dict[str, CSSiteConfig] = dict()
            for site in inner_site_list:
                if site.is_active:
                    all_site_cs_info_map[site.name] = CSSiteConfig(
                        name=site.name,
                        url=site.url,
                        id=site.id,
                        cookie=site.cookie,
                        ua=site.ua,
                        proxy=True if site.proxy else False,
                    )
            for site in self.__custom_sites():
                all_site_cs_info_map[site.get("name")] = CSSiteConfig(
                    name=site.get("name"),
                    url=site.get("url"),
                    id=site.get("id"),
                    cookie=site.get("cookie"),
                    ua=site.get("ua"),
                    proxy=site.get("proxy"),
                )
            self._sites = [site.id for site in all_site_cs_info_map.values() if site.id in self._sites]
            site_names = [site.name for site in all_site_cs_info_map.values() if site.id in self._sites]

            # 整理passkey映射关系
            site_name_key_map = dict()
            site_name_gap_map = dict()
            for site_key in self._token.strip().split("\n"):
                site_key = site_key.strip()
                if not site_key:
                    continue
                # 站点名允许包含空格（如“Depth Studio”），所以优先按冒号切分：
                #   站点名称:Passkey[:查询间隔]
                # 没有冒号时才退回旧的“站点名称 Passkey”空白分隔写法。
                site_match = re.match(
                    r"^(?P<name>.+?)\s*[:：]\s*(?P<key>[^\s:：]+)"
                    r"(?:\s*[:：]\s*(?P<gap>\S+))?\s*$",
                    site_key,
                )
                if site_match:
                    site_name = site_match.group("name").strip()
                    site_name_key_map[site_name] = site_match.group("key")
                    gap = site_match.group("gap")
                    if gap:
                        if gap.isdigit():
                            site_name_gap_map[site_name] = int(gap)
                        else:
                            logger.warn(
                                f"站点{site_name}配置的查询请求间隔时间不为整数，不能生效, 请修改 {gap}"
                            )
                    continue
                site_key_arr = re.split(r"\s+", site_key)
                site_name = site_key_arr[0]
                if len(site_key_arr) > 1:
                    site_name_key_map[site_name] = site_key_arr[1]
                if len(site_key_arr) > 2:
                    if site_key_arr[2].isdigit():
                        site_name_gap_map[site_name] = int(site_key_arr[2])
                    else:
                        logger.warn(
                            f"站点{site_name}配置的查询请求间隔时间不为整数，不能生效, 请修改 {site_key_arr[2]}"
                        )

            # 只给选中的站点补全站点配置
            self._site_cs_infos: List[CSSiteConfig] = []
            # 根据配置来补充passkey
            for site_name in site_names:
                site_key = site_name_key_map.get(site_name)
                if not site_key:
                    logger.warning(
                        f"未找到站点{site_name}的passkey, 请检查passkey配置是否有误，站点{site_name}将跳过辅种")
                    continue
                site_cs_info = all_site_cs_info_map.get(site_name)
                site_cs_info.passkey = site_key
                # 追加设置的请求间隔时间
                site_query_gap = site_name_gap_map.get(site_name)
                if site_query_gap:
                    site_cs_info.query_gap = site_query_gap
                self._site_cs_infos.append(site_cs_info)

            self.__update_config()

        # 停止现有任务
        self.stop_service()
        # 重新初始化运行期校验队列，避免类级字典跨插件重载残留。
        self._recheck_torrents = {}

        # 启动定时任务 & 立即运行一次
        if self.get_state() or self._onlyonce:
            self.cross_helper = CrossSeedHelper()
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)

            if self._onlyonce:
                logger.info("辅种服务启动，立即运行一次")
                self._scheduler.add_job(self.auto_seed, 'date',
                                        run_date=datetime.now(
                                            tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3)
                                        )

                # 关闭一次性开关
                self._onlyonce = False

            # 定时辅种由宿主触发，也需要持续检查本批次尚未完成的校验任务。
            self._scheduler.add_job(self.check_recheck, 'interval', minutes=3)
            self._scheduler.print_jobs()
            self._scheduler.start()

            if self._clearcache:
                # 关闭清除缓存开关
                self._clearcache = False

            if self._clearcache or self._onlyonce:
                # 保存配置
                self.__update_config()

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

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return True if self._enabled and self._token and self._downloaders and self._torrentpath else False

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件可用命令；当前未注册命令。"""
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件接口；当前未暴露独立接口。"""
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
            # 如果开启了定时任务，并且参数齐全
            if self._cron:
                return [{
                    "id": "CrossSeed",
                    "name": "青蛙辅种助手",
                    "trigger": CronTrigger.from_crontab(self._cron),
                    "func": self.auto_seed,
                    "kwargs": {}
                }]
            else:
                # 随机时间
                triggers = TimerUtils.random_scheduler(num_executions=1,
                                                       begin_hour=2,
                                                       end_hour=7,
                                                       max_interval=290,
                                                       min_interval=0)
                ret_jobs = []
                for trigger in triggers:
                    ret_jobs.append({
                        "id": f"CrossSeed|{trigger.hour}:{trigger.minute}",
                        "name": "青蛙辅种助手",
                        "trigger": "cron",
                        "func": self.auto_seed,
                        "kwargs": {
                            "hour": trigger.hour,
                            "minute": trigger.minute
                        }
                    })
                return ret_jobs
        elif self._enabled:
            logger.warn("青蛙辅种助手插件参数不全，定时任务未正常启动")
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        # 站点的可选项（内置站点 + 自定义站点）
        customSites = self.__custom_sites()

        # 站点的可选项
        site_options = ([{"title": site.name, "value": site.id}
                         for site in SiteOper().list_order_by_pri()]
                        + [{"title": site.get("name"), "value": site.get("id")}
                           for site in customSites])
        # 测试版本，只支持青蛙
        # site_options = [s for s in site_options if s["title"]=="青蛙"]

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
                                    'md': 6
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
                                    'md': 6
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
                                    'md': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'token',
                                            'label': '站点Passkey',
                                            'rows': 3,
                                            'placeholder': '每行一个, 格式为 站点名称:Passkey ,站点名称为上面选择的名称，例如青蛙为 青蛙:xxxxxx 其中xxxxxx替换为你的Passkey'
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
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'multiple': True,
                                            'model': 'downloaders',
                                            'label': '辅种下载器',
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
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'cron',
                                            'label': '执行周期',
                                            'placeholder': '0 0 0 ? *'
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
                                    'md': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'torrentpath',
                                            'label': '种子文件目录',
                                            'placeholder': '多个目录逗号分隔，按下载器顺序对应填写，每个下载器只能有一个种子目录'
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
                                    'md': 6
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
                                    'md': 6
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
                                            'text': '1. 定时任务周期建议每次辅种间隔时间大于1天，不填写每天上午2点到7点随机辅种一次； '
                                                    '2. 支持辅种站点列表：青蛙、AGSVPT、红豆饭、麒麟、UBits、聆音等，配置passkey时，站点名称需严格和上面选项一致，只有选中的站点会辅种，passkey可保存多个； '
                                                    '3. 请勿与IYUU辅种插件同时添加相同站点，可能会有冲突，且意义不大；'
                                                    '4. 测试站点是否支持的方法：【站点域名/api/pieces-hash】接口访问返回405则大概率支持；'
                                                    '5. FluxTorrent 架构站点（FluxTorrent / 好学）：配置格式 站点名:fxo_开头的开放API令牌，'
                                                    '令牌需在站点【开放API】页签签发并勾选 crossseed 权限，注意这里填的不是 Tracker passkey； '
                                                    '6. HDChina：配置格式 HDChina:站点passkey，查询与下载各自至少间隔 6 秒，流控失败可清理缓存后重试； '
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
                                            'text': '【进阶设置】如果辅种过程中访问/api/pieces-hash接口偶尔会失败，可以设置请求间隔时间。 '
                                                    '可以在passkey后增加 :3 来将某个站点的请求间隔调整为3秒，3可以改为其他数字，只能为整数，默认请求间隔为1秒。 '
                                                    '示例配置 站点名称:Passkey:3'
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
            "onlyonce": False,
            "notify": False,
            "clearcache": False,
            "cron": "",
            "token": "",
            "downloaders": [],
            "torrentpath": "",
            "sites": [],
            "nopaths": "",
            "nolabels": ""
        }

    def get_page(self) -> List[dict]:
        """返回插件详情；当前无独立详情页。"""
        pass

    def __update_config(self):
        """持久化当前插件选项与辅种缓存。"""
        self.update_config({
            "enabled": self._enabled,
            "onlyonce": self._onlyonce,
            "clearcache": self._clearcache,
            "cron": self._cron,
            "token": self._token,
            "downloaders": self._downloaders,
            "torrentpath": self._torrentpath,
            "sites": self._sites,
            "notify": self._notify,
            "nolabels": self._nolabels,
            "nopaths": self._nopaths,
            "success_caches": self._success_caches,
            "error_caches": self._error_caches,
            "permanent_error_caches": self._permanent_error_caches
        })

    def __trim_seed_cache(self, cache: list):
        """
        去重并限制辅种缓存大小，避免长期任务把配置缓存无限撑大。
        """
        if not cache:
            return
        unique_cache = []
        seen = set()
        for item in reversed(cache):
            if not item or item in seen:
                continue
            seen.add(item)
            unique_cache.append(item)
        unique_cache.reverse()
        cache[:] = unique_cache[-self._seed_cache_max_items:]

    def __append_seed_cache(self, cache: list, value: str):
        """
        写入辅种缓存并保持上限，重复值只保留一份。
        """
        if not value:
            return
        if value not in cache:
            cache.append(value)
        self.__trim_seed_cache(cache)

    def auto_seed(self):
        """
        开始辅种
        """
        if not self.service_infos:
            return

        logger.info("开始辅种任务 ...")

        # 计数器初始化
        self.total = 0
        self.realtotal = 0
        self.success = 0
        self.exist = 0
        self.fail = 0
        self.cached = 0
        # 扫描下载器辅种
        for idx, service in enumerate(self.service_infos.values()):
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
            for torrent in torrents:
                if self._event.is_set():
                    logger.info("辅种服务停止")
                    return
                    # 获取种子hash
                hash_str = self.__get_hash(torrent, service.type)
                if hash_str in self._error_caches or hash_str in self._permanent_error_caches:
                    logger.info(f"种子 {hash_str} 辅种失败且已缓存，跳过 ...")
                    continue
                save_path = self.__get_save_path(torrent, service.type)
                # 获取种子文件路径
                torrent_path = Path(self._torrentpaths[idx]) / f"{hash_str}.torrent"
                torrent_info = None
                if not torrent_path.exists():
                    if False and service.type == "qbittorrent":
                        # qb开启SQLite功能后将不再以hash命名的方式保存torrent文件
                        # TODO 导出功能需要qb4.5.0以上版本才支持
                        logger.warn(f"QB种子文件不存在：{torrent_path} 尝试远程导出种子")
                        try:
                            torrent_data = torrent.export()
                            torrent_info, err = TorInfo.from_data(torrent_data)
                        except Exception as e:
                            err = str(e)
                        if not torrent_info:
                            logger.error(f"尝试远程导出种子 {hash_str} 出错 {err}")
                            continue
                    else:
                        logger.error(f"种子文件不存在：{torrent_path}")
                        continue

                # 读取种子文件具体信息
                if not torrent_info:
                    torrent_info, err = self.cross_helper.get_local_torrent_info(torrent_path)
                    if not torrent_info:
                        logger.error(f"未能读取到种子文件具体信息：{torrent_path} {err}")
                        continue

                # 用站点+pieces_hash记录该站点是否已经在该下载器中,需要从tracker补充站点名字
                tracker_urls = set()
                try:
                    if service.type == "qbittorrent":
                        for i in torrent.trackers:
                            if "https" in i.get("url"):
                                tracker_urls.add(i.get("url"))
                    elif service.type == "transmission":
                        if torrent_info and torrent_info.torrent_announce:
                            if "https" in torrent_info.torrent_announce:
                                tracker_urls.add(torrent_info.torrent_announce)
                except Exception as err:
                    logger.warn(f"尝试获取 {downloader} 的tracker出错 {err}")
                # 根据tracker补充站点信息
                for tracker in tracker_urls:
                    # 优先通过passkey获取站点名
                    for site_config in self._site_cs_infos:
                        if site_config.passkey in tracker:
                            torrent_info.site_name = site_config.name
                            break
                    if not torrent_info.site_name:
                        # 尝试通过域名获取站点信息
                        tracker_domain = StringUtils.get_url_domain(tracker)
                        site_info = SitesHelper().get_indexer(tracker_domain)
                        if site_info:
                            torrent_info.site_name = site_info.get("name")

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
                torrent_labels = self.__get_label(torrent, service.type)
                if torrent_labels and self._nolabels:
                    is_skip = False
                    for label in self._nolabels.split(','):
                        if label in torrent_labels:
                            logger.info(f"种子 {hash_str} 含有不辅种标签 {label}，跳过 ...")
                            is_skip = True
                            break
                    if is_skip:
                        continue
                hash_strs.append({
                    "hash": hash_str,
                    "save_path": save_path,
                    "torrent_info": torrent_info
                })
            if hash_strs:
                self.__seed_torrents(hash_strs=hash_strs, service=service)
                # 触发校验检查
                self.check_recheck()
            else:
                logger.info("没有需要辅种的种子")
        # 保存缓存
        self.__update_config()
        # 发送消息
        if self._notify:
            if self.success or self.fail:
                self.post_message(
                    mtype=NotificationType.SiteMessage,
                    title="【青蛙辅种助手辅种任务完成】",
                    text=f"服务器返回可辅种总数：{self.total}\n"
                         f"实际可辅种数：{self.realtotal}\n"
                         f"已存在：{self.exist}\n"
                         f"成功：{self.success}\n"
                         f"失败：{self.fail}\n"
                         f"{self.cached} 条失败记录已加入缓存"
                )
        logger.info("辅种任务执行完成")

    def check_recheck(self):
        """
        定时检查下载器中种子是否校验完成，校验完成且完整的自动开始辅种
        """
        if not any(self._recheck_torrents.values()):
            return
        if self._is_recheck_running:
            return
        self._is_recheck_running = True
        try:
            services = self.service_infos
            if not services:
                return
            for service in services.values():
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
        # 只处理本轮查询的任务，保留查询期间新加入的种子。
        queried = pending.copy()
        torrents, error = downloader_obj.get_torrents(ids=list(queried))
        if error or torrents is None:
            logger.info(f"下载器 {downloader} 查询校验任务失败，将在下次继续查询 ...")
            return
        if not torrents:
            pending.difference_update(queried)
            return

        can_seeding_torrents = []
        for torrent in torrents:
            hash_str = self.__get_hash(torrent=torrent, dl_type=service.type)
            if hash_str in queried and self.__can_seeding(torrent=torrent, dl_type=service.type):
                can_seeding_torrents.append(hash_str)
        if can_seeding_torrents:
            logger.info(f"共 {len(can_seeding_torrents)} 个任务校验完成，开始辅种 ...")
            if downloader_obj.start_torrents(ids=can_seeding_torrents) is False:
                logger.warning(f"下载器 {downloader} 启动辅种失败，将在下次重试")
                return
            pending.difference_update(can_seeding_torrents)

    def __seed_torrents(self, hash_strs: list, service: ServiceInfo):
        """
        执行所有种子的辅种
        """
        if not hash_strs:
            return
        logger.info(f"下载器 {service.name} 开始查询辅种，种子总数量：{len(hash_strs)} ...")

        # 每个Hash的保存目录
        save_paths = {}
        pieces_hash_set = set()
        site_pieces_hash_set = set()
        for item in hash_strs:
            tor_info: TorInfo = item.get("torrent_info")
            save_paths[tor_info.pieces_hash] = item.get("save_path")
            pieces_hash_set.add(tor_info.pieces_hash)
            if tor_info.site_name:
                site_pieces_hash_set.add(tor_info.get_name_pieces_tag())

        logger.info(f"去重后，总共需要辅种查询的种子数：{len(pieces_hash_set)}")
        pieces_hashes = list(pieces_hash_set)

        # 分站点逐个批次辅种
        # 逐个站点查询可辅种数据
        chunk_size = 100
        for site_config in self._site_cs_infos:
            # 检查站点是否已经停用
            db_site = SiteOper().get(site_config.id)
            if db_site and not db_site.is_active:
                logger.info(f"站点{site_config.name}已停用，跳过辅种")
                continue
            remote_tors: List[TorInfo] = []
            total_size = len(pieces_hashes)
            for i in range(0, len(pieces_hashes), chunk_size):
                if self._event.is_set():
                    logger.info("辅种服务停止")
                    return
                # 切片操作
                chunk = pieces_hashes[i:i + chunk_size]
                # 处理分组
                chunk_tors, err_msg = self.cross_helper.get_target_torrent(site_config, chunk)
                if not chunk_tors and err_msg:
                    logger.info(
                        f"查询站点{site_config.name}可辅种的信息出错 {err_msg},进度={i + 1}/{total_size}"
                    )
                else:
                    logger.info(
                        f"站点{site_config.name}本批次的可辅种/查询数={len(chunk_tors)}/{len(chunk)},进度={i + 1}/{total_size}"
                    )
                    remote_tors = remote_tors + chunk_tors

            logger.info(f"站点{site_config.name}返回可以辅种的种子总数为{len(remote_tors)}")

            # 去除已经下载过的种子
            local_cnt = 0
            not_local_tors = []
            for tor_info in remote_tors:
                if (
                        tor_info
                        and tor_info.site_name
                        and tor_info.pieces_hash
                        and tor_info.get_name_pieces_tag() in site_pieces_hash_set
                ):
                    local_cnt = local_cnt + 1
                else:
                    not_local_tors.append(tor_info)
            logger.info(f"站点{site_config.name}正在做种或已经辅种过的种子数为{local_cnt}")

            for tor_info in not_local_tors:
                if self._event.is_set():
                    logger.info("辅种服务停止")
                    return
                if not tor_info:
                    continue
                if not tor_info.torrent_id or not tor_info.pieces_hash:
                    continue
                if tor_info.get_name_id_tag() in self._success_caches:
                    logger.info(f"{tor_info.get_name_id_tag()} 已处理过辅种，跳过 ...")
                    continue
                if tor_info.get_name_id_tag() in self._error_caches or tor_info.get_name_id_tag() in self._permanent_error_caches:
                    logger.info(f"种子 {tor_info.get_name_id_tag()} 辅种失败且已缓存，跳过 ...")
                    continue
                # 添加任务
                self.__download_torrent(tor=tor_info, site_config=site_config,
                                        service=service,
                                        save_path=save_paths.get(tor_info.pieces_hash))

        logger.info(f"下载器 {service.name} 辅种完成")

    @staticmethod
    def __download_hdchina_torrent(
            torrent_url: str,
            site_config: CSSiteConfig,
    ) -> Tuple[Optional[bytes], str]:
        """读取站点签发的下载直链，拒绝验证页并独立限制下载请求频率。"""
        if not torrent_url:
            return None, "无法打开链接：站点未返回下载直链"
        try:
            parsed = urlparse(torrent_url)
            host = (parsed.hostname or "").lower()
            if (parsed.scheme not in ("https", "http") or parsed.username or parsed.password
                    or not (host == HDCHINA_DOMAIN or host.endswith(f".{HDCHINA_DOMAIN}"))):
                return None, "无法打开链接：站点返回的下载地址无效"
        except ValueError:
            return None, "无法打开链接：站点返回的下载地址无效"
        delay = max(site_config.query_gap, HDCHINA_MIN_DOWNLOAD_GAP)
        try:
            resp = RequestUtils(
                ua=site_config.ua or settings.USER_AGENT,
                proxies=settings.PROXY if site_config.proxy else None,
            ).get_res(url=torrent_url, allow_redirects=False)
            if resp is None:
                return None, "无法打开链接"
            if resp.status_code == 429:
                try:
                    retry_after = float(resp.headers.get("Retry-After", 0))
                    if 0 < retry_after <= 300:
                        delay = max(delay, retry_after)
                except (TypeError, ValueError):
                    pass
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if resp.status_code != 200 or "application/x-bittorrent" not in content_type or not resp.content:
                return None, f"触发站点流控：HTTP {resp.status_code}"
            info, _ = TorInfo.from_data(resp.content)
            if info is None:
                return None, "触发站点流控：返回内容不是有效种子"
            return resp.content, ""
        except Exception:
            return None, "无法打开链接：下载请求失败"
        finally:
            time.sleep(delay)

    @staticmethod
    def __download_flux_torrent(
            torrent_url: str,
            site_config: CSSiteConfig,
    ) -> Tuple[Optional[Union[str, bytes]], str]:
        """
        从 FluxTorrent 站点下载种子文件（FluxTorrent 适配，本仓库改动）

        与上游 `TorrentHelper.download_torrent` 的区别：
        - 凭据走 `Authorization: Token <fxo_>` 头，不是 cookie；
        - **必须跟随重定向**：站点口 `/api/v1/crossseed/dl/{id}` 会 302 到
          带 30 分钟临时凭证（fxk_）的下载端点，凭证在 Location 的 query
          里，不跟随就拿不到 .torrent。

        :return: (种子内容, 错误信息)；成功时错误信息为空串。
        """
        headers = {
            "Authorization": f"Token {site_config.passkey}",
            "User-Agent": site_config.ua or settings.USER_AGENT,
        }
        try:
            resp = RequestUtils(
                headers=headers,
                ua=site_config.ua or settings.USER_AGENT,
                proxies=settings.PROXY if site_config.proxy else None,
            ).get_res(url=torrent_url, allow_redirects=True)
        except Exception as err:
            return None, f"下载请求异常：{err}"
        if not resp:
            return None, "无法打开链接"
        if resp.status_code != 200:
            return None, f"站点返回 HTTP {resp.status_code}"
        content = resp.content
        if not content:
            return None, "站点返回空内容"
        return content, ""

    @staticmethod
    def __download(service: ServiceInfo, content: Union[str, bytes],
                   save_path: str) -> Optional[str]:
        """
        添加下载任务
        """
        if service.type == "qbittorrent":
            # 生成随机Tag
            tag = StringUtils.generate_random_str(10)

            state = service.instance.add_torrent(content=content,
                                                 download_dir=save_path,
                                                 is_paused=True,
                                                 tag=["已整理", "辅种", tag])
            if not state:
                return None
            else:
                # 获取种子Hash
                torrent_hash = service.instance.get_torrent_id_by_tag(tags=tag)
                if not torrent_hash:
                    logger.error(f"{service.name} 下载任务添加成功，但获取任务信息失败！")
                    return None
            return torrent_hash
        elif service.type == "transmission":
            # 添加任务
            torrent = service.instance.add_torrent(content=content,
                                                   download_dir=save_path,
                                                   is_paused=True,
                                                   labels=["已整理", "辅种"])
            if not torrent:
                return None
            else:
                return torrent.hashString

        logger.error(f"不支持的下载器：{service.name}")
        return None

    def __download_torrent(
            self,
            tor: TorInfo,
            site_config: CSSiteConfig,
            service: ServiceInfo,
            save_path: str,
    ):
        """
        下载种子

        """
        self.total += 1
        self.realtotal += 1

        # 下载种子
        torrent_url = tor.download_url if site_config.is_hdchina else site_config.get_torrent_url(tor.torrent_id)

        if site_config.is_hdchina:
            content, error_msg = self.__download_hdchina_torrent(
                torrent_url, site_config)
        elif site_config.is_flux:
            # FluxTorrent：凭据是开放 API Token，走 Authorization 头，
            # 不是 cookie。上游的 download_torrent 只支持 cookie，故此处
            # 直接用 RequestUtils。站点口 /crossseed/dl/{id} 会 302 到
            # 带 30 分钟临时凭证的下载端点，**必须跟随重定向**。
            content, error_msg = self.__download_flux_torrent(
                torrent_url, site_config)
        else:
            # 下载种子文件
            _, content, _, _, error_msg = TorrentHelper().download_torrent(
                url=torrent_url,
                cookie=site_config.cookie,
                ua=site_config.ua or settings.USER_AGENT,
                proxy=True if site_config.proxy else False)

        # 兼容种子无法访问的情况
        if not content or (isinstance(content, bytes) and "你没有该权限".encode(encoding="utf-8") in content):
            # 下载失败
            self.fail += 1
            self.cached += 1
            # 加入失败缓存
            if error_msg and ('无法打开链接' in error_msg or '触发站点流控' in error_msg):
                self.__append_seed_cache(self._error_caches, tor.get_name_id_tag())
            else:
                # 种子不存在的情况
                self.__append_seed_cache(self._permanent_error_caches, tor.get_name_id_tag())
            logger.error(f"下载种子文件失败：{tor.get_name_id_tag()}")
            return False

        # 添加任务前查询校验一次，避免重复添加，导致暂停的任务被重新开始
        downloader_obj = service.instance
        tmp_tor_info, err_msg = TorInfo.from_data(content)
        if site_config.is_hdchina and (tmp_tor_info is None or tmp_tor_info.pieces_hash != tor.pieces_hash):
            self.fail += 1
            self.cached += 1
            self.__append_seed_cache(self._error_caches, tor.get_name_id_tag())
            logger.error(f"下载种子指纹不匹配：{tor.get_name_id_tag()}")
            return False
        if tmp_tor_info and tmp_tor_info.info_hash:
            tors, msg = downloader_obj.get_torrents(ids=[tmp_tor_info.info_hash])
            if tors:
                self.exist += 1
                self.__append_seed_cache(self._success_caches, tor.get_name_id_tag())
                logger.info(f"下载的种子{tor.get_name_id_tag()}已存在, 跳过")
                return True
        else:
            logger.warn(f"获取下载种子的信息出错{err_msg},不能检查该种子是否已暂停")

        # 添加下载，辅种任务默认暂停
        logger.info(f"添加下载任务：{tor.get_name_id_tag()} ...")
        download_id = self.__download(service=service,
                                      content=content,
                                      save_path=save_path)
        if not download_id:
            # 下载失败
            self.fail += 1
            self.cached += 1
            # 加入失败缓存
            self.__append_seed_cache(self._error_caches, tor.get_name_id_tag())
            return False
        else:
            self.success += 1
            logger.info(f"添加校验检查任务：{download_id} ...")
            if service.type == "qbittorrent":
                downloader_obj.recheck_torrents(ids=[download_id])
                self.__add_recheck_torrents(service, download_id)
            else:
                self.__add_recheck_torrents(service, download_id)
            # 下载成功
            logger.info(f"成功添加辅种下载，站点种子：{tor.get_name_id_tag()}")
            # 成功也加入缓存，有一些改了路径校验不通过的，手动删除后，下一次又会辅上
            self.__append_seed_cache(self._success_caches, tor.get_name_id_tag())
            return True

    def __add_recheck_torrents(self, service: ServiceInfo, download_id: str):
        """将新任务追加到对应下载器的校验队列。"""
        logger.info(f"添加校验检查任务：{download_id} ...")
        self._recheck_torrents.setdefault(service.name, set()).add(download_id)

    @staticmethod
    def __get_hash(torrent: Any, dl_type: str):
        """
        获取种子hash
        """
        try:
            return torrent.get("hash") if dl_type == "qbittorrent" else torrent.hashString
        except Exception as e:
            print(str(e))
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
            print(str(e))
            return []

    @staticmethod
    def __can_seeding(torrent: Any, dl_type: str):
        """
        判断种子是否可以做种并处于暂停状态
        """
        try:
            return torrent.get("state") in ["pausedUP", "stoppedUP"] if dl_type == "qbittorrent" \
                else (torrent.status.stopped and torrent.percent_done == 1)
        except Exception as e:
            print(str(e))
            return False

    @staticmethod
    def __get_save_path(torrent: Any, dl_type: str):
        """
        获取种子保存路径
        """
        try:
            return torrent.get("save_path") if dl_type == "qbittorrent" else torrent.download_dir
        except Exception as e:
            print(str(e))
            return ""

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
            print(str(e))

    def __custom_sites(self) -> List[Any]:
        """读取已启用的自定义站点，供辅种配置复用。"""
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
                    sites = [site for site in sites if int(site) != int(site_id)]
                else:
                    # 清空
                    sites = []

                # 若无站点，则停止
                if len(sites) == 0:
                    self._enabled = False

                self._sites = sites
                # 保存配置
                self.__update_config()
