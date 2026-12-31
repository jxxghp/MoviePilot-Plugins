"""按成员与本地日历执行时段授权，SQLite 串行预留，故障时保守结算。"""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.sdk.playback import PlaybackDecision, PlaybackRequest
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Window(BaseModel):
    """星期一为 1，跨午夜的时段归起始日，额度独立于每天的总额度。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    days: list[int] = Field(min_length=1, max_length=7)
    start: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^(?:(?:[01]\d|2[0-3]):[0-5]\d|24:00)$")
    minutes: int = Field(ge=1, le=1440)

    @property
    def begin(self) -> int:
        """返回从当日零点起算的分钟数。"""
        return int(self.start[:2]) * 60 + int(self.start[-2:])

    @property
    def finish(self) -> int:
        """跨午夜时将结束偏移映射到次日。"""
        end = int(self.end[:2]) * 60 + int(self.end[-2:])
        return end + 1440 if end < self.begin else end

    @property
    def key(self) -> str:
        """修改额度和调整顺序时保留同一时段已用额度。"""
        return f"{self.start}-{self.end}"


class Rule(BaseModel):
    """单个成员的允许时段和每日上限。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    member: int = Field(gt=0)
    timezone: str = Field(default="Asia/Shanghai", max_length=64)
    daily: int = Field(ge=1, le=1440)
    windows: list[Window] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def validate_schedule(self) -> Self:
        """拒绝时区错误、空时段和包含跨周部分的重叠时段。"""
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("无效时区") from exc
        occupied = set()
        for slot in self.windows:
            if slot.finish == slot.begin:
                raise ValueError("起止时间不能相同")
            for day in slot.days:
                if not 1 <= day <= 7:
                    raise ValueError("无效星期")
                for minute in range(slot.begin, slot.finish):
                    key = (day * 1440 + minute) % 10080
                    if key in occupied:
                        raise ValueError("允许时段不能重叠")
                    occupied.add(key)
        return self

    def current(self, now: datetime) -> tuple[Window, str, int] | None:
        """按实际经过秒数计算到时段结束或本地午夜的距离，后者重新判断日额度。"""
        midnight = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
        tomorrow = midnight + timedelta(days=1)
        for day in (midnight, midnight - timedelta(days=1)):
            for slot in self.windows:
                if day.isoweekday() not in slot.days:
                    continue
                start = day + timedelta(minutes=slot.begin)
                end = day + timedelta(minutes=slot.finish)
                if start.timestamp() <= now.timestamp() < end.timestamp():
                    left = int(
                        (min(end, tomorrow).timestamp() - now.timestamp()) * 1000
                    )
                    return slot, f"{day.date()} {slot.key}", left
        return None


