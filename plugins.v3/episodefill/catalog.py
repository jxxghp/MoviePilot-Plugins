"""按来源隔离短期缓存和故障冷却，不保存请求凭据。"""

import hashlib
import json
import os
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

import requests


class Catalog:
    """一次任务共享开关和统计；跨任务仅复用公开资料。"""

    def __init__(self, folder=None, bypass=False):
        self.folder = folder
        self.bypass = bypass
        self.lock = threading.Lock()
        self.counts = {}
        self.errors = {}
        self.until = {}
        self.events = []
        if folder:
            folder.mkdir(parents=True, exist_ok=True)
            now = time.time()
            for f in folder.glob("*.json"):
                try:
                    if now - f.stat().st_mtime > 86400:
                        f.unlink()
                except OSError:
                    continue

    def add(self, name, field):
        with self.lock:
            self.counts.setdefault(name, Counter())[field] += 1

    def get(self, source, key, fn, *args):
        now = time.time()
        path = None
        if self.folder and key:
            name = hashlib.sha256(
                json.dumps([source, key], sort_keys=True).encode()
            ).hexdigest()
            path = self.folder / (name + ".json")
            if not self.bypass:
                try:
                    data = json.loads(path.read_bytes())
                    if data["until"] > now:
                        result = {int(k): v for k, v in data["rows"].items()}
                        self.add(source, "cache")
                        return result
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    pass
        if self.until.get(source, 0) > now:
            self.add(source, "paused")
            self.events.append("来源冷却")
            return {}
        self.add(source, "calls")
        try:
            result = fn(*args)
        except (
            requests.RequestException,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
        ) as err:
            msg = str(err) if isinstance(err, ValueError) else ""
            if msg == "HTTP 404":
                self.add(source, "empty")
                return {}
            reason = (
                "网络异常"
                if isinstance(err, (OSError, requests.RequestException))
                else ("来源限流" if msg == "HTTP 429" else "来源响应异常")
            )
            self.add(source, "errors")
            self.events.append(reason)
            with self.lock:
                self.errors[source] = self.errors.get(source, 0) + 1
                if self.errors[source] >= 3 or msg == "HTTP 429":
                    self.until[source] = now + 900
            return {}
        self.errors[source] = 0
        if result and (source != "电视指南目录" or getattr(result, "root", None)):
            self.add(source, "hits")
        if path and isinstance(result, dict):
            try:
                with tempfile.NamedTemporaryFile(
                    dir=self.folder, delete=False
                ) as stream:
                    tmp = Path(stream.name)
                    stream.write(
                        json.dumps(
                            {
                                "until": now + (14400 if result else 1800),
                                "rows": result,
                            },
                            ensure_ascii=False,
                        ).encode()
                    )
                try:
                    os.replace(tmp, path)
                finally:
                    tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return result
