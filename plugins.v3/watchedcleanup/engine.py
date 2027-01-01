"""按触发条件筛选清理范围，提交起始集并记录可恢复的逐文件操作。"""

import json
import os
import tempfile
import uuid
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .evidence import (
    PlexShowMissing,
    Record,
    automatically_managed,
    completed,
    current_record,
    digest,
    eligible,
    folder,
    selection,
    snapshot,
)
from .moviepilot import TorrentInventory
from .storage import Blocked, directory, disk_rows, inspect_file, measure, translate, volumes

PROGRESS_FAILURE = "订阅进度刷新失败 "


class PackRetained(Blocked):
    pass


def reason(error):
    if isinstance(error, Blocked):
        return str(error)
    if isinstance(error, OSError):
        return f"文件或连接不可用（错误码 {error.errno}）"
    # 上游 HTTP 异常可能含令牌或完整 URL。
    return f"操作中止（{type(error).__name__}）"


def now():
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def progress_failures(report):
    """定位待复核的订阅，旧报告只有唯一一条已提交的订阅时才可恢复。"""
    if report["preview"]:
        return []
    committed = [row for row in report["rows"] if row.get("committed")]
    pending = [(row, row["progress_error"]) for row in committed if row.get("progress_error")]
    if not pending and len(committed) == 1:
        legacy = [message for message in report["errors"] if message.startswith(PROGRESS_FAILURE)]
        if len(legacy) == 1:
            pending.append((committed[0], legacy[0]))
    return pending


def run_errors(report):
    """Collect the run and subscription diagnostics kept in the report and logs."""
    return report.get("errors", []) + [row["error"] for row in report.get("rows", []) if row.get("error")]


def execution_result(report):
    return not report.get("preview") and (
        bool(report.get("removed"))
        or any(row.get("committed") and row["old"] != row["new"] for row in report.get("rows", []))
    )


class Journal:
    """单独保存待办和历史，历史轮转不会丢弃未收尾的删除操作。"""

    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def exclusive(self):
        import fcntl

        with (self.path / "run.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Blocked("已有清理或检查任务正在运行") from exc
            yield

    def read(self, key, default):
        try:
            return json.loads((self.path / (key + ".json")).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default

    def write(self, key, value):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path, delete=False) as tmp:
            try:
                json.dump(value, tmp, ensure_ascii=False, separators=(",", ":"))
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path / (key + ".json"))
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def save_report(self, report):
        if report.get("trigger") == "manual":
            self.write("manual-result", report)
        if not execution_result(report) and not progress_failures(report):
            return
        history = [
            entry for entry in self.read("history", []) if execution_result(entry) or progress_failures(entry)
        ]
        self.write("history", [report, *history[:99]])


def remeasure(disks, key):
    for disk in disks:
        try:
            vol = measure(disk["roots"][0])
            if vol.device == disk["device"] and vol.total == disk["total"]:
                disk[key] = vol.free - disk["free"]
        except (OSError, Blocked):
            continue


def cleanup_limits(config):
    """Validate two independent limits; zero disables that condition."""
    mode = config.get("trigger_mode")
    if mode not in (None, "storage", "episodes"):
        raise Blocked("旧版清理条件无效，请重新保存阈值")
    values = []
    for key, option, default, maximum, name in (
        ("threshold", "storage", 90, 99, "存储使用率"),
        ("episode_threshold", "episodes", 20, 99999, "在库集数"),
    ):
        raw = str(config.get(key, default) if mode in (None, option) else 0)
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 5 or int(raw) > maximum:
            raise Blocked(f"{name}阈值必须为 0 至 {maximum} 的整数")
        values.append(int(raw) or None)
    return tuple(values)


def condition_report(storage_limit, episode_limit):
    if storage_limit is not None and episode_limit is not None:
        return {"mode": "either", "storage_limit": storage_limit, "episode_limit": episode_limit}
    if storage_limit is not None:
        return {"mode": "storage", "limit": storage_limit}
    if episode_limit is not None:
        return {"mode": "episodes", "limit": episode_limit}
    return {"mode": None, "limit": None}


def new_report(preview):
    return {
        "id": uuid.uuid4().hex,
        "time": now(),
        "preview": preview,
        "disks": [],
        "rows": [],
        "errors": [],
        "removed": 0,
        "bytes": 0,
        "planned": 0,
        "estimate": 0,
    }


