"""
仅约束 IYUU 的种子下载请求，按目标站共享预算。
"""

import re
import sqlite3
import time
from contextlib import closing
from inspect import signature
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Optional

from app.helper.torrent import TorrentHelper


class SiteLimitReached(Exception):
    """
    暂缓当前候选，不进入种子失败判定。
    """


def parse_limits(text: str) -> dict:
    """
    每行依次为站点 ID（或 *）、最小间隔秒数、每轮上限、滚动 24 小时上限。
    """
    if not isinstance(text, str):
        raise ValueError("应填写文本")
    rules = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        match = re.fullmatch(r"\s*(\*|[0-9]+)\s+([0-9]+)\s+([0-9]+)\s+([0-9]+)\s*", line)
        if not match:
            raise ValueError(f"第 {number} 行格式错误")
        key, interval, per_round, daily = match.groups()
        key = key if key == "*" else str(int(key))
        limits = int(interval), int(per_round), int(daily)
        if key in rules or limits[0] > 86400 or min(limits[1:]) < 1:
            raise ValueError(f"第 {number} 行站点重复或数值越界")
        rules[key] = limits
    return rules


class SiteBudget:
    """
    每轮所有下载器共用一个计数器，跨实例按站点和出站时间合并滚动额度。
    """

    def __init__(self, directory: Path):
        """
        计数文件独立于种子缓存，配置回写或清理缓存不会覆盖它。
        """
        self.path = directory / "site_requests.sqlite3"
        self._counts = {}
        self._lock = Lock()

    def check(self, key: str, limits: tuple, *, reserve: bool = False) -> None:
        """
        在短事务内检查并预扣，提交后才允许出站；超时或请求异常不退回额度。

        :param key: 目标站点标识，与下载链接的主机无关
        :param limits: 最小间隔、每轮上限、滚动 24 小时上限
        :param reserve: 仅在 HTTP 端口即将发送时记账
        """
        interval, per_round, daily = limits
        with self._lock:
            if self._counts.get(key, 0) >= per_round:
                raise SiteLimitReached("单站本轮取种上限")
            try:
                with closing(sqlite3.connect(self.path, timeout=0.5)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("CREATE TABLE IF NOT EXISTS requests "
                               "(site TEXT NOT NULL, sent REAL NOT NULL)")
                    db.execute("CREATE INDEX IF NOT EXISTS by_site ON requests(site, sent)")
                    now = time.time()
                    cutoff = now - 86400
                    last, count = db.execute(
                        "SELECT MAX(sent), COUNT(*) FROM requests WHERE site = ? AND sent > ?",
                        (key, cutoff)
                    ).fetchone()
                    if count >= daily:
                        raise SiteLimitReached("单站滚动 24 小时取种上限")
                    if last is not None and now < last + interval:
                        raise SiteLimitReached("单站取种间隔未到")
                    if reserve:
                        db.execute("DELETE FROM requests WHERE sent <= ?", (cutoff,))
                        db.execute("INSERT INTO requests VALUES (?, ?)", (key, now))
            except sqlite3.Error as exc:
                raise SiteLimitReached("取种计数不可用") from exc
            if reserve:
                self._counts[key] = self._counts.get(key, 0) + 1


class LimitedTorrentHelper(TorrentHelper):
    """
    仅包装本次取种的 HTTP 端口，保留宿主的缓存、重试、跳转安全检查和站点流控。
    """

    def __init__(self, budget: SiteBudget, key: str, limits: tuple, cache_only_reason: Optional[str] = None):
        """
        固定当前目标站，跨主机跳转仍从同一预算扣减。
        """
        if not hasattr(TorrentHelper, "_request_torrent") or "site_id" not in signature(
                TorrentHelper.download_torrent).parameters:
            raise SiteLimitReached("宿主不支持逐请求取种限频")
        super().__init__()
        self.budget = budget
        self.key = key
        self.limits = limits
        self.rate_response = None
        self.cache_only_reason = cache_only_reason

    def _cached_torrent_content(self, cache_backend, cache_path):
        """
        由宿主生成缓存键并校验文件。达限时，缓存缺失或损坏均在准备网络请求之前退出。
        """
        try:
            cached = super()._cached_torrent_content(cache_backend, cache_path)
        except Exception as exc:
            raise SiteLimitReached(self.cache_only_reason or "读取种子缓存失败") from exc
        if not cached and self.cache_only_reason:
            raise SiteLimitReached(self.cache_only_reason)
        return cached

    def _request_torrent(self, http_port, site, **request_options):
        """
        先排除已达限的重试，再在宿主流控放行后原子记账。缓存命中不经过此处。
        """
        if self.cache_only_reason:
            raise SiteLimitReached(self.cache_only_reason)
        self.budget.check(self.key, self.limits)

        def request(**options):
            """
            每次 GET 或确认 POST 独立占用一次额度。
            """
            self.budget.check(self.key, self.limits, reserve=True)
            return http_port.request(**options)

        response = super()._request_torrent(SimpleNamespace(request=request), site, **request_options)
        if getattr(response, "status_code", None) == 429:
            self.rate_response = response
        return response
