"""MoviePilot V3 接入。只读整理历史，订阅变更复用宿主事务与事件。"""

from asyncio import run_coroutine_threadsafe
from collections import defaultdict
from dataclasses import replace
from inspect import signature
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

# Rebase is a required part of the host mutation contract (MoviePilot >= 3.3.1).
# Keep the host types needed by the Chain calls narrowly scoped; no direct DB sessions.
from app.application import mediaserver
from app.application.subscription.contract import build_subscribe_meta
from app.application.subscription.mutation import SubscriptionActor, SyncSubscriptionMutationService
from app.application.subscription.priority import prepare_subscribe_progress_fields
from app.chain.media import MediaChain
from app.chain.subscribe import SubscribeChain
from app.chain.subscribe.identity import subscribe_recognize_kwargs
from app.db.oper.downloadhistory import DownloadHistoryOper
from app.db.oper.subscribe import SubscribeOper
from app.db.oper.subscribehistory import SubscribeHistoryOper
from app.db.oper.transferhistory import TransferHistoryOper
from app.runtime.loop import main_loop_registry
from app.schemas.query import (
    DownloadHistoryFilter,
    QueryPageRequest,
    SubscriptionFilter,
    SubscriptionHistoryFilter,
    TransferHistoryFilter,
)
from app.schemas.types import MediaType, SystemConfigKey

from .evidence import PlexEvidence, current_record, eligible, record_for, snapshot
from .platform import MediaServerHelper, settings
from .storage import VIDEO, Blocked, absolute, mappings

MediaServerQueryError = getattr(mediaserver, "MediaServerQueryError", Blocked)


def media_identity(row):
    """Require the V3 source/ID pair and normalize the historical TMDB alias."""
    source, media_id = row.media_source, row.media_id
    if not source or not media_id:
        return None, None
    return ("themoviedb" if source == "tmdb" else str(source)), str(media_id)


def query_rows(oper, filters, label):
    """Read a complete host query via its paginated Oper contract; fail closed on an incomplete scan."""
    page = 1
    expected_count = None
    seen = set()
    while True:
        rows, count = oper().query(filters, QueryPageRequest(page=page, count=200))
        if expected_count is None:
            expected_count = count
        page_ids = {row.id for row in rows}
        if count != expected_count or len(page_ids) != len(rows) or page_ids & seen:
            raise Blocked(f"{label}分页期间发生变化")
        seen.update(page_ids)
        yield from rows
        if len(seen) == expected_count:
            return
        if not rows or len(seen) > expected_count:
            raise Blocked(f"{label}分页不完整")
        page += 1


class TorrentInventory:
    """一次计划或复核中下载器返回的清单和内容路径。"""

    def __init__(self):
        self.manifests = {}
        self.by_path = None


