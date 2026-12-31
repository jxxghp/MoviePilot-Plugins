import datetime
import json
import threading
from dataclasses import dataclass
from typing import List, Tuple, Dict, Any, Optional

import pytz
from app.sdk.network import SitesHelper
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.sdk.config import settings
from app.sdk.media import Context, MetaInfo, normalize_media_source
from app.sdk.events import eventmanager, Event
from app.db.oper.downloadhistory import DownloadHistoryOper
from app.sdk.services import DownloaderHelper
from app.sdk.logging import logger
from app.plugins import _PluginBase
from app.schemas import ServiceInfo
from app.schemas.types import EventType, MediaSource, MediaType
from app.sdk.utilities import StringUtils


@dataclass
class _DownloadHistoryView:
    """下载历史字段的插件侧视图，避免把 ORM 模型泄漏到插件逻辑。"""

    torrent_site: Optional[str] = None
    media_id: Optional[str] = None
    type: Optional[str] = None
    title: Optional[str] = None
    media_source: Optional[MediaSource] = None

    @classmethod
    def from_record(cls, record: Any) -> "_DownloadHistoryView":
        """将 Oper 返回的记录投影为本插件所需的最小媒体身份视图。"""
        media_source = normalize_media_source(record.media_source)
        media_id = str(record.media_id).strip() if record.media_id is not None else None
        if not media_source or not media_id or media_id == "0":
            media_source = None
            media_id = None
        return cls(
            torrent_site=record.torrent_site,
            media_id=media_id,
            type=record.type,
            title=record.title,
            media_source=media_source,
        )