class Cleanup:
    """订阅变更与文件删除不共享事务，用可重放清单衔接两者。"""

    def __init__(self, host, journal, config, active):
        self.host, self.journal, self.config, self.active = host, journal, config, active

    def run(self, manual=False, *, trigger="scheduled"):
        self.preview = manual or self.config.get("dry_run") is not False
        self.report = new_report(self.preview)
        self.report["trigger"] = trigger
        with self.journal.exclusive():
            try:
                self.scan(manual)
            except Exception as exc:
                self.report["errors"].append(reason(exc))
            if not self.preview:
                remeasure(self.report["disks"], "delta")
            self.journal.save_report(self.report)
        return self.report

    def scan(self, manual):
        config = self.config
        if not manual and config.get("enabled") is not True:
            raise Blocked("插件未启用")
        storage_limit, episode_limit = cleanup_limits(config) if not manual else (None, None)
        self.report["condition"] = condition_report(storage_limit, episode_limit)
        self.roots, self.downloads = self.host.directories(config)
        mounts, failed = volumes(self.roots)
        self.report["disks"] = disk_rows(mounts, storage_limit)
        self.report["errors"].extend("目录或挂载不可用 " + name for name in failed)
        self.available_mounts = mounts
        self.storage_limit = storage_limit
        pressure_mounts = (
            mounts
            if manual
            else {
                name: volume
                for name, volume in mounts.items()
                if storage_limit is not None and volume.over(storage_limit)
            }
        )
        if not mounts or (not pressure_mounts and episode_limit is None):
            return
        selected = config.get("subscriptions") or []
        if not isinstance(selected, list) or (not selected and config.get("auto_manage_new") is not True):
            raise Blocked("尚未勾选要管理的剧季")
        self.plex = None
        found = set()
        for sub in self.host.managed_subscriptions():
            if not eligible(sub):
                continue
            key = selection(sub)
            if key not in selected and not automatically_managed(sub, config):
                continue
            found.add(key)
            self.mounts = pressure_mounts
            start = sub.start_episode or 1
            row = {
                "name": f"{sub.name} · S{sub.season:02}",
                "old": start,
                "new": start,
                "key": key,
                "completed": completed(sub),
                "files": [],
                "note": "",
                "error": "",
            }
            self.report["rows"].append(row)
            try:
                self.process(sub, row, episode_limit)
            except Exception as exc:
                row["error"] = reason(exc)
            if not self.active():
                break
        if set(selected) - found:
            self.report["errors"].append("部分勾选的剧季已暂停、移除或身份变化，已跳过")

    def connect_plex(self):
        if self.plex is None:
            config = self.config
            self.plex = self.host.plex(config)
            self.scope = digest(
                [self.plex.identity, config.get("server"), config.get("mapping"), sorted(self.roots)]
            )

    def records_by_path(self, sub):
        records = defaultdict(list)
        for record in self.host.records(sub):
            records[record.dest].append(record)
        return records

    def count_episodes(self, sub, records):
        """按当前订阅范围统计实际存在的分集，同一集的多个版本只算一次。"""
        first = sub.start_episode or 1
        episodes = set()
        for matches in records.values():
            try:
                record = current_record(matches)
                last = min(record.last, sub.total_episode) if sub.total_episode else record.last
                begin = max(first, record.first)
                if begin > last:
                    continue
                inspect_file(record, self.available_mounts, self.downloads, require_hardlink=False)
                self.host.check_record(sub, record)
            except (Blocked, OSError):
                continue
            episodes.update(range(begin, last + 1))
        return len(episodes)

    def plan(self, sub, row, records):
        start = sub.start_episode or 1
        by_episode = defaultdict(set)
        present = set()
        for path, matches in records.items():
            target = Path(path)
            if any(target.is_relative_to(root) for root in self.roots) and target.is_file():
                present.add(path)
            for record in matches:
                for number in range(max(start, record.first), record.last + 1):
                    by_episode[number].add(path)
        row["library_count"] = sum(bool(paths & present) for paths in by_episode.values())
        try:
            entries, owners = self.plex.season(sub)
        except PlexShowMissing:
            if by_episode:
                raise
            entries, owners = {}, {}
        watched = [entry for episode in entries.values() for entry in episode if entry["watched"]]
        watch = max(watched, key=lambda entry: (entry["episode"], entry["id"]), default=None)
        frontier = watch["episode"] if watch else 0
        if sub.total_episode:
            frontier = min(frontier, sub.total_episode)
        if frontier >= start:
            row["watched_through"] = frontier
            watch = {name: watch[name] for name in ("id", "parent", "episode")}
        else:
            watch = None

        if completed(sub):
            tasks, packs = self.plan_completed(sub, row, records, entries, owners, frontier)
            first = start
        else:
            tasks, packs, first = self.plan_active(
                sub, row, records, entries, owners, frontier, by_episode, present
            )
        if watch:
            # 保留已看依据对应的库文件至最后，避免 Plex 自动扫描让剩余操作失去进度依据。
            tasks.sort(key=lambda task: any(entry["id"] == watch["id"] for entry in task["group"]))
        return {
            "old": start,
            "new": first,
            "scope": self.scope,
            "watch": watch,
            "tasks": tasks,
            "packs": packs,
        }

    def plan_active(self, sub, row, records, entries, owners, frontier, by_episode, present):
        start = sub.start_episode or 1
        tasks, included = [], set()
        inventories = TorrentInventory()
        first = start
        while not sub.total_episode or first <= sub.total_episode:
            choices = entries.get(first, [])
            paths = by_episode.get(first, set())
            if first > frontier and (choices or not paths):
                if choices:
                    row["note"] = f"E{first:02} 尚未看完或正在播放。"
                else:
                    self.report_gap(sub, row, first, entries, by_episode)
                break
            batch = []
            try:
                if any(entry["playing"] for entry in choices):
                    raise Blocked("Plex 仍有该集的播放会话")
                if first <= frontier and choices and not paths:
                    self.check_unrecorded(first, choices)
                for path in sorted(paths - included):
                    try:
                        record = current_record(records[path])
                    except (Blocked, FileNotFoundError):
                        if first > frontier or path in present:
                            raise
                        # 缺失文件的旧记录不能证明唯一原件，不能用于核验其他种子的完整清单。
                        inspect_file(records[path][0], self.mounts, self.downloads, absent=True)
                        continue
                    if record.first < start or (sub.total_episode and record.last > sub.total_episode):
                        raise Blocked("文件包含超出订阅范围的剧集")
                    if record.last > frontier and (record.first != record.last or choices or len(paths) != 1):
                        raise Blocked("文件包含尚未核实观看状态的剧集")
                    batch.append(self.library_task(sub, record, entries, owners, frontier, inventories))
            except (Blocked, OSError) as exc:
                row["note"] = f"E{first:02}：{reason(exc)}"
                if isinstance(exc, PackRetained):
                    row["retained_torrent"] = True
                break
            tasks.extend(batch)
            included.update(task["record"]["dest"] for task in batch)
            first += 1

        return self.keep_complete_packs(tasks, row, inventories.manifests, first)

    def plan_completed(self, sub, row, records, entries, owners, frontier):
        """完成历史没有起始集可推进，各独立文件或种子按自己的范围核对。"""
        start = sub.start_episode or 1
        inventories = TorrentInventory()
        tasks, groups = [], defaultdict(list)
        if frontier < start:
            return tasks, []
        for matches in sorted(records.values(), key=lambda batch: (min(r.first for r in batch), batch[0].dest)):
            if not any(start <= record.first <= record.last <= frontier for record in matches):
                continue
            try:
                record = current_record(matches)
                if not start <= record.first <= record.last <= frontier:
                    continue
                task = self.library_task(sub, record, entries, owners, frontier, inventories)
            except (Blocked, OSError) as exc:
                row["note"] = reason(exc)
                if isinstance(exc, PackRetained):
                    row["retained_torrent"] = True
                continue
            if task["torrent"]:
                groups[tuple(task["torrent"])].append(task)
            elif not task["absent"]:
                tasks.append(task)
        packs = []
        for torrent, members in groups.items():
            if all(task["absent"] for task in members):
                continue
            videos = inventories.manifests[torrent]
            if videos != {task["record"]["src"] for task in members}:
                row["retained_torrent"] = True
                row["note"] = "整包保留：种子内仍有未看完或尚未核实的分集。"
                continue
            tasks.extend(members)
            packs.append({"torrent": list(torrent), "videos": sorted(videos)})
        return tasks, packs

    def check_unrecorded(self, episode, choices):
        for entry in choices:
            if not entry["path"]:
                continue
            dest = Path(translate(entry["path"], self.plex.rules))
            if not any(dest.is_relative_to(root) for root in self.roots):
                raise Blocked(f"Plex 文件路径不在所选媒体库。映射后的路径为 {dest}")
            if dest.is_file():
                raise Blocked(f"找不到 E{episode:02} 在库文件的 MP 整理记录")

    def library_task(self, sub, record, entries, owners, frontier, inventories):
        episode_set = set(range(record.first, record.last + 1))
        choices = [entry for number in episode_set for entry in entries.get(number, [])]
        if any(entry["playing"] for entry in choices):
            raise Blocked("Plex 仍有该范围的播放会话")
        if owners.get(record.dest, set()) - {(sub.season, number) for number in episode_set}:
            raise Blocked("Plex 与 MP 对库文件的季集归属不一致")
        history = None
        absent = False
        if record.first > frontier:
            if owners.get(record.dest):
                raise Blocked("Plex 仍有该库文件的分集条目")
            stamp, links, volume = inspect_file(record, self.mounts, self.downloads, absent=True)
            history = self.plex.watched_history(sub, record)
            absent = True
        else:
            try:
                stamp, links, volume = inspect_file(record, self.mounts, self.downloads)
            except FileNotFoundError:
                stamp, links, volume = inspect_file(record, self.mounts, self.downloads, absent=True)
                absent = True
        self.host.check_record(sub, record)
        try:
            torrent = self.host.verified_torrent(sub, record, self.downloads, inventories)
        except (Blocked, OSError) as exc:
            if not absent:
                raise PackRetained(f"整包保留：{reason(exc)}") from None
            torrent = None
        return {
            "record": asdict(record),
            "stamp": stamp,
            "links": links,
            "root": volume.root,
            "mount": list(volume.identity),
            "group": [
                entry
                for entry in choices
                if entry["path"] and translate(entry["path"], self.plex.rules) == record.dest
            ],
            "episode_ids": sorted({str(entry["id"]) for entry in choices}),
            "history": history,
            "absent": absent,
            "torrent": list(torrent) if torrent else None,
        }

    @staticmethod
    def report_gap(sub, row, episode, entries, by_episode):
        later = [choices for number, choices in entries.items() if number > episode]
        downloaded = any(str(value).isdecimal() and int(value) == episode for value in sub.note or [])
        if not downloaded and not later and not any(number > episode for number in by_episode):
            row["boundary"] = "waiting"
            row["note"] = f"E{episode:02} 起暂无 Plex 分集或 MP 整理记录，等待入库。"
            return
        row["boundary"] = "gap"
        row["note"] = f"E{episode:02} 在 Plex 与 MP 整理记录中均缺失，起始集停在此处。"
        if downloaded:
            row["note"] += "MP 的订阅进度仍记为已下载。"

    def keep_complete_packs(self, tasks, row, inventories, cutoff):
        """保留清理边界之外的整个视频文件和种子。"""
        groups = defaultdict(list)
        for task in tasks:
            if task["torrent"]:
                groups[tuple(task["torrent"])].append(task)
        initial = cutoff
        for torrent, members in groups.items():
            first = min(task["record"]["first"] for task in members)
            if first < cutoff and inventories[torrent] != {task["record"]["src"] for task in members}:
                cutoff = first
                row["note"] = f"E{cutoff:02} 整包保留：种子内仍有未看完或尚未核实的分集。"
        spans = [(task["record"]["first"], task["record"]["last"]) for task in tasks]
        spans.extend(
            (min(task["record"]["first"] for task in members), max(task["record"]["last"] for task in members))
            for members in groups.values()
        )
        while (
            earlier := min((first for first, last in spans if first < cutoff <= last), default=cutoff)
        ) < cutoff:
            cutoff = earlier
            row["note"] = f"E{cutoff:02} 整包保留：同一文件或种子跨越可清理范围。"
        if cutoff < initial:
            row["retained_torrent"] = True
            row.pop("boundary", None)
        packs = [
            {"torrent": list(torrent), "videos": sorted(inventories[torrent])}
            for torrent, members in groups.items()
            if all(task["record"]["last"] < cutoff for task in members)
        ]
        return [task for task in tasks if task["record"]["last"] < cutoff], packs, cutoff

    def verify_packs(self, sub, plan, *, retry=False):
        """复核所有会移除文件的种子，以及参与这些整包核验的缺失分集。"""
        packs = {tuple(pack["torrent"]): set(pack["videos"]) for pack in plan.get("packs", [])}
        pending_torrents = set()
        inventories = TorrentInventory()
        for task in plan["tasks"]:
            record = Record(**task["record"])
            expected = tuple(task.get("torrent") or ()) or None
            if task.get("absent") or task.get("history"):
                if expected is None:
                    continue
            elif retry and self.already_absent(task, Path(record.dest)):
                continue
            current = self.host.verified_torrent(sub, record, self.downloads, inventories)
            if current != expected:
                raise Blocked("种子归属已变化或缺少整包核验记录")
            if current is not None:
                if record.src not in packs.get(current, set()):
                    raise Blocked("源文件缺少完整的种子清单核验记录")
                pending_torrents.add(current)
        for torrent in pending_torrents:
            if packs.get(torrent) != inventories.manifests.get(torrent):
                raise Blocked("种子文件清单已变化，整包保留")

    def current(self, sub, start):
        if not self.active():
            raise Blocked("任务已停止或插件配置已更改")
        if completed(sub):
            latest = self.host.get_completed(sub)
            if not eligible(latest) or snapshot(latest) != snapshot(sub):
                raise Blocked("订阅完成历史已变化")
        else:
            latest = self.host.get(sub.id)
            if (
                not eligible(latest)
                or selection(latest) != selection(sub)
                or (latest.start_episode or 1) != start
            ):
                raise Blocked("订阅状态或起始集已变化")
        if self.host.directories(self.config) != (self.roots, self.downloads):
            raise Blocked("媒体库或下载目录配置已变化")
        return latest

    def check_task(self, sub, task, *, remove=False, watch=None):
        volume = self.mounts.get(task["root"])
        if not volume or list(volume.identity) != task["mount"]:
            raise Blocked("原存储卷不在本轮清理范围、已卸载或发生变化")
        record = Record(**task["record"])
        if remove:
            self.verify_task_watch(sub, task, watch)
            self.current(sub, sub.start_episode or 1)
        self.host.check_record(sub, record)
        inspect_file(record, self.mounts, self.downloads, expected=task["stamp"], remove=remove)

    def verify_task_watch(self, sub, task, watch):
        if watch:
            record = task["record"]
            self.plex.verify_watch(
                sub, watch, first=record["first"], last=record["last"], episode_ids=task["episode_ids"]
            )
        else:
            self.plex.verify(sub, task["group"])

    def check_missing(self, sub, task, entries, owners):
        record = Record(**task["record"])
        if entries.get(record.first) or owners.get(record.dest):
            raise Blocked("Plex 分集重新出现，需重新核对")
        self.check_absence(record, task)
        self.host.check_record(sub, record)
        if self.plex.watched_history(sub, record) != task["history"]:
            raise Blocked("Plex 观看历史已变化")

    def check_absence(self, record, task):
        _, _, volume = inspect_file(record, self.mounts, self.downloads, absent=True)
        if volume.root != task["root"] or list(volume.identity) != task["mount"]:
            raise Blocked("缺失库文件的挂载已变化")

    def process(self, sub, row, episode_limit):
        key = "pending-" + selection(sub)
        pending = self.journal.read(key, None)
        archived = completed(sub)
        retry = bool(pending and (archived or row["old"] == pending["new"]))
        if archived and retry and pending.get("target") != snapshot(sub):
            raise Blocked("待恢复记录与订阅完成历史不一致")
        records = None
        episode_triggered = False
        if episode_limit is not None:
            # An episode-triggered batch may have dropped below its limit after partial removal.
            episode_triggered = retry and pending.get("episode_triggered", self.storage_limit is None)
            if not episode_triggered:
                records = self.records_by_path(sub)
                row["episode_count"] = self.count_episodes(sub, records)
                episode_triggered = row["episode_count"] > episode_limit
            if episode_triggered:
                self.mounts = self.available_mounts
        if not self.mounts:
            return
        if retry:
            self.connect_plex()
            if pending["scope"] != self.scope:
                raise Blocked("有待恢复的清理，原 Plex 用户、路径映射或监测目录已变化")
            row["old"] = pending["old"]
            row["note"] = "继续上轮未完成的清理"
            plan = pending
        else:
            if pending and row["old"] != pending["old"]:
                raise Blocked("待恢复记录与当前订阅起始集不一致，已停止")
            if records is None:
                records = self.records_by_path(sub)
            self.connect_plex()
            plan = self.plan(sub, row, records)
            plan["episode_triggered"] = episode_triggered
        row["new"] = plan["new"]
        watch = plan.get("watch")
        if not plan["tasks"] and row["old"] == row["new"]:
            return
        planned = set()
        for task in plan["tasks"]:
            item = task["record"]
            missing = bool(task.get("absent") or task.get("history"))
            row["files"].append(
                {
                    "path": item["dest"],
                    "first": item["first"],
                    "last": item["last"],
                    "size": 0 if missing else task["stamp"][2],
                    "links": task["links"],
                    "status": "已看且库文件缺失" if missing else "待处理",
                }
            )
            if not missing:
                planned.update(range(item["first"], item["last"] + 1))
                self.report["estimate"] += task["stamp"][2]
        self.report["planned"] += len(planned)
        if self.preview:
            return
        if not retry:
            self.verify_packs(sub, plan)
            entries, owners = self.plex.season(sub)
            if watch:
                self.plex.verify_watch(sub, watch)
            for task in plan["tasks"]:
                if task.get("history"):
                    self.check_missing(sub, task, entries, owners)
                    continue
                record = Record(**task["record"])
                episode_set = set(range(record.first, record.last + 1))
                if owners.get(record.dest, set()) - {(sub.season, number) for number in episode_set}:
                    raise Blocked("清理前 Plex 分集归属已改变")
                if any(entry["playing"] for number in episode_set for entry in entries.get(number, [])):
                    raise Blocked("Plex 仍有该范围的播放会话")
                if task.get("absent"):
                    self.check_absence(record, task)
                    self.host.check_record(sub, record)
                else:
                    self.check_task(sub, task)
            if archived:
                plan["target"] = snapshot(sub)
            if plan["tasks"]:
                self.journal.write(key, plan)
            self.current(sub, row["old"])
            if not archived:
                self.host.advance(sub, plan["new"])
        updated = self.current(sub, plan["new"])
        if not archived:
            row["committed"] = True
        self.verify_packs(updated, plan, retry=retry)
        unchecked_packs = defaultdict(list)
        for task in plan["tasks"]:
            if task.get("torrent"):
                unchecked_packs[tuple(task["torrent"])].append(task)
        folders = set()
        removed = set()
        try:
            for task, item in zip(list(plan["tasks"]), row["files"], strict=True):
                path = Path(item["path"])
                try:
                    # 仅在上轮已提交且同一挂载、同一父目录中确实缺失时记作已移除。
                    if task.get("absent") or task.get("history"):
                        if retry and task.get("history"):
                            entries, owners = self.plex.season(updated)
                            self.check_missing(updated, task, entries, owners)
                        self.check_absence(Record(**task["record"]), task)
                    elif retry and self.already_absent(task, path):
                        item["status"] = "文件已不存在"
                    else:
                        if task.get("torrent"):
                            siblings = unchecked_packs.pop(tuple(task["torrent"]), [])
                            for sibling in siblings:
                                if sibling.get("absent") or sibling.get("history"):
                                    self.check_absence(Record(**sibling["record"]), sibling)
                                    continue
                                if retry and self.already_absent(sibling, Path(sibling["record"]["dest"])):
                                    continue
                                self.verify_task_watch(updated, sibling, watch)
                                self.check_task(updated, sibling)
                        self.check_task(updated, task, remove=True, watch=watch)
                        item["status"] = "已移除"
                        removed.update(range(item["first"], item["last"] + 1))
                        self.report["bytes"] += item["size"]
                    folders.update(folder(entry) for entry in task["group"])
                    plan["tasks"].pop(0)
                    self.journal.write(key, plan if plan["tasks"] else None)
                except Exception:
                    item["status"] = "等待重新核验"
                    raise
        finally:
            self.report["removed"] += len(removed)
            if folders:
                try:
                    self.plex.refresh(folders)
                except Exception as exc:
                    self.report["errors"].append("Plex 刷新失败 " + reason(exc))
            if not archived:
                try:
                    self.host.refresh(self.current(updated, plan["new"]))
                except Exception as exc:
                    row["progress_error"] = PROGRESS_FAILURE + reason(exc)
                    self.report["errors"].append(row["progress_error"])

    def already_absent(self, task, path):
        if task["root"] not in self.mounts or list(measure(task["root"]).identity) != task["mount"]:
            return False
        with directory(path.parent) as fd:
            try:
                os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return True
        return False
