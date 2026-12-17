import base64
import datetime
import json
import math
import re
import time
import traceback
from typing import Any, Optional, List, Dict

from app.chain.search import SearchChain
from app.schemas.types import SystemConfigKey, MessageType, MediaSource
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.media import MediaInfo, TorrentInfo, MetaVideo, MetaBase, MetaInfo
from app.sdk.network import RequestUtils, SitesHelper
from app.sdk.services import DownloaderHelper
from app.sdk.utilities import StringUtils


from app.plugins.autosports.search.indexer import build_sportscult_indexer
from app.plugins.autosports.search.models import Matchinfo


# 已整理文件名末尾可能残留在客队名后的压制/媒体后缀词
_MATCHUP_TAIL_NOISE = frozenset({
    "dl", "rip", "web", "webdl", "webrip", "hdtv", "pdtv", "sdtv", "satrip",
    "satfeed", "bluray", "bdrip", "brrip", "remux", "dvdrip", "hdr", "hdr10",
    "hlg", "dv", "hevc", "avc", "x264", "x265", "h264", "h265", "aac", "ddp",
    "ac3", "dts", "flac", "dual", "multi", "ts", "mkv", "mp4", "avi", "mov",
    "4k", "2k", "uhd", "fhd", "hd", "sd", "2160p", "1440p", "1080p", "1080i",
    "720p", "576i", "576p", "480p",
})

# 比较两支球队是否为同一支队伍时可忽略的常见俱乐部前缀、后缀与虚词
_TEAM_NAME_AFFIXES = frozenset({
    "fc", "cf", "cd", "ud", "rc", "rcd", "sd", "ad", "ca", "sc", "ac", "as",
    "ss", "ssc", "sv", "kv", "fk", "sk", "bk", "club", "de", "del", "la", "el",
    "real", "sporting", "balompie", "futbol", "football", "calcio", "sad",
})


