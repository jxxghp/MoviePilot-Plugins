"""qBittorrent 备用速度限制下的播放限速与还原。"""
from types import SimpleNamespace

from app.plugins import speedlimiter as module
from app.plugins.speedlimiter import SpeedLimiter

ALT_UPLOAD = 5_242_880  # 备用上传 5120 KiB/s


class QbTransfer:
    """模拟 qB 的限速接口：备用模式开启时读写的是备用带宽。"""

    def __init__(self, client):
        """绑定所属客户端，共享其模式与限速状态。"""
        self.client = client

    @property
    def speed_limits_mode(self):
        """返回当前是否处于备用速度模式。"""
        return "1" if self.client.mode else "0"

    def set_speed_limits_mode(self, intended_state):
        """切换备用速度模式。"""
        self.client.mode = bool(intended_state)

    @property
    def upload_limit(self):
        """读取当前生效的上传限速。"""
        return self.client.alt_upload if self.client.mode else self.client.upload

    @upload_limit.setter
    def upload_limit(self, value):
        """写入当前生效的上传限速。"""
        if self.client.mode:
            self.client.alt_upload = value
        else:
            self.client.upload = value

    @property
    def download_limit(self):
        """读取当前生效的下载限速。"""
        return self.client.alt_download if self.client.mode else self.client.download

    @download_limit.setter
    def download_limit(self, value):
        """写入当前生效的下载限速。"""
        if self.client.mode:
            self.client.alt_download = value
        else:
            self.client.download = value


class QbClient:
    """保存 qB 的备用模式、全局限速与备用带宽数值。"""

    def __init__(self, mode=True, upload=0, download=0,
                 alt_upload=ALT_UPLOAD, alt_download=0):
        """初始化各方向限速，默认处于备用速度模式。"""
        self.mode = mode
        self.upload, self.download = upload, download
        self.alt_upload, self.alt_download = alt_upload, alt_download
        self.transfer = QbTransfer(self)

    def app_preferences(self):
        """返回与限速相关的 qB 首选项。"""
        return {
            "up_limit": self.upload,
            "dl_limit": self.download,
            "alt_up_limit": self.alt_upload,
            "alt_dl_limit": self.alt_download,
        }


def clients(monkeypatch, **kwargs):
    """装配单个 qB 下载器并返回插件实例。"""
    qbc = QbClient(**kwargs)
    services = {"QB": SimpleNamespace(type="qbittorrent", instance=SimpleNamespace(qbc=qbc))}
    monkeypatch.setattr(SpeedLimiter, "service_infos", property(lambda self: services))
    monkeypatch.setattr(module, "DownloaderHelper", lambda: SimpleNamespace(
        get_configs=lambda **_kwargs: {name: object() for name in services}))
    plugin = SpeedLimiter()
    data = {}
    plugin.save_data = lambda key, value: data.update({key: value.copy()})
    plugin.get_data = lambda key: data.get(key)
    plugin.init_plugin(dict(enabled=True, downloader=["QB"], bandwidth=100,
                            interval=5, notify=False, headroom=2, overhead=1.25))
    return plugin, qbc, data


def apply(plugin, limit_type, upload_limit):
    """运行实际限速写入路径。"""
    plugin._SpeedLimiter__set_limiter(limit_type=limit_type, upload_limit=upload_limit,
                                      download_limit=0)


def test_playback_limit_above_alt_keeps_alt_mode(monkeypatch):
    """播放算出的限速高于备用带宽时沿用备用限速，不写全局限速也不改备用数值。"""
    plugin, qb, data = clients(monkeypatch)
    apply(plugin, "播放", 9000)
    assert data["original_limits"]["QB"]["upload"] == 5120
    assert qb.mode is True
    assert qb.upload == 0
    assert qb.alt_upload == ALT_UPLOAD


def test_playback_limit_below_alt_uses_global_then_restores_alt(monkeypatch):
    """低于备用带宽时临时退出备用模式，限速回升后切回备用模式。"""
    plugin, qb, _ = clients(monkeypatch)
    apply(plugin, "播放", 2000)
    assert qb.mode is False
    assert qb.upload == 2000 * 1024
    assert qb.alt_upload == ALT_UPLOAD
    apply(plugin, "播放", 9000)
    assert qb.mode is True
    assert qb.upload == 0
    assert qb.alt_upload == ALT_UPLOAD


def test_stop_restores_alt_mode_when_global_matches(monkeypatch):
    """停播时全局限速恰好等于备用带宽，仍需切回备用模式。"""
    plugin, qb, _ = clients(monkeypatch)
    apply(plugin, "播放", 2000)
    qb.mode, qb.upload = False, ALT_UPLOAD
    apply(plugin, "未播放", 0)
    assert qb.mode is True
    assert qb.upload == 0
    assert qb.alt_upload == ALT_UPLOAD


def test_without_alt_mode_uses_global_limit(monkeypatch):
    """未启用备用模式时按全局限速写入。"""
    plugin, qb, _ = clients(monkeypatch, mode=False, alt_upload=0)
    apply(plugin, "播放", 3000)
    assert qb.mode is False
    assert qb.upload == 3000 * 1024


def test_stop_keeps_manual_global_change_outside_plugin(monkeypatch):
    """用户在插件之外改过全局限速时，停用不覆盖该设置。"""
    plugin, qb, _ = clients(monkeypatch)
    apply(plugin, "播放", 2000)
    qb.upload = 999 * 1024
    plugin.stop_service()
    assert qb.upload == 999 * 1024
