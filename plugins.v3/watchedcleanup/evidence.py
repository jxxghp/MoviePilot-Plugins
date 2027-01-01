"""从 MP 订阅、整理记录和选定用户的 Plex 分集建立一对一证据。"""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .storage import Blocked, absolute, hard_link_sources, translate


class PlexShowMissing(Blocked):
    """Plex 对剧名与来源 ID 都没有返回剧集。"""


def digest(values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def activity(sub):
    return getattr(sub, "activity_key", getattr(sub, "date", None))


def completed(sub):
    return getattr(sub, "state", None) == "completed"


def selection(sub):
    """绑定活动身份，防止整数 ID 重用或用户换季后继承删除权限。"""
    values = [
        sub.id,
        activity(sub),
        str(sub.media_source),
        sub.media_id,
        sub.season,
        sub.episode_group,
        getattr(sub, "owner_identity", None),
        sub.username,
    ]
    return digest(["completed", sub.date, *values] if completed(sub) else values)


def eligible(sub):
    return bool(
        sub
        and sub.state in ("R", "completed")
        and sub.type == "电视剧"
        and (sub.date if completed(sub) else activity(sub))
        and sub.media_source
        and sub.media_id
        and (sub.season or 0) > 0
        and not sub.best_version
        and not getattr(sub, "best_version_full", False)
        and (sub.start_episode or 1) >= 1
    )


def automatically_managed(sub, config):
    """Only include eligible active subscriptions created after the user opted in."""
    if config.get("auto_manage_new") is not True or completed(sub):
        return False
    try:
        # MoviePilot stores both creation and activation as local timestamps.
        return datetime.fromisoformat(sub.date) > datetime.fromisoformat(config["auto_manage_since"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def snapshot(sub):
    return digest(
        [
            selection(sub),
            sub.start_episode or 1,
            sub.total_episode,
            sub.state,
            sub.best_version,
            sub.save_path,
            sub.name,
            sub.year,
            sub.manual_total_episode,
        ]
    )


@dataclass(frozen=True)
class Record:
    rid: int
    src: str
    local_source: bool
    dest: str
    first: int
    last: int
    downloader: str = ""
    download_hash: str = ""
    organized_at: str = ""


def record_for(sub, row):
    if (
        not row
        or not row.status
        or row.type != sub.type
        or row.dest_storage != "local"
        or str(row.media_source) != str(sub.media_source)
        or str(row.media_id) != str(sub.media_id)
        or (row.episode_group or "") != (sub.episode_group or "")
        or not row.src
        or not row.dest
    ):
        return None
    season = re.fullmatch(r"S(\d+)", row.seasons or "")
    match = re.fullmatch(r"E(\d+)(?:-E(\d+))?", row.episodes or "")
    if not season or int(season[1]) != sub.season or not match:
        return None
    first, last = int(match[1]), int(match[2] or match[1])
    if first < 1 or last < first or last - first > 1000:
        return None
    dest = str(absolute(row.dest))
    target = row.dest_fileitem or {}
    if (
        target.get("type", "file") != "file"
        or target.get("storage", "local") != "local"
        or (target.get("path") and str(absolute(target["path"])) != dest)
    ):
        return None
    return Record(
        row.id,
        row.src,
        row.src_storage in (None, "", "local"),
        dest,
        first,
        last,
        row.downloader or "",
        (row.download_hash or "").lower(),
        str(getattr(row, "date", None) or ""),
    )


def current_record(records):
    """同一文件有多条整理记录时，只采用可用硬链接证据确认的当前版本。"""
    if len(records) == 1:
        return records[0]
    if not records:
        raise Blocked("找不到对应的 MP 整理记录")
    if len({(record.dest, record.first, record.last) for record in records}) != 1:
        raise Blocked("同一库文件的整理记录季集范围冲突")
    sources = hard_link_sources(records[0].dest, {record.src for record in records if record.local_source})
    matching = [record for record in records if record.local_source and record.src in sources]
    if len(matching) != 1:
        raise Blocked("同一库文件有多条整理记录，无法确认唯一的当前硬链接来源")
    return matching[0]


def choose_user(base, name):
    """用户切换失败时不能把当前连接账号当作替代用户。"""
    if not name:
        return base, None
    account = base.myPlexAccount()

    def matches(user):
        return name.casefold() in {
            str(value).casefold() for value in (user.id, user.username, getattr(user, "title", None)) if value
        }

    users = [u for u in [account, *account.users()] if matches(u)]
    if len(users) != 1:
        raise Blocked("指定的 Plex 用户不存在或不唯一")
    if users[0] is account:
        return base, account
    # PlexAPI 在共享令牌为空时可能使用默认配置，必须验证切换结果。
    token = users[0].get_token(base.machineIdentifier)
    if not token or token == base._token:
        raise Blocked("无法取得指定 Plex 用户的授权")
    client = base.switchUser(users[0])
    if client.machineIdentifier != base.machineIdentifier or client._token != token:
        raise Blocked("Plex 用户身份校验失败")
    return client, users[0]


def provider(sub):
    source = str(sub.media_source)
    return {"themoviedb": "tmdb"}.get(source, source) + "://" + str(sub.media_id)


def show_matches(show, sub):
    return show.type == "show" and provider(sub) in {g.id for g in show.guids or []}


class PlexEvidence:
    """只读查询选定用户。用 MP 连接账号检查全服会话、刷新指定目录。"""

    def __init__(self, base, name, rules):
        if not base or not base.machineIdentifier:
            raise Blocked("Plex 连接不可用")
        self.base = base
        self.client, self.account = choose_user(base, name)
        self.rules = rules
        self.identity = digest([base.machineIdentifier, name, self.client._token])

    def playing(self):
        sessions = self.base.sessions()
        if sessions is None:
            raise Blocked("无法确认 Plex 活动会话")
        return {str(item.ratingKey) for item in sessions}

    def find_shows(self, sub):
        library = self.client.library
        shows = library.search(title=sub.name, libtype="show", includeGuids=1)
        matches = [s for s in shows if show_matches(s, sub)]
        if not matches:
            identified = library.search(guid=provider(sub), libtype="show", includeGuids=1)
            if not shows and not identified:
                raise PlexShowMissing("Plex 当前媒体库没有这部剧")
            matches = [s for s in identified if show_matches(s, sub)]
        if not matches:
            raise Blocked("Plex 中未找到唯一匹配的剧集来源 ID")
        return {int(show.ratingKey): show for show in matches}.values()

    def find_show(self, sub):
        shows = self.find_shows(sub)
        if len(shows) != 1:
            raise Blocked("Plex 中存在多个同来源剧集，无法唯一关联缺失分集的历史")
        return next(iter(shows))

    def _episode(self, item, playing):
        paths = [part.file for part in item.iterParts()]
        ok = item.type == "episode" and item.isPlayed is True and str(item.ratingKey) not in playing
        return {
            "id": int(item.ratingKey),
            "parent": int(item.grandparentRatingKey),
            "season": item.parentIndex,
            "episode": item.index,
            "watched": ok,
            "path": paths[0] if len(paths) == 1 else "",
            "section": item.librarySectionID,
        }

    def season(self, sub):
        playing = self.playing()
        entries = defaultdict(list)
        owners = defaultdict(set)
        for show in self.find_shows(sub):
            for item in show.episodes():
                if not item.index:
                    continue
                for part in item.iterParts():
                    if part.file:
                        owners[translate(part.file, self.rules)].add((item.parentIndex, item.index))
                if item.parentIndex == sub.season:
                    entry = self._episode(item, playing)
                    entry["playing"] = str(item.ratingKey) in playing
                    if entry["parent"] != int(show.ratingKey):
                        raise Blocked("Plex 分集指向其他剧集")
                    entries[item.index].append(entry)
        return entries, owners

    def watched_history(self, sub, record):
        """仅为已缺失的库条目确认同账号、同库、同季集的 Plex 观看历史。"""
        try:
            since = int(datetime.fromisoformat(record.organized_at).timestamp())
        except ValueError:
            raise Blocked("整理时间不明，无法关联观看历史") from None

        def names(account):
            return {
                str(value).strip().casefold()
                for key in ("name", "title", "username", "email")
                if (value := getattr(account, key, None))
            }

        identities = names(self.account if self.account is not None else self.base.myPlexAccount())
        accounts = [str(account.id) for account in self.base.systemAccounts() if names(account) & identities]
        if len(accounts) != 1 or not accounts[0].isdigit():
            raise Blocked("无法确认 Plex 观看历史属于当前账号")
        account = accounts[0]
        show = self.find_show(sub)
        section_id = str(show.librarySectionID)
        if not section_id.isdigit():
            raise Blocked("Plex 媒体库编号缺失，无法核对观看历史")
        section = self.client.library.sectionByID(int(section_id))
        same_title = [
            str(item.ratingKey)
            for item in section.search(title=show.title, libtype="show")
            if item.title == show.title
        ]
        if same_title != [str(show.ratingKey)]:
            raise Blocked("Plex 媒体库存在同名剧集，无法关联缺失分集的历史")
        sessions = self.base.sessions()
        if sessions is None:
            raise Blocked("无法确认 Plex 活动会话")
        for item in sessions:
            if (
                str(getattr(item, "librarySectionID", "")) == section_id
                and getattr(item, "grandparentTitle", None) == show.title
                and getattr(item, "parentIndex", None) == sub.season
                and getattr(item, "index", None) == record.first
            ):
                raise Blocked("Plex 仍有该集的播放会话")

        page_size = 200
        for offset in range(0, 4000, page_size):
            data = self.base.query(
                "/status/sessions/history/all",
                params={
                    "accountID": account,
                    "librarySectionID": section_id,
                    "viewedAt>": since - 1,
                    "sort": "viewedAt:desc",
                    "X-Plex-Container-Start": offset,
                    "X-Plex-Container-Size": page_size,
                },
                timeout=10,
            )
            for item in data:
                event = item.attrib
                viewed = event.get("viewedAt", "")
                if (
                    event.get("accountID") == account
                    and event.get("librarySectionID") == section_id
                    and event.get("type") == "episode"
                    and event.get("grandparentTitle") == show.title
                    and event.get("grandparentRatingKey") in (None, str(show.ratingKey))
                    and event.get("grandparentGuid") in (None, getattr(show, "guid", None))
                    and event.get("parentIndex") == str(sub.season)
                    and event.get("index") == str(record.first)
                    and viewed.isdigit()
                    and int(viewed) >= since
                    and event.get("historyKey")
                ):
                    return event["historyKey"]
            total = data.get("totalSize")
            if len(data) < page_size or (total and offset + len(data) >= int(total)):
                break
        raise Blocked("Plex 当前账号没有可核实的该集观看历史")

    def verify(self, sub, entries):
        playing = self.playing()
        show = self.client.fetchItem(entries[0]["parent"])
        if not show_matches(show, sub):
            raise Blocked("Plex 剧集身份已变化")
        for expected in entries:
            item = self.client.fetchItem(expected["id"])
            if self._episode(item, playing) != expected or not expected["watched"]:
                raise Blocked("观看状态、播放会话或 Plex 文件已变化")

    def verify_watch(self, sub, watch, *, first=None, last=None, episode_ids=()):
        """使用同季的已看进度作为证据，播放中的任何版本仍受保护。"""
        sessions = self.base.sessions()
        if sessions is None:
            raise Blocked("无法确认 Plex 活动会话")
        show = self.client.fetchItem(watch["parent"])
        item = self.client.fetchItem(watch["id"])
        if (
            not show_matches(show, sub)
            or item.type != "episode"
            or item.parentIndex != sub.season
            or int(item.grandparentRatingKey) != watch["parent"]
            or item.index != watch["episode"]
            or item.isPlayed is not True
        ):
            raise Blocked("Plex 已看进度已改变")
        if first is not None and any(
            str(session.ratingKey) in episode_ids
            or (
                str(getattr(session, "grandparentRatingKey", "")) == str(watch["parent"])
                and getattr(session, "parentIndex", None) == sub.season
                and first <= (getattr(session, "index", None) or 0) <= last
            )
            for session in sessions
        ):
            raise Blocked("Plex 仍有该范围的播放会话")

    def refresh(self, folders):
        for section, folder in sorted(folders):
            self.base.library.sectionByID(section).update(path=folder)


def folder(entry):
    return entry["section"], str(Path(entry["path"]).parent)
