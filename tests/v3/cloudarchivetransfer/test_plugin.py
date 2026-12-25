"""115 网盘秒传助手（CloudArchiveTransfer）V3 插件核心逻辑测试。"""

from __future__ import annotations

import json
from pathlib import Path

from app.plugins.cloudarchivetransfer import CloudArchiveTransfer, _parse_exts


def _plugin(**config) -> CloudArchiveTransfer:
    """构造只带配置的插件实例，跳过依赖完整运行时的初始化。"""
    plugin = object.__new__(CloudArchiveTransfer)
    plugin._cfg = dict(CloudArchiveTransfer.defaults)
    plugin._cfg.update(config)
    return plugin


def test_plugin_version_matches_market_index() -> None:
    """插件源码版本需与 package.v3.json 中的市场索引保持一致。"""
    package_path = Path(__file__).resolve().parents[3] / "package.v3.json"
    meta = json.loads(package_path.read_text(encoding="utf-8"))["CloudArchiveTransfer"]

    assert CloudArchiveTransfer.plugin_version == "1.0.0"
    assert meta["version"] == CloudArchiveTransfer.plugin_version
    assert list(meta["history"])[0].lstrip("v") == meta["version"]


def test_parse_exts_normalizes_and_falls_back() -> None:
    """禁传后缀支持逗号、中文逗号与换行分隔，空结果按回退值处理。"""
    assert _parse_exts("jpg, .PNG, png\nnfo") == ["jpg", "png", "nfo"]
    assert _parse_exts("") == []
    assert _parse_exts("", ["mkv"]) == ["mkv"]


def test_uploadable_files_respects_blocked_extensions(tmp_path) -> None:
    """禁传后缀内的文件不上传，清空配置后全部上传，隐藏文件始终排除。"""
    folder = tmp_path / "movie"
    folder.mkdir()
    for name in ("movie.mkv", "movie.nfo", "poster.jpg", ".hidden"):
        (folder / name).write_bytes(b"x")

    blocked = _plugin(block_exts="jpg, nfo")._uploadable_files(folder)
    assert [item.name for item in blocked] == ["movie.mkv"]

    unrestricted = _plugin(block_exts="")._uploadable_files(folder)
    assert [item.name for item in unrestricted] == ["movie.mkv", "movie.nfo", "poster.jpg"]


def test_organize_message_uses_plugin_scene_with_organize_template() -> None:
    """入库通知走「插件」消息场景，但内容类型仍沿用整理入库模板。"""
    from app.schemas.types import ContentType, MessageType

    class _MediaInfo:
        """测试用媒体信息占位，只有通知需要的图片方法。"""

        def get_message_image(self) -> str:
            """返回图片占位地址。"""
            return "http://localhost/poster.jpg"

        def get_poster_image(self) -> str:
            """返回海报占位地址。"""
            return "http://localhost/poster.jpg"

    plugin = _plugin()
    plugin._history_url = lambda: "http://localhost/#/history"

    message = plugin._organize_message(_MediaInfo(), file_count=2)

    assert message.mtype == MessageType.Plugin
    assert message.ctype == ContentType.OrganizeSuccess
    assert message.link == "http://localhost/#/history"
    assert message.buttons


def test_schedule_entries_parses_labels_and_reports_errors() -> None:
    """多行 Cron 支持行内标签，非法表达式给出可读错误。"""
    entries = _plugin(schedules="0 3 * * * # 每天凌晨\nnot-a-cron")._schedule_entries()

    assert entries[0]["expr"] == "0 3 * * *"
    assert entries[0]["label"] == "每天凌晨"
    assert entries[0]["trigger"] is not None
    assert entries[0]["error"] == ""
    assert entries[1]["trigger"] is None
    assert entries[1]["error"]


def test_season_episode_text_compresses_ranges() -> None:
    """季集文本把连续集号压缩为区间，跨季以顿号连接。"""
    text = CloudArchiveTransfer._season_episode_text({1: [1, 2, 3, 5, 7], 2: [1]})

    assert text == "S01 E01-E03、E05、E07、S02 E01"


def test_discovery_and_numbering(tmp_path) -> None:
    """按 TMDB 标记发现电影目录，并从季目录与文件名提取季号、集号。"""
    movie_dir = tmp_path / "电影" / "示例电影 {tmdb=12345}"
    movie_dir.mkdir(parents=True)
    season_dir = tmp_path / "电视剧" / "示例剧集 {tmdb=67890}" / "Season 02"
    season_dir.mkdir(parents=True)
    (season_dir / "Show.S02E03.mkv").write_bytes(b"x")

    plugin = _plugin()
    movies = plugin._discover_movies(tmp_path)
    assert [(item["name"], item["tmdb"]) for item in movies] == [("示例电影 {tmdb=12345}", "12345")]

    assert plugin._season_number("Season 02") == 2
    assert plugin._episode_number("Show.S02E03.mkv") == 3
    episodes = plugin._episode_files(season_dir)
    assert sorted(episodes) == [3]


def test_display_helpers_strip_tmdb_marker() -> None:
    """展示名称去掉 TMDB 标记，内部去重键转为可读名称。"""
    assert CloudArchiveTransfer._display_name("示例电影 {tmdb=12345}") == "示例电影"
    assert CloudArchiveTransfer._display_key("movie:12345:示例电影 {tmdb=12345}") == "示例电影"
    assert CloudArchiveTransfer._display_key("tv:67890:S2") == "TMDB 67890 S02"