class DownloadSiteTag(_PluginBase):
    # 插件名称
    """按下载历史和可选媒体识别维护任务分类与标签。"""
    plugin_name = "下载任务分类与标签"
    # 插件描述
    plugin_desc = "自动给下载任务分类与打站点标签、剧集名称标签"
    # 插件图标
    plugin_icon = "Youtube-dl_B.png"
    # 插件版本
    plugin_version = "3.4.0"
    # 插件作者
    plugin_author = "叮叮当"
    # 作者主页
    author_url = "https://github.com/cikezhu"
    # 插件配置项ID前缀
    plugin_config_prefix = "DownloadSiteTag_"
    # 加载顺序
    plugin_order = 2
    # 可使用的用户级别
    auth_level = 1
    # 日志前缀
    LOG_TAG = "[DownloadSiteTag] "

    # 退出事件
    _event = threading.Event()
    # 私有属性
    _scheduler = None
    _enabled = False
    _onlyonce = False
    _interval = "计划任务"
    _interval_cron = "5 4 * * *"
    _interval_time = 6
    _interval_unit = "小时"
    _enabled_media_tag = False
    # 无历史种子识别剧名
    _enabled_media_recognize = False
    _enabled_tag = True
    _enabled_category = False
    _enabled_del_tags = False
    _category_movie = None
    _category_tv = None
    _category_anime = None
    _downloaders = None
    # 默认的tracker映射字符串（用于显示在界面上）
    _tracker_mappings_default = "\n".join([
        "chdbits.xyz -> ptchdbits.co",
        "agsvpt.trackers.work -> agsvpt.com",
        "tracker.cinefiles.info -> audiences.me",
        "# 格式说明：tracker域名 -> 映射域名",
        "# 使用 -> 作为分隔符",
        "# 每行一个映射规则，空行和以#开头的行会被忽略",
        "# 站点管理中必须存在对应的域名才能生效"
    ])
    _tracker_mappings_str = ""
    _tracker_mappings = {}
    _del_tags_task_rid = {}
    # 前缀配置
    _site_prefix = ""
    _media_prefix = ""
    _site_tag_aliases = {}

    def init_plugin(self, config: dict = None):
        # 初始化删除标签任务rid映射
        """停止旧任务并读取配置，按启用状态安排本实例任务。"""
        self._del_tags_task_rid = {}
        self._site_tag_aliases = {}
        # 初始化默认的tracker映射
        self._tracker_mappings = self._parse_tracker_mappings(self._tracker_mappings_default)
        # 读取配置
        if config:
            self._enabled = config.get("enabled")
            self._onlyonce = config.get("onlyonce")
            self._interval = config.get("interval") or "计划任务"
            self._interval_cron = config.get("interval_cron") or "5 4 * * *"
            self._interval_time = self.str_to_number(config.get("interval_time"), 6)
            self._interval_unit = config.get("interval_unit") or "小时"
            self._enabled_media_tag = config.get("enabled_media_tag")
            self._enabled_media_recognize = config.get("enabled_media_recognize")
            self._enabled_tag = config.get("enabled_tag")
            self._enabled_category = config.get("enabled_category")
            self._enabled_del_tags = config.get("enabled_del_tags")
            self._category_movie = config.get("category_movie") or "电影"
            self._category_tv = config.get("category_tv") or "电视"
            self._category_anime = config.get("category_anime") or "动漫"
            self._downloaders = config.get("downloaders")
            self._tracker_mappings_str = config.get("tracker_mappings_str", "")
            # 读取前缀配置
            self._site_prefix = config.get("site_prefix", "")
            self._media_prefix = config.get("media_prefix", "")
            self._site_tag_aliases = self._parse_site_tag_aliases(config.get("site_tag_aliases"))

            # 此设置对于老用户来说缺乏具体说明，因此如果为空，表示用户首次更新，则使用默认配置起到提示作用
            if not ("tracker_mappings_str" in config):
                config["tracker_mappings_str"] = self._tracker_mappings_default
                self.update_config(config)
            # 如果用户有配置，解析并合并到默认映射中
            elif self._tracker_mappings_str:
                user_mappings = self._parse_tracker_mappings(self._tracker_mappings_str)
                # 将用户映射合并到默认映射中，用户映射会覆盖默认映射中相同的key
                self._tracker_mappings.update(user_mappings)

            # 首次运行时，从下载器初始化rid映射
            if self._enabled_del_tags:
                self._task_del_unused_tags()

        # 停止现有任务
        self.stop_service()

        if self._onlyonce:
            # 创建定时任务控制器
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)
            # 执行一次, 关闭onlyonce
            self._onlyonce = False
            config.update({"onlyonce": self._onlyonce})
            self.update_config(config)
            # 添加 补全下载历史的标签与分类 任务
            self._scheduler.add_job(func=self._complemented_history, trigger='date',
                                    run_date=datetime.datetime.now(
                                        tz=pytz.timezone(settings.TZ)) + datetime.timedelta(seconds=3)
                                    )

            if self._scheduler and self._scheduler.get_jobs():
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

    def get_state(self) -> bool:
        """返回插件启用状态，供宿主决定是否注册服务。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """声明插件远程命令；无命令时沿用宿主空入口。"""
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        """声明插件接口及认证方式；无接口时沿用宿主空入口。"""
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
        # 初始化公共服务列表
        tasks = []
        if self._enabled:
            if self._enabled_del_tags:
                # 添加 删除所有未被任何种子使用的标签 任务 每5分钟执行一次
                tasks.append({
                    "id": "DeleteUnusedTags",
                    "name": "删除下载器中未被使用的标签",
                    "trigger": "interval",
                    "func": self._task_del_unused_tags,
                    "kwargs": {
                        "minutes": 5
                    }
                })
            if self._interval == "计划任务" or self._interval == "固定间隔":
                if self._interval == "固定间隔":
                    if self._interval_unit == "小时":
                        tasks.append({
                            "id": "DownloadSiteTag",
                            "name": "补全下载历史的标签与分类",
                            "trigger": "interval",
                            "func": self._complemented_history,
                            "kwargs": {
                                "hours": self._interval_time
                            }
                        })
                    else:
                        if self._interval_time < 5:
                            self._interval_time = 5
                            logger.info(f"{self.LOG_TAG}启动定时服务: 最小不少于5分钟, 防止执行间隔太短任务冲突")
                        tasks.append({
                            "id": "DownloadSiteTag",
                            "name": "补全下载历史的标签与分类",
                            "trigger": "interval",
                            "func": self._complemented_history,
                            "kwargs": {
                                "minutes": self._interval_time
                            }
                        })
                else:
                    tasks.append({
                        "id": "DownloadSiteTag",
                        "name": "补全下载历史的标签与分类",
                        "trigger": CronTrigger.from_crontab(self._interval_cron),
                        "func": self._complemented_history,
                        "kwargs": {}
                    })
        return tasks

    @staticmethod
    def str_to_number(s: Optional[str], i: int) -> int:
        """将配置转换为整数，非法或缺失值回退到默认值。"""
        try:
            return int(s)
        except (TypeError, ValueError):
            return i

    @staticmethod
    def custom_intersection(indexers, tags):
        """
        自定义交集算法, 用于处理标签与分类的交集(后缀匹配模式)
        """
        return {
            idx for idx in set(indexers)
            for tag in set(tags)
            if idx == tag or tag.endswith(idx)
        }

    def _complemented_history(self):
        """
        补全下载历史的标签与分类，且执行清理未使用的标签
        """
        if not self.service_infos:
            return
        logger.info(f"{self.LOG_TAG}开始执行 ...")
        # 记录处理的种子, 供辅种(无下载历史)使用
        dispose_history = {}
        # 所有站点索引
        indexers = [self._generate_site_tag(i.get("name")) for i in SitesHelper().get_indexers()]
        # JackettIndexers索引器支持多个站点, 如果不存在历史记录, 则通过tracker会再次附加其他站点名称
        indexers.append(self._generate_site_tag("JackettIndexers"))
        indexers = set(indexers)
        for service in self.service_infos.values():
            downloader = service.name
            downloader_obj = service.instance
            logger.info(f"{self.LOG_TAG}开始扫描下载器 {downloader} ...")
            if not downloader_obj:
                logger.error(f"{self.LOG_TAG} 获取下载器失败 {downloader}")
                continue
            # 获取下载器中的种子
            torrents, error = downloader_obj.get_torrents()
            # 如果下载器获取种子发生错误 或 没有种子 则跳过
            if error or not torrents:
                continue
            logger.info(f"{self.LOG_TAG}按时间重新排序 {downloader} 种子数：{len(torrents)}")
            # 按添加时间进行排序, 时间靠前的按大小和名称加入处理历史, 判定为原始种子, 其他为辅种
            torrents = self._torrents_sort(torrents=torrents, dl_type=service.type)
            logger.info(f"{self.LOG_TAG}下载器 {downloader} 分析种子信息中 ...")
            downloadhis = DownloadHistoryOper()
            siteshelper = SitesHelper()
            for torrent in torrents:
                try:
                    if self._event.is_set():
                        logger.info(
                            f"{self.LOG_TAG}停止服务")
                        return
                    # 获取已处理种子的key (size, name)
                    _key = self._torrent_key(torrent=torrent, dl_type=service.type)
                    # 获取种子hash
                    _hash = self._get_hash(torrent=torrent, dl_type=service.type)
                    if not _hash:
                        continue
                    # 获取种子当前标签
                    torrent_tags = self._get_label(torrent=torrent, dl_type=service.type)
                    torrent_cat = self._get_category(torrent=torrent, dl_type=service.type)
                    # 提取种子hash对应的下载历史，并复制为插件侧视图，避免修改宿主 ORM 对象。
                    record = downloadhis.get_by_hash(_hash)
                    if record is None:
                        # 如果找到已处理种子的历史, 表明当前种子是辅种, 否则创建一个空视图。
                        if _key and _key in dispose_history:
                            history = dispose_history[_key]
                            # 因为辅种站点必定不同, 所以需要更新站点名字 history.torrent_site
                            history.torrent_site = None
                        else:
                            history = _DownloadHistoryView()
                    else:
                        history = _DownloadHistoryView.from_record(record)
                        # 加入历史记录
                        if _key:
                            dispose_history[_key] = history
                    # 如果标签已经存在任意站点, 则不再添加站点标签
                    if indexers.intersection(set(torrent_tags)):
                        history.torrent_site = None
                    # 如果站点名称为空, 尝试通过trackers识别
                    elif not history.torrent_site:
                        trackers = self._get_trackers(torrent=torrent, dl_type=service.type)
                        for tracker in trackers:
                            # 检查tracker是否包含特定的关键字，并进行相应的映射
                            for key, mapped_domain in self._tracker_mappings.items():
                                if key in tracker:
                                    domain = mapped_domain
                                    break
                            else:
                                domain = StringUtils.get_url_domain(tracker)
                            site_info = siteshelper.get_indexer(domain)
                            if site_info:
                                history.torrent_site = site_info.get("name")
                                break
                        # 如果通过 tracker 仍无法识别站点，且媒体身份、类型、标题均为空，则跳过当前种子。
                        if (not history.torrent_site
                                and not history.media_id
                                and not history.type
                                and not history.title
                                and not (self._enabled_media_tag and self._enabled_media_recognize)):
                            continue
                    # 无下载历史标题时, 通过种子资源名识别媒体标题(结果持久缓存, 同名资源只识别一次)
                    if (not history.title
                            and self._enabled_media_tag
                            and self._enabled_media_recognize):
                        torrent_name = torrent.get("name") if service.type == "qbittorrent" else torrent.name
                        if torrent_name:
                            history.title = self._recognize_media_title(torrent_name, torrent_tags)

                    # 按设置生成需要写入的标签与分类
                    _tags = []
                    _cat = None

                    # 站点标签, 如果勾选开关的话 因允许torrent_site为空时运行到此, 因此需要判断torrent_site不为空
                    if self._enabled_tag and history.torrent_site:
                        site_tag = self._generate_site_tag(history.torrent_site)
                        _tags.append(site_tag)

                    # 媒体标题标签, 如果勾选开关的话 因允许title为空时运行到此, 因此需要判断title不为空
                    if self._enabled_media_tag and history.title:
                        media_tag = self._generate_media_tag(history.title)
                        _tags.append(media_tag)

                    # 分类, 如果勾选开关的话 <tr暂不支持> 因允许mtype为空时运行到此, 因此需要判断mtype不为空。为防止不必要的识别, 种子已经存在分类torrent_cat时 也不执行
                    if service.type == "qbittorrent" and self._enabled_category and not torrent_cat and history.type:
                        # 如果是电视剧 需要区分是否动漫
                        genre_ids = None
                        # 仅 TMDB 主身份可调用 TMDB 分类接口。
                        history_type = MediaType(history.type) if history.type else None
                        if (history.media_source == MediaSource.TMDB
                                and history.media_id
                                and history_type == MediaType.TV):
                            tmdb_info = self.chain.tmdb_info(
                                mtype=history_type,
                                tmdbid=history.media_id,
                            )
                            if tmdb_info:
                                genre_ids = tmdb_info.get("genre_ids")
                        _cat = self._genre_ids_get_cat(history.type, genre_ids)

                    # 识别并清理历史标签
                    tags_to_remove = []
                    if torrent_tags:
                        # 站点标签处理
                        if self._enabled_tag and history.torrent_site:
                            current_site_tag = self._generate_site_tag(history.torrent_site)
                            # 只清理明确的旧标签：裸站点名或当前前缀加原站点名。
                            # 不使用后缀匹配，避免误删刷流等其他插件标签。
                            original_tags = {history.torrent_site, f"{self._site_prefix or ''}{history.torrent_site}"}
                            tags_to_remove.extend(sorted(
                                (original_tags & set(torrent_tags)) - {current_site_tag}
                            ))

                        # 剧名标签处理
                        if history.title:
                            # 当前生效的剧名标签形式（留空前缀时为裸剧名）
                            current_media_tag = f"{self._media_prefix or ''}{history.title}"
                            # 与站点标签同理：只清理「裸剧名」这一种明确的旧形式，
                            # 避免用 endswith 把第三方插件写的、恰好以该剧名结尾的标签误删。
                            if history.title in torrent_tags and history.title != current_media_tag:
                                tags_to_remove.append(history.title)

                    # 去除种子已经存在的标签
                    if _tags and torrent_tags:
                        _tags = list(set(_tags) - set(torrent_tags))

                    # 如果分类一样, 那么不需要修改
                    if _cat == torrent_cat:
                        _cat = None

                    # 判断当前种子是否不需要修改
                    if not _cat and not _tags and not tags_to_remove:
                        continue

                    # 执行通用方法, 设置种子标签与分类
                    self._set_torrent_info(service=service, _hash=_hash, _torrent=torrent, _tags=_tags, _cat=_cat,
                                           _original_tags=torrent_tags, _tags_to_remove=tags_to_remove)
                except Exception as e:
                    logger.error(
                        f"{self.LOG_TAG}分析种子信息时发生了错误: {str(e)}")

            # 执行清理未使用标签
            if self._enabled_del_tags:
                self._del_unused_tags(service=service)

        logger.info(f"{self.LOG_TAG}执行完成")

    @staticmethod
    def _parse_site_tag_aliases(config: Optional[str]) -> dict[str, str]:
        """解析每行「原站点名 -> 标签别名」，忽略注释和无效规则。"""
        aliases = {}
        for line in (config or "").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, separator, alias = line.partition("->")
            name, alias = name.strip(), alias.strip()
            # 逗号是 qBittorrent 的标签分隔符，不允许别名产生额外标签。
            if separator and name and alias and "," not in alias and "->" not in alias:
                aliases[name] = alias
        return aliases

    def _generate_site_tag(self, site_name):
        """站点别名仅影响下载器标签，前缀在别名替换后拼接。"""
        if not site_name:
            return ""
        alias = self._site_tag_aliases.get(site_name, site_name)
        return f"{self._site_prefix or ''}{alias}"

    def _generate_media_tag(self, media_title):
        """
        生成带前缀的剧名标签
        """
        if not media_title:
            return ""
        if self._media_prefix:
            return f"{self._media_prefix}{media_title}"
        else:
            return media_title

    def _recognize_media_title(self, torrent_name: str, torrent_tags: Optional[List[str]] = None) -> Optional[str]:
        """
        从种子资源名识别媒体标题, 先本地解析再走媒体识别链。
        识别结果按解析出的标题名持久缓存(失败也缓存, 避免每轮定时任务重复调用识别接口)。
        种子已有该媒体其它语言/别名标签时沿用既有标签, 避免同一媒体打上多语言重复标签。
        """
        if not torrent_name:
            return None
        try:
            meta = MetaInfo(title=torrent_name)
        except Exception as e:
            logger.error(f"{self.LOG_TAG}解析种子名称失败: {torrent_name} {str(e)}")
            return None
        name = (meta.name or "").strip()
        if not name:
            return None
        # 年份和类型参与缓存身份，防止同名翻拍作品互相污染；不复用旧版仅按名称的缓存。
        cache_key = json.dumps([name, str(getattr(meta, "year", None) or ""),
                                str(getattr(meta, "type", None) or "")], ensure_ascii=False)
        cache = self.get_data("MediaTitleCacheV2") or {}
        if not isinstance(cache, dict):
            cache = {}
        if cache_key not in cache:
            try:
                mediainfo = self.chain.recognize_media(meta=meta, mtype=meta.type, cache=True)
            except Exception as err:
                # 暂时性服务异常不永久记为未识别，后续扫描仍可重试。
                logger.error(f"{self.LOG_TAG}识别媒体标题失败: {torrent_name} {err}")
                return None
            title = getattr(mediainfo, "title", None)
            cache[cache_key] = {"title": title, "names": list(getattr(mediainfo, "names", None) or [])} if title else {}
            self.save_data("MediaTitleCacheV2", cache)
        entry = cache[cache_key]
        if not isinstance(entry, dict) or not entry.get("title"):
            return None
        title = entry["title"]
        # 缓存保留标准标题和别名；每颗种子各自沿用已有标签，不传播另一颗种子的标签选择。
        for alias in [title, *entry.get("names", [])]:
            if alias in (torrent_tags or []) or self._generate_media_tag(alias) in (torrent_tags or []):
                return alias
        return title

    def _genre_ids_get_cat(self, mtype, genre_ids=None):
        """
        根据genre_ids判断是否<动漫>分类
        """
        _cat = None
        if mtype == MediaType.MOVIE or mtype == MediaType.MOVIE.value:
            # 电影
            _cat = self._category_movie
        elif mtype:
            ANIME_GENREIDS = settings.ANIME_GENREIDS
            if genre_ids \
                    and set(genre_ids).intersection(set(ANIME_GENREIDS)):
                # 动漫
                _cat = self._category_anime
            else:
                # 电视剧
                _cat = self._category_tv
        return _cat

    @staticmethod
    def _parse_tracker_mappings(mapping_str: str) -> dict:
        """
        解析tracker映射规则字符串为字典
        格式：tracker域名 -> 映射域名
        例如：chdbits.xyz -> ptchdbits.co
        使用"->"作为分隔符
        """
        tracker_mappings = {}
        if not mapping_str:
            return tracker_mappings

        lines = mapping_str.strip().split('\n')
        for line in lines:
            line = line.strip()
            if not line or line.startswith('#'):
                continue  # 跳过空行和注释行

            # 支持多种分隔符
            separators = ['->', '→', ':', '：']
            separator = None
            for sep in separators:
                if sep in line:
                    separator = sep
                    break

            if separator:
                parts = line.split(separator, 1)
                if len(parts) == 2:
                    key = parts[0].strip()
                    value = parts[1].strip()
                    if key and value:
                        tracker_mappings[key] = value
            else:
                # 如果没有找到分隔符，尝试按空格分割
                parts = line.split()
                if len(parts) >= 2:
                    tracker_mappings[parts[0].strip()] = parts[1].strip()

        return tracker_mappings

    @staticmethod
    def _torrent_key(torrent: Any, dl_type: str) -> Optional[Tuple[int, str]]:
        """
        按种子大小和时间返回key
        """
        if dl_type == "qbittorrent":
            size = torrent.get('size')
            name = torrent.get('name')
        else:
            size = torrent.total_size
            name = torrent.name
        if not size or not name:
            return None
        else:
            return size, name

    @staticmethod
    def _torrents_sort(torrents: Any, dl_type: str):
        """
        按种子添加时间排序
        """
        if dl_type == "qbittorrent":
            torrents = sorted(torrents, key=lambda x: x.get("added_on"), reverse=False)
        else:
            torrents = sorted(torrents, key=lambda x: x.added_date, reverse=False)
        return torrents

    @staticmethod
    def _get_hash(torrent: Any, dl_type: str):
        """
        获取种子hash
        """
        try:
            return torrent.get("hash") if dl_type == "qbittorrent" else torrent.hashString
        except Exception as e:
            print(str(e))
            return ""

    @staticmethod
    def _get_trackers(torrent: Any, dl_type: str):
        """
        获取种子trackers
        """
        try:
            if dl_type == "qbittorrent":
                """
                url	字符串	跟踪器网址
                status	整数	跟踪器状态。有关可能的值，请参阅下表
                tier	整数	跟踪器优先级。较低级别的跟踪器在较高级别的跟踪器之前试用。当特殊条目（如 DHT）不存在时，层号用作占位符时，层号有效。>= 0< 0tier
                num_peers	整数	跟踪器报告的当前 torrent 的对等体数量
                num_seeds	整数	当前种子的种子数，由跟踪器报告
                num_leeches	整数	当前种子的水蛭数量，如跟踪器报告的那样
                num_downloaded	整数	跟踪器报告的当前 torrent 的已完成下载次数
                msg	字符串	跟踪器消息（无法知道此消息是什么 - 由跟踪器管理员决定）
                """
                return [tracker.get("url") for tracker in (torrent.trackers or []) if
                        tracker.get("tier", -1) >= 0 and tracker.get("url")]
            else:
                """
                class Tracker(Container):
                    @property
                    def id(self) -> int:
                        return self.fields["id"]

                    @property
                    def announce(self) -> str:
                        return self.fields["announce"]

                    @property
                    def scrape(self) -> str:
                        return self.fields["scrape"]

                    @property
                    def tier(self) -> int:
                        return self.fields["tier"]
                """
                return [tracker.announce for tracker in (torrent.trackers or []) if
                        tracker.tier >= 0 and tracker.announce]
        except Exception as e:
            print(str(e))
            return []

    @staticmethod
    def _get_label(torrent: Any, dl_type: str):
        """
        获取种子标签
        """
        try:
            if dl_type == "qbittorrent":
                tags_str = torrent.get("tags", "")
                # 处理空字符串情况，并过滤掉空白标签
                return [tag.strip() for tag in tags_str.split(',') if tag.strip()] if tags_str else []
            else:
                return torrent.labels or []
        except Exception as e:
            print(str(e))
            return []

    @staticmethod
    def _get_category(torrent: Any, dl_type: str):
        """
        获取种子分类
        """
        try:
            return torrent.get("category") if dl_type == "qbittorrent" else None
        except Exception as e:
            print(str(e))
            return None

    def _set_torrent_info(self, service: ServiceInfo, _hash: str, _torrent: Any = None, _tags=None, _cat: str = None,
                          _original_tags: list = None, _tags_to_remove: Optional[list] = None):
        """
        设置种子标签与分类
        """
        if not service or not service.instance:
            return
        if _tags is None:
            _tags = []
        if _tags_to_remove is None:
            _tags_to_remove = []
        downloader_obj = service.instance
        if not _torrent:
            _torrent, error = downloader_obj.get_torrents(ids=_hash)
            if not _torrent or error:
                logger.error(
                    f"{self.LOG_TAG}设置种子标签与分类时发生了错误: 通过 {_hash} 查询不到任何种子!")
                return
            logger.info(
                f"{self.LOG_TAG}设置种子标签与分类: {_hash} 查询到 {len(_torrent)} 个种子")
            _torrent = _torrent[0]
        # 判断是否可执行
        if _hash and _torrent:
            # 下载器api不通用, 因此需分开处理
            if service.type == "qbittorrent":
                # 先移除需要删除的标签
                if _tags_to_remove:
                    downloader_obj.remove_torrents_tag(ids=_hash, tag=_tags_to_remove)
                # 再添加新标签
                if _tags:
                    downloader_obj.set_torrents_tag(ids=_hash, tags=_tags)
                # 设置分类 <tr暂不支持>
                if _cat:
                    # 尝试设置种子分类, 如果失败, 则创建再设置一遍
                    try:
                        _torrent.setCategory(category=_cat)
                    except Exception as e:
                        logger.warn(f"下载器 {service.name} 种子id: {_hash} 设置分类 {_cat} 失败：{str(e)}, "
                                    f"尝试创建分类再设置 ...")
                        # qBittorrent 适配器的分类创建仍通过 qbc 暴露，创建后才能重试当前种子。
                        downloader_obj.qbc.torrents_createCategory(name=_cat)
                        _torrent.setCategory(category=_cat)
            else:
                # 设置标签
                if _tags or _tags_to_remove:
                    # _original_tags = None表示未指定, 因此需要获取原始标签
                    if _original_tags is None:
                        _original_tags = self._get_label(torrent=_torrent, dl_type=service.type)
                    # 如果原始标签不是空的, 那么合并原始标签
                    if _original_tags:
                        _tags = list(set(_original_tags).union(set(_tags)))
                    # 移除需要删除的标签
                    if _tags_to_remove:
                        _tags = list(set(_tags) - set(_tags_to_remove))
                    downloader_obj.set_torrent_tag(ids=_hash, tags=_tags)
            logger.warn(
                f"{self.LOG_TAG}下载器: {service.name} 种子id: {_hash} {('  标签: ' + ','.join(_tags)) if _tags else ''} {('  分类: ' + _cat) if _cat else ''}")

    def _task_del_unused_tags(self):
        """
        公共服务：删除所有未被任何种子使用的标签，遍历全部下载器
        """
        if not self.service_infos:
            return
        for service in self.service_infos.values():
            # 仅qb支持删除未使用标签
            if service.type != "qbittorrent":
                continue
            downloader = service.name
            downloader_obj = service.instance
            if not downloader_obj:
                logger.error(f"{self.LOG_TAG} 删除未使用标签公共服务，获取下载器失败 {downloader}")
                continue
            try:
                # qBittorrent 的增量同步接口仍由 qbc 暴露，用于发现删除种子事件。
                if downloader not in self._del_tags_task_rid:
                    data = downloader_obj.qbc.sync_maindata(rid=0)
                    logger.info(f"{self.LOG_TAG}初始化删除未使用标签任务 RID for {downloader}  full_update: {data.get('full_update', False)}")
                    self._del_tags_task_rid[downloader] = data.get("rid", 0)
                else:
                    # 提取上次返回的 rid
                    last_rid = self._del_tags_task_rid[downloader]
                    data = downloader_obj.qbc.sync_maindata(rid=last_rid)
                    # 更新 rid 用于下次访问
                    self._del_tags_task_rid[downloader] = data.get("rid", last_rid)
                    # 可能服务器重启，或其他原因导致 rid 状态已被重置
                    if data.get("full_update", False):
                        logger.info(f"{self.LOG_TAG}重置删除未使用标签任务 RID for {downloader}  full_update: {data.get('full_update', False)}")
                        continue
                    if data.get('torrents_removed', []):
                        logger.info(f"{self.LOG_TAG}删除未使用标签任务 RID for {downloader} 发现删除种子，即将执行清理未使用标签操作！")
                        # 指定下载器服务，执行删除未使用标签
                        self._del_unused_tags(service=service)
            except Exception as e:
                logger.error(
                    f"{self.LOG_TAG}删除未使用标签公共服务，下载器：{downloader}   发生了错误: {str(e)}")

    def _del_unused_tags(self, service: ServiceInfo, torrents: Any = None):
        """
        删除所有未被任何种子使用的标签, 可指定下载器与种子列表
        """
        # 只有qb下载器才需要删除未使用的标签，TR下载器未使用标签会自动移除
        if not service or not service.instance or service.type != "qbittorrent":
            return

        downloader_obj = service.instance
        try:
            # 获取所有现有的标签 调用内部qbc的API
            all_tags = downloader_obj.qbc.torrents_tags()
            if not all_tags:
                logger.info(
                    f"{self.LOG_TAG}下载器: {service.name} 当前没有任何标签，跳过删除未使用标签操作")
                return
            # 获取下载器中的种子
            if not torrents:
                torrents, error = downloader_obj.get_torrents()
                # 如果下载器获取种子发生错误 或 没有种子 则跳过
                if error or not torrents:
                    logger.warn(
                        f"{self.LOG_TAG}删除所有未被任何种子使用的标签时发生了错误或查询不到任何种子!")
                    return
            logger.info(
                f"{self.LOG_TAG}删除所有未被任何种子使用的标签: {service.name} 查询到 {len(torrents)} 个种子")
            # 收集所有正在被使用的标签
            used_tags_set = set()
            for torrent in torrents:
                tag = self._get_label(torrent=torrent, dl_type=service.type)
                if tag:  # 确保种子有标签
                    used_tags_set.update(tag)
            # 计算未使用的标签（在全部标签中但不在使用集合中）
            unused_tags = [tag for tag in all_tags if tag not in used_tags_set]
            # 删除未使用的标签
            if unused_tags:
                downloader_obj.delete_torrents_tag(ids=None, tag=unused_tags)
                logger.info(
                    f"{self.LOG_TAG}删除所有未被任何种子使用的标签: {",".join(unused_tags)}")
        except Exception as e:
            logger.error(
                f"{self.LOG_TAG}删除所有未被任何种子使用的标签时发生了错误: {str(e)}")


    @eventmanager.register(EventType.DownloadAdded)
    def download_added(self, event: Event):
        """
        添加下载事件
        """
        if not self.get_state():
            return

        if not event.event_data:
            return

        try:
            downloader = event.event_data.get("downloader")
            if not downloader:
                logger.info("触发添加下载事件，但没有获取到下载器信息，跳过后续处理")
                return

            service = self.service_infos.get(downloader)
            if not service:
                logger.info(f"触发添加下载事件，但没有监听下载器 {downloader}，跳过后续处理")
                return

            context: Context = event.event_data.get("context")
            _hash = event.event_data.get("hash")
            _torrent = context.torrent_info
            _media = context.media_info
            _tags = []
            _cat = None
            # 站点标签, 如果勾选开关的话
            if self._enabled_tag and _torrent.site_name:
                site_tag = self._generate_site_tag(_torrent.site_name)
                _tags.append(site_tag)
            # 媒体标题标签, 如果勾选开关的话
            if self._enabled_media_tag and _media.title:
                media_tag = self._generate_media_tag(_media.title)
                _tags.append(media_tag)
            # 分类, 如果勾选开关的话 <tr暂不支持>
            if self._enabled_category and _media.type:
                _cat = self._genre_ids_get_cat(_media.type, _media.genre_ids)
            if _hash and (_tags or _cat):
                # 执行通用方法, 设置种子标签与分类
                self._set_torrent_info(service=service, _hash=_hash, _tags=_tags, _cat=_cat)
        except Exception as e:
            logger.error(
                f"{self.LOG_TAG}分析添加下载事件时发生了错误: {str(e)}")

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """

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
                                        'component': 'VCheckboxBtn',
                                        'props': {
                                            'model': 'enabled_tag',
                                            'label': '自动站点标签',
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
                                        'component': 'VCheckboxBtn',
                                        'props': {
                                            'model': 'enabled_media_tag',
                                            'label': '自动剧名标签',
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
                                        'component': 'VCheckboxBtn',
                                        'props': {
                                            'model': 'enabled_category',
                                            'label': '自动设置分类',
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
                                        'component': 'VCheckboxBtn',
                                        'props': {
                                            'model': 'onlyonce',
                                            'label': '补全下载历史的标签与分类(一次性任务)'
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
                                        'component': 'VCheckboxBtn',
                                        'props': {
                                            'model': 'enabled_del_tags',
                                            'label': '自动删除未使用标签',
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
                                        'component': 'VCheckboxBtn',
                                        'props': {
                                            'model': 'enabled_media_recognize',
                                            'label': '无历史种子识别剧名',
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
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '无历史种子识别剧名：对下载历史中查不到的种子(辅种/外部添加)，从种子资源名识别媒体标题并打剧名标签。首次会对未识别的资源名调用TMDB识别并持久缓存结果，之后不再重复识别。'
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
                                            'model': 'site_prefix',
                                            'label': '站点标签前缀',
                                            'placeholder': '留空表示不使用前缀，自动识别历史标签并更新',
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
                                            'model': 'media_prefix',
                                            'label': '剧名标签前缀',
                                            'placeholder': '留空表示不使用前缀，自动识别历史标签并更新',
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
                                            'multiple': True,
                                            'chips': True,
                                            'clearable': True,
                                            'model': 'downloaders',
                                            'label': '下载器',
                                            'items': [{"title": config.name, "value": config.name}
                                                      for config in DownloaderHelper().get_configs().values()]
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
                                        'component': 'VSelect',
                                        'props': {
                                            'model': 'interval',
                                            'label': '定时任务',
                                            'items': [
                                                {'title': '禁用', 'value': '禁用'},
                                                {'title': '计划任务', 'value': '计划任务'},
                                                {'title': '固定间隔', 'value': '固定间隔'}
                                            ]
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 3,
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'interval_cron',
                                            'label': '计划任务设置',
                                            'placeholder': '5 4 * * *'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 6,
                                    'md': 3,
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'interval_time',
                                            'label': '固定间隔设置, 间隔每',
                                            'placeholder': '6'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 6,
                                    'md': 3,
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'model': 'interval_unit',
                                            'label': '单位',
                                            'items': [
                                                {'title': '小时', 'value': '小时'},
                                                {'title': '分钟', 'value': '分钟'}
                                            ]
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
                                            'text': '定时任务：支持两种定时方式，主要针对辅种刷流等种子补全站点信息。如没有对应的需求建议切换为禁用。'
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
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'category_movie',
                                            'label': '电影分类名称(默认: 电影)',
                                            'placeholder': '电影',
                                            'hint': '请填写下载器里已创建的电影分类名称'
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
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'category_tv',
                                            'label': '电视分类名称(默认: 电视)',
                                            'placeholder': '电视',
                                            'hint': '请填写下载器里已创建的电视分类名称'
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
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'category_anime',
                                            'label': '动漫分类名称(默认: 动漫)',
                                            'placeholder': '动漫',
                                            'hint': '请填写下载器里已创建的动漫分类名称'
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
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'site_tag_aliases',
                                            'label': '站点标签别名',
                                            'rows': 3,
                                            'placeholder': '馒头 -> MT',
                                            'hint': '每行一条：原站点名 -> 标签别名；未匹配时保持原名，前缀在替换后添加。'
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
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '以下为tracker映射规则，您可以根据需要修改或添加新的规则。'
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
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'tracker_mappings_str',
                                            'label': 'Tracker域名映射规则',
                                            'rows': 8,
                                            'placeholder': '每行一个映射，格式：tracker域名 -> 映射域名\n例如：chdbits.xyz -> ptchdbits.co',
                                            'hint': '支持的分隔符：->, →, :, ：，空格'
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
            "enabled_tag": True,
            "enabled_media_tag": False,
            "enabled_media_recognize": False,
            "enabled_category": False,
            "enabled_del_tags": False,
            "category_movie": "电影",
            "category_tv": "电视",
            "category_anime": "动漫",
            "interval": "计划任务",
            "interval_cron": "5 4 * * *",
            "interval_time": "6",
            "interval_unit": "小时",
            "tracker_mappings_str": self._tracker_mappings_default,  # 添加默认的映射规则字符串
            "site_prefix": "",
            "site_tag_aliases": "",
            "media_prefix": ""
        }

    def get_page(self) -> List[dict]:
        """返回插件详情页面；没有独立页面时保留空入口。"""
        pass

    def stop_service(self):
        """
        停止服务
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
