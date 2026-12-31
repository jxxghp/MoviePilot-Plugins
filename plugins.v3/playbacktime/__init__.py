"""管理员维护家庭成员的本地媒体播放时段与额度。"""

from threading import RLock
from typing import Annotated

from app.sdk.playback import (
    PlaybackDecision,
    PlaybackRequest,
    configure_policy,
    list_active_sessions,
    suspend_policy,
    terminate_session,
)
from app.sdk.playback_admin import PlaybackAdmin, require_playback_admin
from app.sdk.plugin import _PluginBase
from fastapi import Depends, HTTPException

from .policy import Ledger, Rule

Administrator = Annotated[PlaybackAdmin, Depends(require_playback_admin)]


class PlaybackTime(_PluginBase):
    """不扩大现有分库权限，只限制已由管理员保存规则的成员。"""

    plugin_name = "播放时间管理"
    plugin_desc = (
        "按成员限制本地媒体库播放时段、时段额度和每日额度，查看用量并停止播放。"
    )
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/PlaybackTime.png"
    plugin_version = "1.0.0"
    plugin_author = "jxxghp"
    author_url = "https://github.com/jxxghp"
    plugin_config_prefix = "playbacktime_"
    plugin_order = 24
    auth_level = 1
    _lock = RLock()
    _ready = False

    def init_plugin(self, config: dict | None = None) -> None:
        """实例重载从持久化规则重新注册，通用配置不能写入播放权限。"""
        with self._lock:
            self._ledger = Ledger(self.get_data_path() / "playback.sqlite3")
            self._rules = self._ledger.load()
            self._ready = True
            configure_policy(type(self).__name__, self._rules, self._authorize)

    def stop_service(self) -> None:
        """暂时停用准入回调，旧实例不得解除新实例已经接管的策略。"""
        with self._lock:
            self._ready = False
            suspend_policy(type(self).__name__, self._authorize)

    def get_state(self) -> bool:
        """有已保存规则即生效。"""
        return bool(self._ready and self._rules)

    @staticmethod
    def get_render_mode() -> tuple[str, str]:
        """管理界面复用插件联邦加载器。"""
        return "vue", "dist/assets"

    def get_form(self) -> tuple[list[dict], dict]:
        """只向独立管理 API 提交规则，通用插件配置不包含成员隐私。"""
        return [], {}

    def get_page(self) -> list[dict]:
        """详情组件通过管理员接口加载实时用量与审计。"""
        return []

    def get_api(self) -> list[dict]:
        """所有后台数据和操作都需要在线管理员身份。"""
        return [
            {
                "path": path,
                "endpoint": endpoint,
                "methods": [method],
                "auth": "bear",
                "summary": title,
            }
            for path, method, endpoint, title in (
                ("/overview", "GET", self.overview, "读取播放规则和审计"),
                ("/rule", "POST", self.save_rule, "设置成员播放时段"),
                ("/remove/{member}", "POST", self.remove_rule, "解除成员播放限制"),
                ("/stop/{session}", "POST", self.stop_session, "停止本次播放"),
            )
        ]

    def _authorize(self, request: PlaybackRequest) -> PlaybackDecision:
        """受控成员策略缺失或正在重载时拒绝准入。"""
        with self._lock:
            rule = self._rules.get(request.context.member_id)
            if not self._ready or not rule:
                return PlaybackDecision(0, "播放规则已变更，请重新打开播放器")
            return self._ledger.authorize(rule, request)

    def _check_ready(self) -> None:
        """拒绝热重载前排队的旧实例操作。"""
        if not self._ready:
            raise HTTPException(409, "插件正在重载")

    def overview(self, admin: Administrator) -> dict:
        """只展示本实例管理的会话，使用成员主键进行关联。"""
        with self._lock:
            self._check_ready()
            sessions = [
                {
                    "id": s.context.session_id,
                    "member": s.context.member_id,
                    "title": s.context.title,
                    "state": s.state,
                    "position": s.position_ms,
                    "platform": s.context.platform,
                }
                for s in list_active_sessions()
                if s.context.member_id in self._rules
            ]
            return {
                "members": admin.members,
                "sessions": sessions,
                "rules": [rule.model_dump() for rule in self._rules.values()],
                **self._ledger.dashboard(self._rules),
            }

    def save_rule(self, rule: Rule, admin: Administrator) -> dict:
        """只允许为有效本地普通成员设置规则。"""
        if rule.member not in admin.members:
            raise HTTPException(422, "请选择有效的本地普通成员")
        return self._replace(admin, rule.member, rule)

    def remove_rule(self, member: int, admin: Administrator) -> dict:
        """删除限制同时撤销此前签发的受控会话，允许清理被删除的账号。"""
        return self._replace(admin, member, None)

    def _replace(self, admin: PlaybackAdmin, member: int, rule: Rule | None) -> dict:
        """在同一把锁下发布策略并使目标成员旧会话失效。"""
        with self._lock:
            self._check_ready()
            self._ledger.save(admin.actor, member, rule)
            if rule:
                self._rules[member] = rule
            else:
                self._rules.pop(member, None)
            configure_policy(
                type(self).__name__, self._rules, self._authorize, changed=[member]
            )
            return {"saved": True}

    def stop_session(self, session: str, admin: Administrator) -> dict:
        """记录手工终止结果，不能操作其他策略独占的会话。"""
        with self._lock:
            self._check_ready()
            target = next(
                (
                    s.context
                    for s in list_active_sessions()
                    if s.context.session_id == session
                    and s.context.member_id in self._rules
                ),
                None,
            )
            if not target:
                raise HTTPException(404, "播放会话已结束")
            changed = terminate_session(session, "管理员已停止本次播放")
            with self._ledger.transaction() as db:
                self._ledger.audit(
                    db,
                    target.member_id,
                    "手动停播",
                    target.title[:100] if changed else "已结束",
                    admin.actor,
                )
            return {"stopped": changed}