class MoviePilot:
    def __init__(self, systemconfig):
        # A manually installed copy must not fall back to a non-atomic subscription update.
        if "rebase" not in signature(SyncSubscriptionMutationService.update).parameters:
            raise Blocked("需升级至支持安全订阅事务合并的 MoviePilot V3.3.1 或以上")
        self.system = systemconfig
        self.chain = SubscribeChain()

    def choices(self):
        roots, downloads = set(), set()
        for item in self.system.get(SystemConfigKey.Directories) or []:
            if item.get("library_storage") == "local" and item.get("library_path"):
                roots.add(str(absolute(item["library_path"])))
            if item.get("storage") in ("local", None, "") and item.get("download_path"):
                downloads.add(str(absolute(item["download_path"])))
        return roots, downloads

    def directories(self, config):
        available, downloads = self.choices()
        chosen = config.get("roots")
        if not isinstance(chosen, list) or not chosen or not set(chosen) <= available:
            raise Blocked("请重新选择有效的 MP 本地媒体库目录")
        return set(chosen), downloads

    @staticmethod
    def subscriptions():
        """Return eligible active subscriptions through the host Oper."""
        return [sub for sub in SubscribeOper().list(state="R") if eligible(sub)]

    @staticmethod
    def current_seasons(season=None):
        """Include paused and other current subscriptions; archives must never take precedence."""
        return {
            (*media_identity(sub), sub.season)
            for sub in query_rows(
                SubscribeOper, SubscriptionFilter(media_types=(MediaType.TV,), season=season), "当前订阅"
            )
        }

    def managed_subscriptions(self):
        """Read completion history and verify local transfer evidence via host query contracts."""
        active = self.subscriptions()
        active_seasons = self.current_seasons()
        seen = set()
        transfers = {}
        for row in query_rows(
            SubscribeHistoryOper, SubscriptionHistoryFilter(media_types=(MediaType.TV,)), "订阅历史"
        ):
            sub = self.completed_target(row)
            if not eligible(sub):
                continue
            season = (sub.media_source, sub.media_id, sub.season)
            key = (*season, sub.episode_group or "")
            if season in active_seasons or key in seen:
                continue
            identity = season[:2]
            if identity not in transfers:
                filters = TransferHistoryFilter(
                    media_source=sub.media_source,
                    media_id=sub.media_id,
                    media_types=(MediaType.TV,),
                    status=True,
                )
                transfers[identity] = list(self.history_rows(filters))
            # Match the original discovery scope, including exact identity, season and episode group.
            # File-level evidence is revalidated by records()/check_record() before any removal.
            for transfer in transfers[identity]:
                season_text = transfer.seasons or ""
                if (
                    transfer.status
                    and transfer.dest_storage == "local"
                    and transfer.src
                    and transfer.dest
                    and transfer.episodes
                    and season_text.startswith("S")
                    and season_text[1:].isdigit()
                    and int(season_text[1:]) == sub.season
                    and media_identity(transfer) == identity
                    and (transfer.episode_group or "") == (sub.episode_group or "")
                ):
                    active.append(sub)
                    seen.add(key)
                    break
        # The Oper calls each have their own read transaction. A newly subscribed season wins.
        latest_seasons = self.current_seasons()
        return [
            sub
            for sub in active
            if sub.state != "completed" or (*media_identity(sub), sub.season) not in latest_seasons
        ]

    @staticmethod
    def completed_target(row):
        """Convert the Oper result using its public dictionary, never ORM column introspection."""
        if row is None:
            return None
        source, media_id = media_identity(row)
        data = row.to_dict()
        data.update(media_source=source, media_id=media_id, state="completed", manual_total_episode=None)
        return SimpleNamespace(**data)

    def get_completed(self, sub):
        """Re-read the selected history and reject a current subscription, regardless of state."""
        row = self.completed_target(SubscribeHistoryOper().get_by_id(sub.id))
        if (*media_identity(sub), sub.season) in self.current_seasons(sub.season):
            raise Blocked("该剧季已有在订记录")
        return row

    @staticmethod
    def plex(config):
        service = MediaServerHelper().get_service(name=config.get("server"), type_filter="plex")
        if not service:
            raise Blocked("请选择已启用的 Plex 服务器")
        return PlexEvidence(
            service.instance.get_plex(), (config.get("user") or "").strip(), mappings(config.get("mapping"))
        )

    def history_rows(self, filters):
        """Iterate complete transfer history through its public query."""
        return query_rows(TransferHistoryOper, filters, "整理记录")

    def records(self, sub):
        filters = TransferHistoryFilter(
            media_source=sub.media_source, media_id=sub.media_id, media_types=(MediaType.TV,), status=True
        )
        for row in self.history_rows(filters):
            if record := record_for(sub, row):
                yield record

    def check_record(self, sub, record):
        rows = self.history_rows(TransferHistoryFilter(dest=record.dest, status=True))
        matches = []
        for row in rows:
            match = record_for(sub, row)
            if match is None:
                raise Blocked("库文件的整理记录归属冲突")
            matches.append(match)
        current = current_record(matches)
        if not record.organized_at:
            current = replace(current, organized_at="")
        if current != record:
            raise Blocked("库文件对应的当前整理记录已改变")

    def torrent_for(self, record, downloads):
        """识别源文件所属的任务，下载区缺失种子信息时无法按单集处理。"""
        candidates = set()
        if record.downloader and record.download_hash:
            candidates.add((record.downloader, record.download_hash))
        for item in DownloadHistoryOper().get_files_by_fullpath(record.src):
            if item.state != 1:
                continue
            if not item.downloader or not item.download_hash:
                raise Blocked("下载记录缺少种子标识")
            candidates.add((item.downloader, item.download_hash.lower()))
        if len(candidates) > 1:
            raise Blocked("源文件关联多个下载任务")
        if candidates:
            (torrent,) = candidates
            if (record.downloader and record.downloader != torrent[0]) or (
                record.download_hash and record.download_hash != torrent[1]
            ):
                raise Blocked("下载记录与整理记录的种子标识不一致")
            return torrent
        if (
            record.downloader
            or record.download_hash
            or (record.local_source and any(absolute(record.src).is_relative_to(root) for root in downloads))
        ):
            raise Blocked("无法确认下载文件所属的种子")
        return None

    def verified_torrent(self, sub, record, downloads, inventories):
        """确认种子清单包含实际原件，错配的整理哈希不能把不同种子归成一包。"""

        def inventory(torrent):
            if torrent not in inventories.manifests:
                inventories.manifests[torrent] = self.torrent_videos(torrent)
            return inventories.manifests[torrent]

        torrent = self.torrent_for(record, downloads)
        if not torrent or record.src in inventory(torrent):
            return torrent
        episodes = f"E{record.first:02}"
        if record.last != record.first:
            episodes += f"-E{record.last:02}"
        rows = self.download_candidates(sub, episodes)
        candidates = {
            (row.downloader, row.download_hash.lower())
            for row in rows
            if row.downloader and row.download_hash and (row.episode_group or "") == (sub.episode_group or "")
        } - {torrent}
        if len(candidates) == 1:
            (candidate,) = candidates
            try:
                if record.src in inventory(candidate):
                    return candidate
            except (Blocked, OSError):
                # 旧下载历史可能只记录了另一个版本，继续核对下载器的当前内容路径。
                pass

        candidates = self.torrents_by_source(record.src, inventories) - {torrent}
        try:
            matching = [candidate for candidate in sorted(candidates) if record.src in inventory(candidate)]
        except Blocked as exc:
            raise Blocked(f"无法核实正确种子的完整清单（{exc}）") from None
        except OSError as exc:
            raise Blocked(f"无法核实正确种子的完整清单（错误码 {exc.errno}）") from None
        if len(matching) == 1:
            return matching[0]
        if matching:
            raise Blocked("多个当前种子的完整清单都包含整理原件，无法唯一确认")
        raise Blocked("整理记录的种子不包含当前原件，无法确认正确种子的完整清单")

    def download_candidates(self, sub, episodes):
        """Use the host's bounded download-history query, rejecting incomplete results."""
        rows, count = DownloadHistoryOper().query(
            DownloadHistoryFilter(
                media_source=sub.media_source,
                media_id=sub.media_id,
                media_types=(MediaType.TV,),
                seasons=f"S{sub.season:02}",
                episodes=episodes,
            ),
            QueryPageRequest(page=1, count=200),
        )
        if count > len(rows):
            raise Blocked("候选下载记录过多，无法唯一确认种子")
        return rows

    def torrents_by_source(self, source, inventories):
        """以宿主已映射的内容路径缩小候选，清单仍须另行核对。"""
        if inventories.by_path is None:
            by_path = defaultdict(set)
            tasks = self.chain.list_torrents(hashs=None, downloader=None, include_all_tags=True) or []
            for task in tasks:
                content = getattr(task, "content_path", None)
                if task.downloader and task.hash and content:
                    path = Path(content)
                    if path.is_absolute() and path != path.parent and ".." not in path.parts:
                        by_path[path].add((task.downloader, task.hash.lower()))
            inventories.by_path = by_path

        path = Path(source)
        return {
            candidate for parent in (path, *path.parents) for candidate in inventories.by_path.get(parent, ())
        }

    def torrent_videos(self, torrent):
        """实时读取完整的种子文件清单，包括未下载或未整理的分集。"""
        downloader, download_hash = torrent
        matches = [
            task
            for task in self.chain.list_torrents(
                hashs=[download_hash], downloader=downloader, include_all_tags=True
            )
            or []
            if task.downloader == downloader and (task.hash or "").lower() == download_hash
        ]
        if not matches:
            matches = [
                task
                for task in self.chain.list_torrents(
                    hashs=[download_hash], downloader=None, include_all_tags=True
                )
                or []
                if task.downloader and (task.hash or "").lower() == download_hash
            ]
        if not matches:
            raise Blocked(f"原下载器「{downloader}」及已启用下载器均未返回该种子任务")
        if len(matches) != 1:
            raise Blocked("找到多项相同哈希的种子任务，无法唯一核对文件清单")
        (task,) = matches
        if not task.save_path:
            raise Blocked(f"下载器「{task.downloader}」未返回该任务的保存路径")
        save_path = absolute(str(task.save_path))
        files = self.chain.torrent_files(download_hash, downloader=task.downloader)
        if not files:
            raise Blocked("无法读取完整的种子文件清单")
        extensions = VIDEO | {extension.lower() for extension in settings.RMT_MEDIAEXT}
        videos = set()
        for item in files:
            name = item.name
            path = PurePosixPath(name)
            if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in name or "\0" in name:
                raise Blocked("种子文件清单包含无效路径")
            if path.suffix.lower() in extensions:
                videos.add(str(Path(save_path, path)))
        if not videos:
            raise Blocked("种子文件清单没有可识别的视频")
        return videos

    def get(self, sid):
        return self.chain.subscription_repository.get(sid)

    def advance(self, sub, target):
        """在宿主锁定当前行后重新校验，防止覆盖人工操作或重新创建的订阅。"""

        def rebase(current):
            if (
                not eligible(current)
                or snapshot(current) != snapshot(sub)
                or target <= (current.start_episode or 1)
            ):
                return {}
            return {"start_episode": target}

        actor = self.subscription_actor(sub)
        with self.chain.sync_subscription_mutation_scope() as mutation:
            change = mutation.update(sub.id, {"start_episode": target}, actor, scene="update", rebase=rebase)
        if not change or not change.business_committed or change.snapshot.start_episode != target:
            raise Blocked("起始集未提交，请核对订阅状态和归属")

    @staticmethod
    def subscription_actor(sub):
        owner = getattr(sub, "owner_identity", None)
        fields = {"owner_identity": owner} if owner is not None else {}
        return SubscriptionActor(name=sub.username or "", is_superuser=False, **fields)

    def refresh(self, sub):
        """在宿主事件循环可用时，使用与网页版一致的媒体识别入口。"""
        loop = main_loop_registry.current
        if loop is not None and loop.is_running():
            self.refresh_from_media(sub, loop)
            return
        info = self.chain.refresh_subscribe_progress(sub, scene="watchedcleanup")
        if not info.get("updated") and info.get("reason") != "unchanged":
            messages = {
                "recognize_failed": "MP 暂时无法获取剧集元数据",
                "media_query_failed": "MP 暂时无法查询媒体库中的剧集",
                "resolve_missing_failed": "MP 暂时无法核对缺集",
            }
            raise Blocked(messages.get(info.get("reason"), "MP 暂时无法重算缺集"))

    def refresh_from_media(self, sub, loop):
        """复用 MP 的缺集判断，只向仍匹配的订阅写回缺集数。"""
        meta = build_subscribe_meta(sub)
        identity = subscribe_recognize_kwargs(sub)
        lookup = MediaChain().async_recognize_media(
            mtype=meta.type, episode_group=sub.episode_group, **identity
        )
        try:
            future = run_coroutine_threadsafe(lookup, loop)
        except RuntimeError:
            lookup.close()
            raise Blocked("MP 的媒体识别服务尚未就绪") from None
        try:
            media = future.result(timeout=45)
        except TimeoutError:
            future.cancel()
            raise Blocked("MP 获取剧集元数据超时") from None
        if (
            not media
            or media.type != meta.type
            or str(media.media_source) != str(identity["media_source"])
            or str(media.media_id) != str(identity["media_id"])
            or (media.episode_group or "") != (sub.episode_group or "")
        ):
            raise Blocked("MP 暂时无法获取匹配的剧集元数据")
        try:
            exists, missing = self.chain.resolve_subscribe_missing(subscribe=sub, meta=meta, mediainfo=media)
        except MediaServerQueryError:
            raise Blocked("MP 暂时无法查询媒体库中的剧集") from None
        if not exists and not missing:
            raise Blocked("MP 暂时无法核对缺集")
        fields = prepare_subscribe_progress_fields(subscribe=sub, no_exists=missing)
        lack = fields["lack_episode"]
        if lack == sub.lack_episode:
            return

        def rebase(current):
            if (
                not eligible(current)
                or snapshot(current) != snapshot(sub)
                or current.note != sub.note
                or current.lack_episode != sub.lack_episode
            ):
                raise Blocked("订阅或下载进度已经变化，请稍后复核")
            return {"lack_episode": lack}

        actor = self.subscription_actor(sub)
        with self.chain.sync_subscription_mutation_scope() as mutation:
            change = mutation.update(sub.id, {"lack_episode": lack}, actor, scene="progress", rebase=rebase)
        if not change or change.snapshot.lack_episode != lack:
            raise Blocked("MP 未能保存缺集数")