class Search:

    """AutoSports search 相关方法。"""

    def _stamp_torrent_identity(self, torrent: TorrentInfo) -> None:
        """
        给本站种子写入插件数据源身份，供下载链路按体育规则识别。

        :param torrent: 待写入身份的种子信息
        """
        if not torrent or getattr(torrent, "media_source", None):
            return
        cache_key = torrent.title or ""
        cached = self._stamp_cache.get(cache_key)
        now = time.time()
        if cached and now - cached[0] < self._STAMP_CACHE_TTL:
            identity = cached[1]
        else:
            mediainfo = self._recognize_sports_media(MetaInfo(
                title=torrent.title or "",
                subtitle=torrent.description,
            ))
            identity = (str(mediainfo.media_source), mediainfo.media_id) if mediainfo else None
            if len(self._stamp_cache) > 500:
                self._stamp_cache.clear()
            self._stamp_cache[cache_key] = (now, identity)
        if not identity:
            return
        torrent.media_source = MediaSource(identity[0])
        torrent.media_id = identity[1]

    def filter_torrents(self, rule_groups: List[str], torrent_list: List[TorrentInfo],
                        mediainfo: MediaInfo = None) -> List[TorrentInfo]:
        """
        重载宿主的种子规则过滤，让本站种子绕开搜索过滤规则。

        只返回“本站种子里会被宿主规则排除”的那部分：宿主随后仍会对完整列表执行一次过滤，
        插件结果与宿主结果合并后本站种子全部保留、其它站点照旧过滤。这样既不改动调用方的
        列表（分页搜索会复用同一个列表），也不会产生重复结果。

        :param rule_groups: 宿主传入的过滤规则组名称
        :param torrent_list: 待过滤的种子列表，方法内不会修改
        :param mediainfo: 媒体信息，标题搜索时为空
        :return: 会被宿主规则排除的本站种子列表；没有本站种子时返回空列表
        """
        if getattr(self._filter_isolation, "active", False) or not torrent_list:
            return []

        kept = [torrent for torrent in torrent_list if self._is_sportscult_torrent(torrent)]
        if not kept:
            return []

        # 若启动阶段尚未完成认证，在命中本站种子时补齐索引规则校验与站点 ID
        if self._sportscult_site_id is None:
            self._ensure_sportscult_indexer()
            self._resolve_sportscult_site_id()

        # 给本站种子写入插件数据源身份，下载时宿主会按该来源调用插件识别
        for torrent in kept:
            self._stamp_torrent_identity(torrent)

        # 开启该开关时不放行，本站种子和普通站点一样按宿主规则过滤
        if self._filter_builtin_search:
            return []

        # 先让宿主规则过滤一次本站种子，算出其中会被排除的部分；
        # 置位隔离标记，避免这次内部调用再次进入本方法。
        self._filter_isolation.active = True
        try:
            passed = self.chain.filter_torrents(
                rule_groups=rule_groups,
                torrent_list=list(kept),
                mediainfo=mediainfo,
            ) or []
        finally:
            self._filter_isolation.active = False

        passed_ids = {id(torrent) for torrent in passed}
        bypassed = [torrent for torrent in kept if id(torrent) not in passed_ids]
        if bypassed:
            logger.info(f"内置搜索过滤放行 {len(bypassed)} 个 Sportscult 种子（不受 MP 过滤规则限制）")
        return bypassed

    def _is_sportscult_torrent(self, torrent: TorrentInfo) -> bool:
        """
        判断种子是否来自 Sportscult 站点。

        依次按站点名称、详情/下载地址域名及惰性解析的站点 ID 判断。

        :param torrent: 待判断的种子信息
        :return: 命中 Sportscult 站点时返回 True
        """
        if not torrent:
            return False
        site_name = (getattr(torrent, "site_name", None) or "").strip().casefold()
        if site_name == "sportscult":
            return True
        page_url = (getattr(torrent, "page_url", None) or "").casefold()
        enclosure = (getattr(torrent, "enclosure", None) or "").casefold()
        if "sportscult.org" in page_url or "sportscult.org" in enclosure:
            return True
        site_id = getattr(torrent, "site", None)
        if not site_id:
            return False
        if self._sportscult_site_id is None:
            self._resolve_sportscult_site_id()
        return bool(self._sportscult_site_id and site_id == self._sportscult_site_id)

    def check(self):
        """
        自动下载 SportsCult 球队最新内容
        """

        if not self._teams_info:
            logger.error(f"未输入球队名，不会进行任何操作，请输入球队名再试")
            return
        # 读取历史记录
        if self._clearflag:
            history = []
        else:
            history: List[dict] = self.get_data('history') or []

        searchchain = SearchChain()

        # 每次搜索前优先校验内置规则，缺失或不可用时回退使用插件规则
        self._ensure_sportscult_indexer()
        sportscult_indexer_id = self.get_sportscult_indexer()

        if not sportscult_indexer_id:
            logger.error("Sportscult 站点配置错误，不再继续执行插件相关功能")
            return
        # 记录站点 ID，供 filter_torrents 识别本站种子
        self._sportscult_site_id = sportscult_indexer_id

        # 识别本地已入库所有比赛的信息
        exist_matches: Dict[str, Dict[int, list]] = self._exists_match(use_cache=False)
        if self._sync_all:
            # 如果启用了全量扫描，开始全量同步目录中所有体育比赛文件
            self.sync_all(exist_matches=exist_matches)
            logger.info("文件同步结束")
            if exist_matches:
                logger.info(f"文件同步后，已入库媒体信息为:")
                for competition_name in exist_matches.keys():
                    logger.info(f"{competition_name} {exist_matches[competition_name]}")

        elif self._action == "transfer":
            # 仅作整理，不下载
            logger.info(f"仅整理文件，不下载新种子")
            self.sync_all(exist_matches=exist_matches)
            logger.info("文件同步结束")
            if exist_matches:
                logger.info(f"文件同步后，已入库媒体信息为:")
                for competition_name in exist_matches.keys():
                    logger.info(f"{competition_name} {exist_matches[competition_name]}")
            self._clearflag = False
            # 保存历史记录
            self.save_data('history', history)
            return

        # 搜索模块
        results = []
        for team_info in self._teams_info.split("\n"):
            # 在 SportsCult 搜索种子
            if not team_info:
                continue
            logger.info(f"开始在 Sportscult 以关键词 {team_info} 搜索比赛...")

            # 显式传空规则组：不使用 MoviePilot 的「搜索过滤规则组」，
            # 否则影视/番剧的质量规则会在插件识别之前把 720p、无分辨率标记的比赛种子直接滤掉。
            # 是否下载交给插件自己的 include/exclude/size_range/lowest_pix 判断。
            search_results = searchchain.search_by_title(title=team_info, sites=[sportscult_indexer_id],
                                                         rule_groups=[])
            if not search_results:
                logger.error(f"未获取到该球队相关比赛种子，请更换关键词再试试：{team_info}")
                self._log_site_search_hint()
                continue
            else:
                logger.info(f"站点返回 {len(search_results)} 条结果（已跳过 MP 搜索过滤规则）")
                results.extend(search_results)
        if not results:
            logger.error(f"所有关键词 ({'/'.join(self._teams_info.split('\n'))}) 都未搜索到任何结果，请检查球队关键词设置")

        # 清空比赛元数据缓存
        if not self._cached_matches:
            self._cached_matches = {}

        # 初始化搜索到的比赛信息的储存对象
        matchesinfo = []

        # 解析数据
        for result in results:
            try:
                title = result.torrent_info.title
                logger.info(f"找到种子：{title}，开始处理......")
                description = result.torrent_info.description or ""
                size = result.torrent_info.size
                # 检查是否处理过
                if not title or title in [h.get("torrent_title") for h in history]:
                    logger.info("已处理过该种子，请清除记录后重试")
                    continue
                combined_text = f"{title} {description}"
                # 默认排除篮球等其它比赛的关键词
                not_football = ['basketball', 'baseball', 'hockey']
                if any(x in combined_text.lower() for x in not_football):
                    logger.info("该种子不是足球比赛，跳过")
                    continue
                # 检查规则
                include_patterns = self._split_filter_patterns(self._include)
                if include_patterns and not self._matches_any_pattern(include_patterns, combined_text):
                    logger.info("该种子不符合包含规则，跳过")
                    continue
                exclude_patterns = self._split_filter_patterns(self._exclude)
                if exclude_patterns and self._matches_any_pattern(exclude_patterns, combined_text):
                    logger.info("该种子不符合排除规则，跳过")
                    continue
                if self._size_range:
                    sizes = [float(_size) * 1024 ** 3 for _size in self._size_range.split("-")]
                    size_bytes = float(size or 0)
                    size_gb = size_bytes / 1024 ** 3
                    if len(sizes) == 1 and size_bytes < sizes[0]:
                        logger.info(f"该种子大小不符合条件：{size_gb:.2f} GB，设置下限 {self._size_range} GB")
                        continue
                    elif len(sizes) > 1 and not sizes[0] <= size_bytes <= sizes[1]:
                        logger.info(f"该种子大小不在指定范围：{size_gb:.2f} GB，设置范围 {self._size_range} GB")
                        continue

                # 种子
                gotten_torrentinfo = result.torrent_info
                gotten_metainfo = result.meta_info
                # 识别体育比赛信息
                gotten_match_mediainfo = self.recognize_competition_mediainfo(gotten_torrentinfo, gotten_metainfo)
                if not gotten_match_mediainfo:
                    # 如果未识别成功，跳过
                    continue
                preview_season, preview_date = self._resolve_match_season_and_date(
                    gotten_match_mediainfo,
                    gotten_metainfo,
                )
                if preview_season is not None and not self._is_season_allowed(preview_season, preview_date):
                    logger.info(
                        f"跳过非目标赛季比赛（识别赛季：{preview_season}，当前赛季：{self._get_current_season()}，"
                        f"允许最近 {self._recent_seasons} 个赛季）：{title}"
                    )
                    continue
                gotten_match_metainfo, gotten_episode_metainfo = self.recognized_match_metainfo(
                    gotten_match_mediainfo,
                    gotten_metainfo,
                )
                if not gotten_match_metainfo:
                    # 如果未识别成功，跳过
                    continue
                resolved_date = preview_date or self._parse_iso_date(
                    getattr(gotten_episode_metainfo, "air_date", None)
                )
                if not self._is_season_allowed(getattr(gotten_match_metainfo, "begin_season", None), resolved_date):
                    logger.info(
                        f"跳过非目标赛季比赛（识别赛季：{getattr(gotten_match_metainfo, 'begin_season', None)}，"
                        f"当前赛季：{self._get_current_season()}，允许最近 {self._recent_seasons} 个赛季）：{title}"
                    )
                    continue
                if not getattr(gotten_match_metainfo, "begin_episode", None) or gotten_match_metainfo.episode == "E00":
                    logger.warning(f"种子 {title} 未识别到轮次，跳过添加下载")
                    continue

                filter_groups = self.systemconfig.get(SystemConfigKey.SubscribeFilterRuleGroups)

                # 过滤种子
                if self._filter:
                    # 插件自定义过滤时让重载的 filter_torrents 放行，按配置的规则组正常过滤
                    self._filter_isolation.active = True
                    try:
                        result = self.chain.filter_torrents(
                            rule_groups=filter_groups,
                            torrent_list=[gotten_torrentinfo],
                            mediainfo=gotten_match_mediainfo
                        )
                    finally:
                        self._filter_isolation.active = False
                    if not result:
                        logger.info(f"{title} 不匹配过滤规则")
                        continue

                offline_info = self._get_competition_offline_info(gotten_match_mediainfo.title)
                multi_leg_episodes = self._get_multi_leg_episodes(offline_info)
                if self._is_match_in_history(
                    history,
                    gotten_match_metainfo,
                    match_date=resolved_date,
                    multi_leg_episodes=multi_leg_episodes,
                ):
                    logger.info(
                        f"处理搜索到的种子时，发现 {gotten_match_metainfo.title_year} "
                        f"{gotten_match_metainfo.season_episode} ({gotten_match_metainfo.subtitle}) "
                        f"已存在下载记录，跳过"
                    )
                    continue

                # 判断媒体库是否已存在该场比赛
                is_in = self.is_match_in_vault(
                    exist_matches,
                    gotten_match_metainfo,
                    allow_unknown_episode=bool(offline_info),
                    multi_leg_episodes=multi_leg_episodes,
                )
                if is_in:
                    logger.info(
                        f'处理搜索到的种子时，发现 '
                        f'{gotten_match_metainfo.title_year} {gotten_match_metainfo.season_episode} 己入库，不再处理')
                    continue
                else:
                    logger.info(
                        f'处理搜索到的种子时，发现 '
                        f'{gotten_match_metainfo.title_year} {gotten_match_metainfo.season_episode} 未入库，继续处理')

                # 判断新搜索到的种子是否比之前的种子更好
                gotten_matchinfo = self.Matchinfo(
                    gotten_torrentinfo,
                    gotten_match_mediainfo,
                    gotten_match_metainfo,
                    match_date=resolved_date,
                )
                gotten_matchinfo.language = self.recognize_language(gotten_match_metainfo)
                gotten_matchinfo.pix = self._parse_pix(gotten_metainfo.resource_pix)
                self.find_best(force_en=self._force_en, lowest_pix=self._lowest_pix, matchesinfo=matchesinfo,
                               new_matchinfo=gotten_matchinfo)
            except Exception as err:
                logger.error(f'自动寻找种子模块出错：{str(err)} - {traceback.format_exc()}')

        # 新增处理的比赛场数计数
        processed_num = 0

        for final_matchinfo in matchesinfo:
            if self._max_download and processed_num >= self._max_download:
                logger.info(f"已处理种子数量超过最大限制 {self._max_download}，不再添加新的种子")
                break
            torrentinfo = final_matchinfo.torrentinfo
            match_mediainfo = final_matchinfo.mediainfo
            match_metainfo = final_matchinfo.metainfo
            title = torrentinfo.title
            # 下载或订阅
            if self._action == "download":
                if not getattr(match_metainfo, "begin_episode", None) or match_metainfo.episode == 'E00':
                    logger.warning(f"种子 {torrentinfo.title} 未识别到轮次，跳过添加下载")
                    continue
                # 添加下载
                is_existed, torrent_hash = self._download(torrentinfo, self._start_paused, metainfo=match_metainfo)
                if not torrent_hash:
                    logger.warning(f'{title} 下载失败')
                    processed_num += 1
                else:
                    round_display = self._format_round_display(match_metainfo.cn_name)
                    home_crest, away_crest = self._match_crest_pair(match_metainfo.subtitle)
                    if is_existed:
                        logger.info(f'{title} 已存在，种子 HASH 值为：{torrent_hash}')
                    else:
                        logger.info(f'{title} 下载成功，种子 HASH 值为：{torrent_hash}')
                        # 发送消息
                        self.post_message(mtype=MessageType.Download,
                                          title=f"体育比赛种子【{title}】已开始下载",
                                          text=f"赛事：{match_mediainfo.title}\n"
                                               f"轮次: {round_display}\n"
                                               f"对阵: {match_metainfo.subtitle}")
                    # 存储历史记录
                    history.append({
                        "torrent_title": torrentinfo.title,
                        "competition_name": match_metainfo.title,
                        "roundinfo": match_metainfo.season_episode,
                        "round_cn_name": round_display,
                        "matchmake": match_metainfo.subtitle,
                        "match_date": (
                            f"{final_matchinfo.match_date[0]:04d}-"
                            f"{final_matchinfo.match_date[1]:02d}-"
                            f"{final_matchinfo.match_date[2]:02d}"
                            if final_matchinfo.match_date else ""
                        ),
                        "home_crest": home_crest,
                        "away_crest": away_crest,
                        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    })
                    processed_num += 1
            else:
                # TODO: 支持订阅功能
                # logger.error(f'暂不支持订阅功能，请等待适配')
                # # 保存历史记录
                # self.save_data('history', history)
                # # 缓存只清理一次
                # self._clearflag = False
                # return
                # # 检查是否在订阅中
                # subflag = subscribechain.exists(mediainfo=match_mediainfo, meta=match_metainfo)
                # if subflag:
                #     logger.info(f'{match_mediainfo.title_year} {metainfo.season} 正在订阅中')
                #     continue
                # # 添加订阅
                # subscribechain.add(title=match_mediainfo.title,
                #                    year=match_mediainfo.year,
                #                    mtype=match_mediainfo.type,
                #                    tmdbid=match_mediainfo.tmdb_id,
                #                    season=metainfo.begin_season,
                #                    exist_ok=True,
                #                    username="AutoSports")
                pass

        if not processed_num:
            logger.info(f"未找到任何种子或所有比赛已入库，不进行添加任何下载")
        logger.info(f"AutoSports 下载任务刷新完成")
        # 保存历史记录
        self.save_data('history', history)


        # 30 分钟后分别尝试再次整理 (已用增量监控目录服务替代)
        # logger.info(f"等待 30 分钟后再次尝试进行比赛整理")
        # transfer_scheduler = BackgroundScheduler(timezone=settings.TZ)
        # transfer_scheduler.add_job(func=self.sync_all, trigger='date',
        #                          run_date=datetime.datetime.now(
        #                              tz=pytz.timezone(settings.TZ)) + datetime.timedelta(minutes=30)
        #                          )
        # # 挂载刮削任务
        # if transfer_scheduler.get_jobs():
        #     transfer_scheduler.print_jobs()
        #     transfer_scheduler.start()

        # 缓存只清理一次
        self._clearflag = False

    def process_data(self, key: str = '', value = None):
        """
        使用系统级缓存处理事件
        @param key: 要保存到的键
        @param value: 要保存的值
        @return: 若查询到，返回查询到的值，否则返回空
        """
        # 检查缓存
        if key in self._system_cache:
            # 若有值则返回查询到的值
            return self._system_cache[key]
        # 如果对应key且未传入任何要缓存的value，则返回空
        if not value:
            return None
        # 否则，存储传入的对象
        self._system_cache[key] = value
        return value

    @staticmethod
    def _is_sportscult_indexer_dict(indexer: dict) -> bool:
        """
        判断站点索引配置是否对应 Sportscult 站点。

        优先按站点域名匹配，兼容默认名称 SportsCult/Sportscult 及用户自定义站点名。

        :param indexer: 站点索引配置字典
        :return: 命中 Sportscult 站点时返回 True
        """
        if not isinstance(indexer, dict):
            return False
        raw_domain = str(indexer.get("domain") or "").strip()
        if raw_domain:
            try:
                domain = StringUtils.get_url_domain(raw_domain).casefold()
            except RuntimeError:
                domain = StringUtils.get_url_netloc(raw_domain)[1].casefold()
            if domain == "sportscult.org" or "sportscult.org" in raw_domain.casefold():
                return True
        return (str(indexer.get("name") or "")).strip().casefold() == "sportscult"

    @classmethod
    def _has_builtin_sportscult(cls, sites_helper: Any) -> bool:
        """
        判断宿主站点目录中是否已内置或登记 sportscult.org。

        通过 get_indexsites() 检查站点索引清单，不依赖站点认证状态。

        :param sites_helper: 宿主 SitesHelper 实例
        :return: 清单中包含 sportscult.org 时返回 True
        """
        try:
            index_sites = sites_helper.get_indexsites()
        except Exception as err:
            logger.debug(f"读取宿主内置站点目录失败：{str(err)}")
            return False
        if isinstance(index_sites, dict):
            return any(str(key).strip().casefold() == "sportscult.org" for key in index_sites)
        if isinstance(index_sites, list):
            return any(
                isinstance(item, dict) and cls._is_sportscult_indexer_dict(item)
                for item in index_sites
            )
        return False

    @staticmethod
    def _is_usable_sportscult_indexer(indexer: dict) -> bool:
        """
        判断现有 Sportscult 索引器配置是否具备有效的 xbtit 搜索与解析规则。

        若搜索或浏览路径仍指向错误的 browse.php、旧首页分页 ?p={page}，
        或缺少种子列表与字段选择器，则判定为不可用。

        :param indexer: 宿主返回的站点索引器配置字典
        :return: 索引器具备有效搜索与解析规则时返回 True
        """
        if not isinstance(indexer, dict) or not indexer:
            return False
        search = indexer.get("search")
        if not isinstance(search, dict):
            return False
        paths = search.get("paths")
        if not isinstance(paths, list) or not paths:
            return False
        path_strs = [
            str(item.get("path") or "").strip()
            for item in paths
            if isinstance(item, dict) and str(item.get("path") or "").strip()
        ]
        if not path_strs:
            return False
        if any("browse.php" in path.casefold() for path in path_strs):
            return False
        if not any("page=torrents" in path.casefold() for path in path_strs):
            return False
        browse = indexer.get("browse")
        if isinstance(browse, dict):
            browse_path = str(browse.get("path") or "").strip().casefold()
            if browse_path and ("browse.php" in browse_path or browse_path == "?p={page}"):
                return False
        torrents = indexer.get("torrents")
        if not isinstance(torrents, dict):
            return False
        return bool(torrents.get("list") and torrents.get("fields"))

    @classmethod
    def _ensure_sportscult_indexer(cls) -> None:
        """
        优先复用宿主可用的内置 Sportscult 索引规则，缺失或不可用时回退添加插件规则。

        老版本宿主未内置 sportscult.org 时直接注册；已内置且尚未通过站点认证（auth_level < 2）时，
        延后到认证完成后的搜索或过滤阶段再校验规则有效性，避免触发未认证错误日志。
        """
        sites_helper = SitesHelper()
        if not cls._has_builtin_sportscult(sites_helper):
            sites_helper.add_indexer(domain="sportscult.org", indexer=build_sportscult_indexer())
            logger.info("当前宿主未内置 Sportscult 索引器，已添加插件索引规则")
            return
        if getattr(sites_helper, "auth_level", 0) < 2:
            logger.debug("宿主尚未完成站点认证，延后校验内置 Sportscult 索引规则")
            return
        existing = sites_helper.get_indexer("sportscult.org") or {}
        if cls._is_usable_sportscult_indexer(existing):
            logger.debug("检测到可用的内置或现有 Sportscult 索引规则，优先复用")
            return
        sites_helper.add_indexer(domain="sportscult.org", indexer=build_sportscult_indexer())
        logger.info("宿主内置 Sportscult 索引规则不可用，已回退使用插件索引规则")

    def _resolve_sportscult_site_id(self) -> Optional[int]:
        """
        惰性解析并缓存当前激活的 Sportscult 站点 ID。

        当宿主尚未通过站点认证（auth_level < 2）时不查询站点列表，避免触发未认证错误日志。

        :return: 已启用的 Sportscult 站点 ID；未启用或未认证时返回 None
        """
        sites_helper = SitesHelper()
        if getattr(sites_helper, "auth_level", 0) < 2:
            return None
        for indexer in sites_helper.get_indexers() or []:
            if self._is_sportscult_indexer_dict(indexer) and indexer.get("is_active"):
                site_id = indexer.get("id")
                if site_id:
                    self._sportscult_site_id = site_id
                    return site_id
        return None

    @classmethod
    def get_sportscult_indexer(cls) -> int | None:
        """
        获取已启用的 Sportscult 站点索引 ID。

        按域名优先、站点名大小写不敏感匹配，兼容宿主内置名称 SportsCult 及用户自定义站点名。

        :return: 站点 ID；未找到或未启用时返回 None
        """
        for indexer in SitesHelper().get_indexers() or []:
            if cls._is_sportscult_indexer_dict(indexer):
                # 检查站点索引开关
                if indexer.get("is_active"):
                    sportscult_indexer_id: int = indexer.get("id")
                    return sportscult_indexer_id
                logger.error("Sportscult 站点未启用，请检查站点设置")
                return None

        # 遍历所有站点没有找到，返回 None
        logger.error("Sportscult 站点未正确添加，请检查站点设置")
        return None

    @staticmethod
    def _split_filter_patterns(raw: Optional[str]) -> List[str]:
        """
        把逗号或换行分隔的过滤规则拆分为非空正则列表，避免空规则误匹配。

        :param raw: 原始过滤规则配置文本
        :return: 去空白后的非空规则字符串列表
        """
        if not raw:
            return []
        return [item.strip() for item in re.split(r"[,\n]+", str(raw)) if item.strip()]

    @staticmethod
    def _matches_any_pattern(patterns: List[str], text: str) -> bool:
        """
        按不区分大小写的正则依次匹配文本，遇到非法正则时记录告警并跳过。

        :param patterns: 过滤规则正则列表
        :param text: 待匹配文本
        :return: 命中任意合法规则时返回 True
        """
        for pattern in patterns:
            try:
                if re.search(pattern, text, re.IGNORECASE):
                    return True
            except re.error as err:
                logger.warning(f"过滤正则表达式无效（{pattern}）：{err}，已跳过该规则")
        return False

    @staticmethod
    def _parse_pix(resource_pix: Optional[str]) -> int:
        """
        将分辨率标记解析为整型垂直像素值，无法解析时返回 0。

        :param resource_pix: 如 ``4k``、``1080p``、``FHD`` 等清晰度字符串
        :return: 垂直像素整数，未识别时返回 0
        """
        if not resource_pix:
            return 0
        token = str(resource_pix).strip().lower()
        aliases = {
            "4k": 2160,
            "2160p": 2160,
            "uhd": 2160,
            "2k": 1440,
            "1440p": 1440,
            "fhd": 1080,
            "1080p": 1080,
            "1080i": 1080,
            "hd": 720,
            "720p": 720,
            "sd": 480,
            "480p": 480,
        }
        if token in aliases:
            return aliases[token]
        matched = re.match(r"^(\d{3,4})[pi]?$", token)
        return int(matched.group(1)) if matched else 0

    @staticmethod
    def _format_round_display(cn_name: Optional[str]) -> str:
        """
        从完整的中文比赛名中安全提取“赛季 - 轮次”展示文本。

        :param cn_name: 形如 ``赛季 - 轮次 - 对阵`` 的中文比赛名
        :return: ``赛季 - 轮次``，格式不足两段时回退原文本
        """
        text = str(cn_name or "").strip()
        if not text:
            return ""
        parts = text.split(" - ")
        if len(parts) >= 2:
            return f"{parts[0]} - {parts[1]}"
        return text

    @classmethod
    def _extract_matchup_pair(cls, subtitle: Optional[str]) -> Optional[frozenset]:
        """
        把 ``主队 vs 客队`` 文本归一化为无序队名集合，用于同轮多场比赛消歧。

        :param subtitle: 对阵副标题文本
        :return: 包含归一化主客队名的 frozenset；缺失对阵时返回 None
        """
        if not subtitle or " vs " not in str(subtitle).lower():
            return None
        parts = re.split(r"\s+vs\s+", str(subtitle), maxsplit=1, flags=re.IGNORECASE)
        if len(parts) != 2:
            return None
        cleaned_sides = []
        for raw_side in parts:
            tokens = cls.normalize_team_name(raw_side).split()
            while tokens and tokens[-1] in _MATCHUP_TAIL_NOISE:
                tokens.pop()
            if not tokens:
                return None
            cleaned_sides.append(" ".join(tokens))
        return frozenset(cleaned_sides)

    @classmethod
    def _canonical_team_key(cls, team_name: str) -> str:
        """
        提取球队名的核心比对键，忽略常见的 ``FC``、``CF``、``Real`` 等俱乐部前后缀词。

        :param team_name: 球队名称文本
        :return: 归一化后的核心比对字符串
        """
        tokens = cls.normalize_team_name(team_name).split()
        while tokens and tokens[-1] in _MATCHUP_TAIL_NOISE:
            tokens.pop()
        core = [token for token in tokens if token not in _TEAM_NAME_AFFIXES]
        return " ".join(core or tokens)

    @classmethod
    def _matchup_pairs_equal(cls, pair_a: Optional[frozenset], pair_b: Optional[frozenset]) -> bool:
        """
        判断两组对阵集合是否指向同一组对阵双方（如 ``Zaragoza`` 与 ``Real Zaragoza``）。

        :param pair_a: 对阵集合 A
        :param pair_b: 对阵集合 B
        :return: 双方核心队名集合等价时返回 True
        """
        if pair_a is None or pair_b is None:
            return False
        if pair_a == pair_b:
            return True
        return {cls._canonical_team_key(t) for t in pair_a} == {cls._canonical_team_key(t) for t in pair_b}

    def _get_competition_offline_info(self, competition_title: str) -> dict:
        """
        按赛事中文名查询离线赛制配置。

        :param competition_title: 赛事中文名称
        :return: 离线配置字典，未配置时返回空字典
        """
        if not competition_title:
            return {}
        for competition_parse in self._competitions_parses:
            if competition_parse.get("title") == competition_title:
                offline_info = competition_parse.get("offline_info")
                return offline_info if isinstance(offline_info, dict) else {}
        return {}

    @staticmethod
    def _get_multi_leg_episodes(offline_info: Optional[dict]) -> set[int]:
        """
        计算离线杯赛中存在主客场双回合的集数编号集合（仅包含半决赛及以上双回合轮次）。

        :param offline_info: 赛事离线配置字典
        :return: 需要区分首/次回合的集数集合
        """
        if not isinstance(offline_info, dict) or not offline_info:
            return set()
        single_start = int(offline_info.get("knockout_single") or 0)
        double_start = int(offline_info.get("knockout_double") or 0)
        if single_start <= 0 or double_start < 4 or double_start > single_start:
            return set()
        episodes: set[int] = set()
        team_count = double_start
        while team_count >= 4:
            ep = int(math.log2(single_start / double_start)) + 1 + int(math.log2(double_start / team_count)) * 2
            episodes.add(ep)
            episodes.add(ep + 1)
            team_count //= 2
        return episodes

    def _is_season_allowed(
        self,
        season: Optional[int],
        match_date: Optional[tuple] = None,
        today: Optional[datetime.date] = None,
    ) -> bool:
        """
        判断比赛所属赛季是否落在 ``recent_seasons``（最近 1/2/3 个赛季）范围内。

        选择最近 1 个赛季时，在 7 月跨赛季初期按 ``_SEASON_ROLLOVER_GRACE_DAYS``
        为刚结束的上一赛季保留 30 天宽限；选择 2 或 3 个赛季时直接放行对应最近几个赛季。

        :param season: 识别到的赛季起始年份
        :param match_date: 可选完整比赛日期 ``(年, 月, 日)``
        :param today: 可选参考当天日期
        :return: 允许进入下载候选流程时返回 True
        """
        if season is None:
            return True
        recent_seasons = getattr(self, "_recent_seasons", 1)
        if recent_seasons not in (1, 2, 3):
            recent_seasons = 1
        ref_date = today or self._today()
        current_season = self._get_current_season(ref_date)
        min_season = current_season - (recent_seasons - 1)
        if season >= min_season:
            return True
        if recent_seasons == 1 and season == current_season - 1 and match_date is not None:
            grace_days = getattr(self, "_SEASON_ROLLOVER_GRACE_DAYS", 30)
            try:
                days_ago = (ref_date - datetime.date(*match_date)).days
                return 0 <= days_ago <= grace_days
            except (TypeError, ValueError):
                return False
        return False

    def _is_match_in_history(
        self,
        history: List[dict],
        metainfo: MetaBase,
        match_date: Optional[tuple] = None,
        multi_leg_episodes: Optional[set[int]] = None,
    ) -> bool:
        """
        检查同一场对阵的比赛是否已存在于插件下载历史记录中，并允许无轮次记录升级到明确轮次。

        :param history: 历史下载记录列表
        :param metainfo: 待校验的比赛元数据
        :param match_date: 当前种子解析出的比赛日期
        :param multi_leg_episodes: 离线杯赛的双回合集数集合
        :return: 应当跳过本次下载时返回 True
        """
        wanted_comp = getattr(metainfo, "title", None)
        wanted_season = getattr(metainfo, "begin_season", None)
        wanted_begin_ep = getattr(metainfo, "begin_episode", None)
        if wanted_begin_ep is not None:
            wanted_ep = wanted_begin_ep
        else:
            episode_list = getattr(metainfo, "episode_list", None) or []
            wanted_ep = episode_list[0] if episode_list else 0
        wanted_pair = self._extract_matchup_pair(getattr(metainfo, "subtitle", None))
        if not history or not wanted_comp or not wanted_season or wanted_pair is None:
            return False

        multi_legs = multi_leg_episodes or set()
        for item in history:
            if item.get("competition_name") != wanted_comp:
                continue
            round_match = re.search(r"S(\d+)\s*E(\d+)", str(item.get("roundinfo") or ""), re.IGNORECASE)
            if not round_match:
                continue
            item_season = int(round_match.group(1))
            item_ep = int(round_match.group(2))
            if item_season != wanted_season:
                continue
            item_pair = self._extract_matchup_pair(item.get("matchmake"))
            if not self._matchup_pairs_equal(item_pair, wanted_pair):
                continue

            if wanted_ep > 0 and item_ep > 0:
                if item_ep == wanted_ep:
                    return True
            elif wanted_ep == 0:
                item_date = self._parse_iso_date(item.get("match_date")) or self.extract_date(
                    str(item.get("torrent_title") or "")
                )
                if match_date is not None and item_date is not None:
                    if self._dates_within_days(match_date, item_date, 1):
                        return True
                elif item_ep == 0 or item_ep not in multi_legs:
                    return True
            # 若历史里仅有 E00 而新种子已明确识别具体轮次（wanted_ep > 0），放行一次由后续入库查重兜底
        return False

    @classmethod
    def is_match_in_vault(
        cls,
        exist_matches: Dict[str, Dict[int, list]] = None,
        gotten_match_metainfo: MetaVideo = None,
        allow_unknown_episode: bool = False,
        multi_leg_episodes: Optional[set[int]] = None,
    ) -> bool:
        """
        判断目标比赛是否已在本地媒体库中入库，支持同轮不同对阵与离线单回合去重精确区分。

        :param exist_matches: 已入库比赛索引映射
        :param gotten_match_metainfo: 待查重的比赛元数据
        :param allow_unknown_episode: 未识别轮次时是否允许按同赛季同对阵匹配已入库单回合比赛
        :param multi_leg_episodes: 双回合集数集合（避免首回合入库误跳过次回合）
        :return: 已入库返回 True，否则返回 False
        """
        logger.debug("开始判断该场比赛是否已入库")
        if not exist_matches or not gotten_match_metainfo:
            return False
        exist_seasons = exist_matches.get(gotten_match_metainfo.title)
        if not exist_seasons:
            return False
        exist_episodes = exist_seasons.get(gotten_match_metainfo.begin_season)
        if not exist_episodes:
            return False
        wanted_pair = cls._extract_matchup_pair(getattr(gotten_match_metainfo, "subtitle", None))
        if getattr(gotten_match_metainfo, "begin_episode", None) == 0 and not getattr(
            gotten_match_metainfo, "end_episode", None
        ):
            wanted_episodes = []
        else:
            raw_episodes = (
                gotten_match_metainfo.episode_list
                or ([gotten_match_metainfo.begin_episode] if gotten_match_metainfo.begin_episode else [])
            )
            wanted_episodes = [ep for ep in raw_episodes if ep]
        if not wanted_episodes:
            if allow_unknown_episode and wanted_pair is not None:
                multi_legs = multi_leg_episodes or set()
                for item in exist_episodes:
                    if isinstance(item, tuple) and len(item) == 2:
                        saved_ep, saved_pair = item
                        if (
                            saved_ep
                            and saved_ep not in multi_legs
                            and saved_pair is not None
                            and cls._matchup_pairs_equal(saved_pair, wanted_pair)
                        ):
                            return True
            return False
        for ep in wanted_episodes:
            matched_ep = False
            for item in exist_episodes:
                if isinstance(item, tuple) and len(item) == 2:
                    saved_ep, saved_pair = item
                    if saved_ep == ep and (
                        wanted_pair is None or cls._matchup_pairs_equal(saved_pair, wanted_pair)
                    ):
                        matched_ep = True
                        break
                elif item == ep:
                    matched_ep = True
                    break
            if not matched_ep:
                return False
        return True

    @classmethod
    def add_match_to_vault(
        cls,
        exist_matches: Dict[str, Dict[int, list]] = None,
        gotten_match_metainfo: MetaVideo = None,
    ) -> bool:
        """
        把比赛元数据写入已入库索引映射并去重。

        :param exist_matches: 已入库比赛索引映射
        :param gotten_match_metainfo: 待写入的比赛元数据
        :return: 写入成功返回 True，入参缺失时返回 False
        """
        logger.debug("开始添加已整理比赛到已入库列表中")
        if exist_matches is None or not gotten_match_metainfo or not gotten_match_metainfo.title:
            return False
        season = gotten_match_metainfo.begin_season or 1
        episodes = exist_matches.setdefault(gotten_match_metainfo.title, {}).setdefault(season, [])
        pair = cls._extract_matchup_pair(getattr(gotten_match_metainfo, "subtitle", None))
        target_episodes = (
            gotten_match_metainfo.episode_list
            or ([gotten_match_metainfo.begin_episode] if gotten_match_metainfo.begin_episode else [])
        )
        for ep in target_episodes:
            entry = (ep, pair) if pair is not None else ep
            if entry not in episodes:
                episodes.append(entry)
        return True

    @classmethod
    def find_best(
        cls,
        force_en: bool = False,
        lowest_pix: int = 0,
        matchesinfo: list[Matchinfo] = None,
        new_matchinfo: Matchinfo = None,
    ):
        """
        判断传入的种子是否比已选同场比赛种子优先级更高，并原地更新候选列表。

        :param force_en: 是否仅保留英语解说版本
        :param lowest_pix: 最低清晰度要求
        :param matchesinfo: 已选候选比赛列表（原地更新）
        :param new_matchinfo: 新候选比赛信息
        """
        if force_en and new_matchinfo.language != "en":
            # 语言不满足约束条件，直接退出
            logger.info(f"不满足约束条件（非英语解说：{new_matchinfo.language}），跳过：{new_matchinfo.torrentinfo.title}")
            return
        if lowest_pix and new_matchinfo.pix and new_matchinfo.pix < lowest_pix:
            # 清晰度低于最低要求时退出；pix 为 0 表示标题里没有清晰度信息，不参与该约束
            logger.info(f"不满足约束条件（清晰度 {new_matchinfo.pix}p 低于 {lowest_pix}p），跳过：{new_matchinfo.torrentinfo.title}")
            return

        new_season = getattr(new_matchinfo.metainfo, "begin_season", None)
        new_begin_ep = getattr(new_matchinfo.metainfo, "begin_episode", None)
        if new_begin_ep is not None:
            new_ep = new_begin_ep
        else:
            new_ep_list = getattr(new_matchinfo.metainfo, "episode_list", None) or []
            new_ep = new_ep_list[0] if new_ep_list else 0
        new_pair = cls._extract_matchup_pair(getattr(new_matchinfo.metainfo, "subtitle", None))
        # 判断之前是否已搜索到同一场比赛的种子
        for i, old_matchinfo in enumerate(matchesinfo):
            if new_matchinfo.metainfo.title != old_matchinfo.metainfo.title:
                # 如果赛事不匹配，直接跳过
                continue
            old_season = getattr(old_matchinfo.metainfo, "begin_season", None)
            if new_season != old_season:
                continue
            old_pair = cls._extract_matchup_pair(getattr(old_matchinfo.metainfo, "subtitle", None))
            if new_pair is not None and old_pair is not None and not cls._matchup_pairs_equal(new_pair, old_pair):
                # 同一赛事同一轮次下的不同对阵比赛独立保留，互不顶替
                continue
            old_begin_ep = getattr(old_matchinfo.metainfo, "begin_episode", None)
            if old_begin_ep is not None:
                old_ep = old_begin_ep
            else:
                old_ep_list = getattr(old_matchinfo.metainfo, "episode_list", None) or []
                old_ep = old_ep_list[0] if old_ep_list else 0
            if new_ep > 0 and old_ep > 0:
                if new_ep != old_ep:
                    continue
            else:
                if new_pair is None or old_pair is None:
                    if new_ep != old_ep:
                        continue
                elif new_matchinfo.match_date and old_matchinfo.match_date:
                    if not cls._dates_within_days(new_matchinfo.match_date, old_matchinfo.match_date, 1):
                        continue

            if new_ep > 0 and old_ep == 0:
                matchesinfo[i] = new_matchinfo
                logger.info(
                    f"新种子 ({new_matchinfo.torrentinfo.title}) 已成功识别具体轮次，"
                    f"替换未识别轮次的候选种子 ({old_matchinfo.torrentinfo.title})"
                )
                return
            if new_ep == 0 and old_ep > 0:
                logger.info(
                    f"新种子 ({new_matchinfo.torrentinfo.title}) 未识别到轮次，"
                    f"保留已识别轮次的候选种子 ({old_matchinfo.torrentinfo.title})"
                )
                return

            if new_matchinfo.language == "en" and old_matchinfo.language != "en":
                matchesinfo[i] = new_matchinfo
                logger.info(
                    f"新种子 ({new_matchinfo.torrentinfo.title}) 的解说语言为英语，而之前搜索到的种子 ({old_matchinfo.torrentinfo.title}) 不是，替换")
                return
            elif new_matchinfo.pix > old_matchinfo.pix:
                matchesinfo[i] = new_matchinfo
                logger.info(
                    f"新种子 ({new_matchinfo.torrentinfo.title})的清晰度高于之前搜索到的种子 ({old_matchinfo.torrentinfo.title}) ，替换")
                return
            elif new_matchinfo.pix == old_matchinfo.pix \
                    and (new_matchinfo.torrentinfo.seeders or 0) > (old_matchinfo.torrentinfo.seeders or 0):
                matchesinfo[i] = new_matchinfo
                logger.info(
                    f"新种子 ({new_matchinfo.torrentinfo.title}) 与之前搜索到的种子清晰度相同但做种数更多，替换")
                return
            else:
                logger.info(
                    f"新种子 ({new_matchinfo.torrentinfo.title}) 不如之前搜索到的种子 ({old_matchinfo.torrentinfo.title}) ，不替换")
                return

        # 如果已有种子列表中没有该场比赛，则添加之
        matchesinfo.append(new_matchinfo)
        return

    def _download(self, torrent: TorrentInfo, is_paused: bool,
                   metainfo: MetaBase = None) -> tuple[bool, Optional[str]]:
        """
        添加下载任务
        torrent: TorrentInfo 要添加下载的种子的信息
        is_paused: bool 是否以暂停状态添加种子
        match_title: MetaBase 识别后的比赛元数据
        """
        if not torrent.enclosure:
            logger.error(f"获取下载链接失败：{torrent.title}")
            return False, None

        # 保存地址
        download_dir = self._save_path or None
        # 获取下载链接
        torrent_content = torrent.enclosure
        # proxies
        proxies = settings.PROXY if torrent.site_proxy else None
        # cookie
        cookies = torrent.site_cookie
        if torrent_content.startswith("["):
            torrent_content = self._get_redict_url(url=torrent_content,
                                                    proxies=proxies,
                                                    ua=torrent.site_ua,
                                                    cookie=cookies)
            # 目前馒头请求实际种子时，不能传入Cookie
            cookies = None
        if not torrent_content:
            logger.error(f"获取下载链接失败：{torrent.title}")
            return False, None

        # TODO: 支持多下载器
        downloader = self._downloader
        if not downloader:
            return False, None

        downloader_helper = DownloaderHelper()
        if downloader_helper.is_downloader("qbittorrent", service=self._service_info):
            # 生成随机Tag
            random_tag = StringUtils.generate_random_str(10)
            # 如果开启代理下载以及种子地址不是磁力地址，则请求种子到内存再传入下载器
            if not torrent_content.startswith("magnet"):
                response = RequestUtils(cookies=cookies,
                                        proxies=proxies,
                                        ua=torrent.site_ua).get_res(url=torrent_content)
                if response and response.ok:
                    torrent_content = response.content
                else:
                    logger.warning("尝试通过 MP 下载种子失败，继续尝试传递种子地址到下载器进行下载")
            if torrent_content:
                existed_torrents = downloader.get_torrents(tags=["AutoSports"])
                # 判断是否已添加该任务
                if existed_torrents:
                    for torrent_data in existed_torrents[0]:
                        torrent_name = torrent_data.get("name")
                        if torrent.title in torrent_name:
                            torrent_hash = torrent_data.get("hash")
                            return True, torrent_hash
                        else:
                            # 尝试从缓存中找替代名
                            cached_name = self.process_data(torrent_name)
                            if cached_name and metainfo.title + ' - ' + metainfo.cn_name == cached_name:
                                torrent_hash = torrent_data.get("hash")
                                return True, torrent_hash

                state = downloader.add_torrent(content=torrent_content,
                                           download_dir=download_dir,
                                           is_paused=is_paused,  # 调试用
                                           cookie=cookies,
                                           category=self._category,
                                           tag=self._tags + ["AutoSports"] + [random_tag], )

                if not state:
                    return False, None
                else:
                    # 获取种子Hash
                    torrent_hash = downloader.get_torrent_id_by_tag(tags=random_tag)
                    if not torrent_hash:
                        logger.error(f"{self._downloaders} 获取种子 Hash 失败")
                        return False, None
                    downloader.remove_torrents_tag([torrent_hash], random_tag)
                    # 关联种子名和文件名并储存到缓存中
                    torrent_files = downloader.get_files(torrent_hash)
                    if torrent_files and len(torrent_files) == 1:
                        # 单文件，直接存储种子名-文件名映射关系到缓存中
                        file_name_str = torrent_files[0].get("name")
                        if file_name_str:
                            file_name = file_name_str.split('/')[-1]
                            self.process_data(file_name, metainfo.title + ' - ' + metainfo.cn_name)
                            logger.debug(f"在缓存中成功建立映射关系：{file_name} -> {metainfo.title + ' - ' + metainfo.cn_name}")
                    if is_paused:
                        logger.info("根据设置，添加下载任务后即刻暂停")
                    else:
                        logger.info("根据设置，添加下载任务后即刻开始")
                    return False, torrent_hash
            return False, None

        elif downloader_helper.is_downloader("transmission", service=self._service_info):
            # 如果开启代理下载以及种子地址不是磁力地址，则请求种子到内存再传入下载器
            # 生成随机Tag
            random_tag = StringUtils.generate_random_str(10)

            if not torrent_content.startswith("magnet"):
                response = RequestUtils(cookies=cookies,
                                        proxies=proxies,
                                        ua=torrent.site_ua).get_res(url=torrent_content)
                if response and response.ok:
                    torrent_content = response.content
                else:
                    logger.error("尝试通过 MP 下载种子失败，继续尝试传递种子地址到下载器进行下载")
            if torrent_content:
                existed_torrents = downloader.get_torrents(tags=["AutoSports"])
                # 判断是否已添加该任务
                if existed_torrents:
                    for torrent_data in existed_torrents[0]:
                        torrent_name = torrent_data.get("name")
                        if torrent.title in torrent_name:
                            torrent_hash = torrent_data.get("hash")
                            return True, torrent_hash

                state = downloader.add_torrent(content=torrent_content,
                                               download_dir=download_dir,
                                               is_paused=is_paused,  # 调试用
                                               cookie=cookies,
                                               labels=self._tags + ["AutoSports"] + [random_tag],)

                if not state:
                    return False, None
                else:
                    # 获取种子Hash
                    torrent_hash = downloader.get_torrent_id_by_tag(tags=random_tag)
                    if not torrent_hash:
                        logger.error(f"{self._downloaders} 获取种子 Hash 失败")
                        return False, None
                    downloader.remove_torrents_tag([torrent_hash], random_tag)
                    if is_paused:
                        logger.info("根据设置，添加下载任务后暂停")
                    else:
                        logger.info("根据设置，添加下载任务后开始")
                    return False, torrent_hash
            return False, None
        return False, None

    def _log_and_notify_error(self, message):
        """
        记录错误日志并发送系统通知
        """
        logger.error(message)
        self.systemmessage.put(message, title="AutoSports")

    def _log_site_search_hint(self):
        """
        站点搜索为空时输出可操作提示，用于区分“站点访问失败”和“确实没有结果”。
        """
        try:
            indexer = SitesHelper().get_indexer("sportscult.org") or {}
        except Exception as err:
            logger.debug(f"读取 Sportscult 站点配置失败：{str(err)}")
            return
        if not indexer:
            logger.warning("未读取到 Sportscult 站点配置，请检查站点是否已正确添加")
            return
        proxy_enabled = bool(indexer.get("proxy"))
        logger.warning(
            f"Sportscult 站点当前配置：使用代理={proxy_enabled}，超时={indexer.get('timeout')} 秒；"
            f"若请求耗时接近超时时间仍返回 0 条，说明站点直连不通而不是关键词没有结果，"
            f"请在 设置 - 站点 中为 Sportscult 打开“使用代理”后重试")

    @staticmethod
    def _get_redict_url(url: str, proxies: str = None, ua: str = None, cookie: str = None) -> Optional[str]:
        """
        获取下载链接， url格式：[base64]url
        """
        # 获取[]中的内容
        m = re.search(r"\[(.*)](.*)", url)
        if m:
            # 参数
            base64_str = m.group(1)
            # URL
            url = m.group(2)
            if not base64_str:
                return url
            # 解码参数
            req_str = base64.b64decode(base64_str.encode('utf-8')).decode('utf-8')
            req_params: Dict[str, dict] = json.loads(req_str)
            # 是否使用cookie
            if not req_params.get('cookie'):
                cookie = None
            # 请求头
            if req_params.get('header'):
                headers = req_params.get('header')
            else:
                headers = None
            if req_params.get('method') == 'get':
                # GET请求
                res = RequestUtils(
                    ua=ua,
                    proxies=proxies,
                    cookies=cookie,
                    headers=headers
                ).get_res(url, params=req_params.get('params'))
            else:
                # POST请求
                res = RequestUtils(
                    ua=ua,
                    proxies=proxies,
                    cookies=cookie,
                    headers=headers
                ).post_res(url, params=req_params.get('params'))
            if not res:
                return None
            if not req_params.get('result'):
                return res.text
            else:
                data = res.json()
                for key in str(req_params.get('result')).split("."):
                    data = data.get(key)
                    if not data:
                        return None
                logger.debug(f"获取到下载地址：{data}")
                return data
        return None