class Ledger:
    """插件实例独享的规则、授权账本与审计，避免客户端倍速或跳转影响扣费。"""

    def __init__(
        self, path: Path, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ):
        """创建数据库并保留重启之前已发出的全部额度。"""
        self.path = path
        self.clock = clock
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS rules(member INTEGER PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS usage(member INTEGER, day TEXT, slot TEXT, ms INTEGER,
                    PRIMARY KEY (member,day,slot));
                CREATE TABLE IF NOT EXISTS receipts(session TEXT PRIMARY KEY, seq INTEGER, until_ms INTEGER,
                    reason TEXT, stamp INTEGER);
                CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, stamp TEXT, actor INTEGER,
                    member INTEGER, action TEXT, result TEXT);
            """)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """先取得写锁再读取余额，不允许并发设备透支。"""
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def audit(
        self,
        db: sqlite3.Connection,
        member: int,
        action: str,
        result: str,
        actor: int | None = None,
    ) -> None:
        """保留最近两千条操作，不记录账号令牌或媒体路径。"""
        db.execute(
            "INSERT INTO audit(stamp,actor,member,action,result) VALUES(?,?,?,?,?)",
            (self.clock().isoformat(timespec="seconds"), actor, member, action, result),
        )
        db.execute("DELETE FROM audit WHERE id <= (SELECT MAX(id)-2000 FROM audit)")

    def load(self) -> dict[int, Rule]:
        """恢复实例上次保存的成员策略。"""
        with self.transaction() as db:
            return {
                row["member"]: Rule.model_validate_json(row["body"])
                for row in db.execute("SELECT * FROM rules")
            }

    def save(self, actor: int, member: int, rule: Rule | None) -> None:
        """规则和修改审计在同一事务落盘，删除策略不清空历史用量。"""
        with self.transaction() as db:
            if rule:
                db.execute(
                    "INSERT OR REPLACE INTO rules VALUES (?,?)",
                    (member, rule.model_dump_json()),
                )
                self.audit(
                    db,
                    member,
                    "保存规则",
                    f"每天 {rule.daily} 分钟，{len(rule.windows)} 个时段",
                    actor,
                )
            else:
                db.execute("DELETE FROM rules WHERE member=?", (member,))
                self.audit(db, member, "移除规则", "已解除限制", actor)

    def dashboard(self, rules: dict[int, Rule]) -> dict:
        """按成员所在时区提供今日总用量、当前时段用量与最近审计。"""
        usage = {}
        with self.transaction() as db:
            for member, rule in rules.items():
                now = self.clock().astimezone(ZoneInfo(rule.timezone))
                slot = rule.current(now)
                daily, period = self._used(
                    db, member, str(now.date()), slot[1] if slot else ""
                )
                usage[member] = {
                    "daily_ms": daily,
                    "slot_ms": period,
                    "slot": slot[0].key if slot else None,
                }
            events = [
                dict(row)
                for row in db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 100")
            ]
        return {"usage": usage, "audit": events}

    @staticmethod
    def _used(
        db: sqlite3.Connection, member: int, day: str, key: str
    ) -> tuple[int, int]:
        """日额度跨时段累计，单时段额度跨午夜累计。"""
        row = db.execute(
            """SELECT SUM(CASE WHEN day=? THEN ms ELSE 0 END),
                            SUM(CASE WHEN slot=? THEN ms ELSE 0 END)
                            FROM usage WHERE member=? AND (day=? OR slot=?)""",
            (day, key, member, day, key),
        ).fetchone()
        return row[0] or 0, row[1] or 0

    def authorize(self, rule: Rule, request: PlaybackRequest) -> PlaybackDecision:
        """每次只预留新增授权，重复调用按上次绝对截止回执，不能反复续命。"""
        ctx = request.context
        with self.transaction() as db:
            now = self.clock().astimezone(ZoneInfo(rule.timezone))
            stamp = int(now.timestamp() * 1000)
            last = db.execute(
                "SELECT * FROM receipts WHERE session=?", (ctx.session_id,)
            ).fetchone()
            if last and last["seq"] >= request.sequence:
                return PlaybackDecision(
                    min(request.limit_ms, max(0, last["until_ms"] - stamp)),
                    last["reason"],
                )
            slot = rule.current(now)
            reason = "当前不在允许播放的时段内"
            duration = 0
            if slot:
                window, key, remaining = slot
                day = str(now.date())
                used, period = self._used(db, rule.member, day, key)
                credit = request.remaining_ms if request.action == "renew" else 0
                allowed, reason = min(
                    (remaining, "允许播放时段已结束"),
                    (max(0, rule.daily * 60000 - used) + credit, "今日播放额度已用完"),
                    (
                        max(0, window.minutes * 60000 - period) + credit,
                        "本时段播放额度已用完",
                    ),
                )
                duration = max(0, min(request.limit_ms, allowed))
                if allowed > request.limit_ms:
                    reason = None
                extra = max(0, duration - credit)
                if extra:
                    db.execute(
                        """INSERT INTO usage VALUES(?,?,?,?) ON CONFLICT(member,day,slot)
                                  DO UPDATE SET ms=ms+excluded.ms""",
                        (rule.member, day, key, extra),
                    )
            if request.action == "play":
                db.execute("DELETE FROM receipts WHERE stamp < ?", (stamp - 300000,))
                db.execute(
                    "DELETE FROM usage WHERE day < ?",
                    (str(now.date() - timedelta(days=35)),),
                )
            db.execute(
                "INSERT OR REPLACE INTO receipts VALUES(?,?,?,?,?)",
                (ctx.session_id, request.sequence, stamp + duration, reason, stamp),
            )
            if (
                request.action != "renew"
                or not duration
                or (reason and last and last["reason"] != reason)
            ):
                action = (
                    "拒绝"
                    if not duration
                    else {"play": "准入", "resume": "恢复", "renew": "限时"}[
                        request.action
                    ]
                )
                self.audit(
                    db, ctx.member_id, action, reason or ctx.title[:100] or "允许"
                )
            return PlaybackDecision(duration, reason)
