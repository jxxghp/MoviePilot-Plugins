"""115 网盘秒传助手（CloudArchiveTransfer）V3 插件核心逻辑测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

from app.plugins.cloudarchivetransfer import CloudArchiveTransfer, _parse_exts


def _plugin(**config) -> CloudArchiveTransfer:
    """构造只带配置的插件实例，跳过依赖完整运行时的初始化。"""
    plugin = object.__new__(CloudArchiveTransfer)
    plugin._cfg = dict(CloudArchiveTransfer.defaults)
    plugin._cfg.update(config)
    plugin._now = lambda: "2026-01-01 00:00:00"
    return plugin


def test_plugin_version_matches_market_index() -> None:
    """插件源码版本需与 package.v3.json 的市场索引保持一致，联邦插件须参与发布。"""
    package_path = Path(__file__).resolve().parents[3] / "package.v3.json"
    meta = json.loads(package_path.read_text(encoding="utf-8"))["CloudArchiveTransfer"]

    assert CloudArchiveTransfer.plugin_version == "2.0.0"
    assert meta["version"] == CloudArchiveTransfer.plugin_version
    assert list(meta["history"])[0].lstrip("v") == meta["version"]
    assert meta["release"] is True


def test_render_mode_uses_vue_federation() -> None:
    """页面与配置页都改由 Vue 联邦产物渲染。"""
    assert CloudArchiveTransfer.get_render_mode() == ("vue", "dist/assets")


def test_parse_exts_normalizes_and_falls_back() -> None:
    """禁传后缀支持逗号、中文逗号与换行分隔，空结果按回退值处理。"""
    assert _parse_exts("jpg, .PNG, png\nnfo") == ["jpg", "png", "nfo"]
    assert _parse_exts("") == []
    assert _parse_exts("", ["mkv"]) == ["mkv"]


def test_defaults_drop_legacy_switches() -> None:
    """2.0 起秒传预检常开，旧版的预检/策略/立即运行开关不再出现在配置模型里。"""
    for key in ("rapid_check", "rapid_mode", "rapid_retry_cron", "run_pending_now", "backfill"):
        assert key not in CloudArchiveTransfer.defaults
    assert CloudArchiveTransfer.defaults["retry_interval_minutes"] == 10


def test_clamp_minutes_bounds_retry_interval() -> None:
    """重试间隔被限制在 1~1440 分钟。"""
    assert CloudArchiveTransfer._clamp_minutes("15") == 15
    assert CloudArchiveTransfer._clamp_minutes(0) == 1
    assert CloudArchiveTransfer._clamp_minutes(99999) == 1440
    assert CloudArchiveTransfer._clamp_minutes(None) == 10


def test_has_leftover_config_detects_reinstall() -> None:
    """重装后宿主保留的旧配置会被识别出来（含旧版本键或与默认值不同）。"""
    plugin = _plugin()

    assert plugin._has_leftover_config(None) is False
    assert plugin._has_leftover_config({}) is False
    assert plugin._has_leftover_config(dict(CloudArchiveTransfer.defaults)) is False
    assert plugin._has_leftover_config({"source_path": "/media/other"}) is True
    assert plugin._has_leftover_config({"rapid_mode": "hold"}) is True
    assert plugin._has_leftover_config({"extra_exts": ""}) is True


def test_normalize_config_drops_legacy_keys_and_coerces_types() -> None:
    """配置归一化会丢弃旧版本/未知键，并把布尔、后缀与重试间隔规整到合法值。"""
    plugin = _plugin()
    merged = plugin._normalize_config(
        {
            "enabled": 1,
            "extra_exts": "x",
            "rapid_mode": "hold",
            "source_path": "/media/other",
            "retry_interval_minutes": "30",
            "block_exts": "MKV, .jpg",
        }
    )

    assert merged["enabled"] is True
    assert merged["source_path"] == "/media/other"
    assert merged["retry_interval_minutes"] == 30
    assert merged["block_exts"] == "mkv,jpg"
    assert "rapid_mode" not in merged
    assert "extra_exts" not in merged


def test_handle_files_aborts_whole_entry_on_miss(tmp_path) -> None:
    """命中不可秒传时整条中断：命中文件与剩余文件一起进待重试队列，且不再上传。"""
    import threading

    folder = tmp_path / "Season 01"
    folder.mkdir()
    files = []
    for name in ("S01E01.mkv", "S01E02.mkv", "S01E03.mkv"):
        path = folder / name
        path.write_bytes(b"x")
        files.append(path)

    plugin = _plugin()
    plugin._task = {}
    plugin._task_seq = 0
    plugin._stop = threading.Event()
    plugin._save_state = lambda state: None
    plugin._rapid_status = lambda path, target_dir=None: {"state": "miss"}
    plugin._upload_file = lambda path, target_dir: (_ for _ in ()).throw(AssertionError("不应继续上传"))

    state = {"pending": {}}
    meta = {
        "key": "tv:9:S1",
        "kind": "tv",
        "tmdb": "9",
        "title": "示例剧",
        "season": 1,
        "folder": str(folder),
    }

    ok, failed, held = plugin._handle_files(state, object(), files, meta)

    assert ok == [] and failed == []
    assert held == ["S01E01.mkv", "S01E02.mkv", "S01E03.mkv"]
    assert sorted(state["pending"]["tv:9:S1"]["files"]) == ["S01E01.mkv", "S01E02.mkv", "S01E03.mkv"]
    assert plugin._task["held"] == 3


def test_handle_files_keeps_other_versions_when_movie_miss(tmp_path) -> None:
    """多版本电影：一个版本不可秒传时只中断该文件，其它版本继续上传。"""
    import threading

    folder = tmp_path / "电影"
    folder.mkdir()
    files = []
    for name in ("Movie.1080p.mkv", "Movie.2160p.mkv"):
        path = folder / name
        path.write_bytes(b"x")
        files.append(path)

    plugin = _plugin()
    plugin._task = {}
    plugin._task_seq = 0
    plugin._stop = threading.Event()
    plugin._save_state = lambda state: None
    plugin._rapid_status = lambda path, target_dir=None: (
        {"state": "miss"} if "1080p" in path.name else {"state": "hit"}
    )
    plugin._upload_file = lambda path, target_dir: True

    state = {"pending": {}}
    meta = {
        "key": "movie:123:示例电影 {tmdb=123}",
        "kind": "movie",
        "tmdb": "123",
        "title": "示例电影",
        "season": None,
        "folder": str(folder),
    }

    ok, failed, held = plugin._handle_files(
        state, object(), files, meta, abort_on_miss=False,
    )

    assert ok == ["Movie.2160p.mkv"]
    assert failed == []
    assert held == ["Movie.1080p.mkv"]
    assert list(state["pending"]["movie:123:示例电影 {tmdb=123}"]["files"]) == ["Movie.1080p.mkv"]


def test_new_files_in_folder_tracks_added_versions(tmp_path) -> None:
    """重试整项时会感知目录变化：新增版本文件被找出来一起处理。"""
    folder = tmp_path / "电影"
    folder.mkdir()
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        (folder / name).write_bytes(b"x")

    state = {
        "done": {"movie:1:片 {tmdb=1}": {"files": ["a.mkv"]}},
        "pending": {},
    }
    entry = {"kind": "movie", "tmdb": "1", "folder": str(folder), "files": {"b.mkv": {}}}

    names = _plugin()._new_files_in_folder(state, "movie:1:片 {tmdb=1}", entry, ["b.mkv"])

    assert names == ["c.mkv"]


def test_pending_group_title_uses_series_name_and_season() -> None:
    """剧集分组标题是「剧名 + 季度」，而不是 TMDB 标识。"""
    state = {
        "pending": {
            "tv:9:S2": {
                "kind": "tv", "tmdb": "9", "title": "", "season": 2,
                "folder": "/media/link/电视剧/示例剧 {tmdb=9}/Season 02",
                "files": {"Show.S02E01.mkv": {"time": "2026-01-03 00:00:00", "size": 30}},
            }
        }
    }

    groups = _plugin()._pending_groups(state)

    assert groups[0]["title"] == "示例剧 S02"


def test_count_uploadable_files_is_recursive(tmp_path) -> None:
    """目录列表里的可上传文件数要递归统计，并跳过隐藏项与禁传后缀。"""
    root = tmp_path / "剧"
    (root / "Season 01").mkdir(parents=True)
    (root / "Season 02").mkdir()
    (root / "a.mkv").write_bytes(b"x")
    (root / "Season 01" / "b.mkv").write_bytes(b"x")
    (root / "Season 02" / "c.mkv").write_bytes(b"x")
    (root / "Season 02" / "poster.jpg").write_bytes(b"x")
    (root / ".hidden.mkv").write_bytes(b"x")
    (root / "Season 02" / ".DS_Store").write_bytes(b"x")

    assert _plugin()._count_uploadable_files(root) == 3


def test_entry_mtime_uses_newest_child_dir(tmp_path) -> None:
    """目录排序时间取自身与一级子目录的最新值，新集落在季目录也能反映到剧集目录上。"""
    root = tmp_path / "剧"
    season = root / "Season 02"
    season.mkdir(parents=True)
    old = 1_600_000_000
    new = 1_700_000_000
    os.utime(root, (old, old))
    os.utime(season, (new, new))

    plugin = _plugin()

    assert plugin._entry_mtime(season) == new
    assert plugin._entry_mtime(root) == new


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
    assert CloudArchiveTransfer._display_key("manual:/media/link/misc") == "misc"


def test_key_meta_parses_kind_tmdb_and_season() -> None:
    """去重键可解析出条目类型、TMDB 与季号，用于页面聚合。"""
    movie = CloudArchiveTransfer._key_meta("movie:123:示例 {tmdb=123}")
    assert movie == {"kind": "movie", "tmdb": "123", "season": None, "title": "示例"}

    season = CloudArchiveTransfer._key_meta("tv:456:S2")
    assert season["kind"] == "tv" and season["tmdb"] == "456" and season["season"] == 2

    manual = CloudArchiveTransfer._key_meta("manual:/media/link/misc")
    assert manual["kind"] == "manual" and manual["title"] == "misc"


def test_migrate_pending_upgrades_legacy_files_map() -> None:
    """旧版待重试结构（文件名 → 信息）自动迁移成条目结构，脏数据被丢弃。"""
    migrated = CloudArchiveTransfer._migrate_pending(
        {
            "tv:1:S1": {"ep.mkv": {"time": "2026-01-01 00:00:00", "size": 10}},
            "movie:2:片名 {tmdb=2}": {"files": {"a.mkv": {"time": "2026-01-02 00:00:00", "size": 5}}},
            "invalid": "oops",
        }
    )

    assert set(migrated) == {"tv:1:S1", "movie:2:片名 {tmdb=2}"}
    assert migrated["tv:1:S1"]["kind"] == "tv"
    assert migrated["tv:1:S1"]["season"] == 1
    assert migrated["tv:1:S1"]["files"]["ep.mkv"]["size"] == 10
    assert migrated["movie:2:片名 {tmdb=2}"]["kind"] == "movie"


def test_pending_add_and_drop_keeps_entry_metadata() -> None:
    """记录待重试文件时保留条目信息，文件清空后条目自动消失。"""
    plugin = _plugin()
    state = {"pending": {}}
    meta = {
        "key": "tv:9:S1",
        "kind": "tv",
        "tmdb": "9",
        "title": "示例剧",
        "season": 1,
        "folder": "/media/link/电视剧/示例剧 {tmdb=9}/Season 01",
    }
    file_path = Path(meta["folder"]) / "Show.S01E02.mkv"

    plugin._pending_add(state, meta, file_path, "暂不可秒传")

    entry = state["pending"]["tv:9:S1"]
    assert entry["title"] == "示例剧" and entry["season"] == 1
    assert entry["files"]["Show.S01E02.mkv"]["episode"] == 2
    assert entry["files"]["Show.S01E02.mkv"]["reason"] == "暂不可秒传"

    plugin._pending_drop(state, "tv:9:S1", ["Show.S01E02.mkv"])
    assert state["pending"] == {}


def test_pending_groups_by_tmdb_and_expands_seasons() -> None:
    """待重试队列按 TMDB 聚合，剧集内按季升序、集号升序，便于页面展开。"""
    state = {
        "pending": {
            "tv:9:S2": {
                "kind": "tv", "tmdb": "9", "title": "示例剧", "season": 2,
                "folder": "/x/s2",
                "files": {"Show.S02E01.mkv": {"time": "2026-01-03 00:00:00", "size": 30}},
            },
            "tv:9:S1": {
                "kind": "tv", "tmdb": "9", "title": "示例剧", "season": 1,
                "folder": "/x/s1",
                "files": {
                    "Show.S01E02.mkv": {"time": "2026-01-02 00:00:00", "size": 20},
                    "Show.S01E01.mkv": {"time": "2026-01-01 00:00:00", "size": 10},
                },
            },
            "manual:/media/link/misc": {
                "kind": "manual", "tmdb": "", "title": "misc", "season": None,
                "folder": "/media/link/misc",
                "files": {"other.bin": {"time": "2026-01-01 00:00:00", "size": 1}},
            },
        }
    }

    groups = _plugin()._pending_groups(state)

    assert len(groups) == 2
    tv_group = next(item for item in groups if item["kind"] == "tv")
    assert tv_group["total_files"] == 3
    assert tv_group["total_size"] == 60
    assert [entry["season"] for entry in tv_group["entries"]] == [1, 2]
    assert [row["episode"] for row in tv_group["entries"][0]["files"]] == [1, 2]
    manual_group = next(item for item in groups if item["kind"] == "manual")
    assert manual_group["group"] == "manual:/media/link/misc"


def test_collect_units_expands_movie_series_and_season(tmp_path) -> None:
    """手动上传可选中电影目录、剧集目录、季目录或单个文件，并带上 TMDB 与季号。"""
    movie_dir = tmp_path / "电影" / "示例电影 {tmdb=12345}"
    movie_dir.mkdir(parents=True)
    (movie_dir / "movie.mkv").write_bytes(b"x")
    (movie_dir / "poster.jpg").write_bytes(b"x")
    season_dir = tmp_path / "电视剧" / "示例剧集 {tmdb=67890}" / "Season 02"
    season_dir.mkdir(parents=True)
    (season_dir / "Show.S02E03.mkv").write_bytes(b"x")

    plugin = _plugin(block_exts="jpg, nfo")

    movie_units = plugin._collect_units(movie_dir)
    assert len(movie_units) == 1
    assert movie_units[0]["meta"]["key"] == "movie:12345:示例电影 {tmdb=12345}"
    assert [item.name for item in movie_units[0]["files"]] == ["movie.mkv"]

    series_units = plugin._collect_units(season_dir.parent)
    assert [unit["meta"]["key"] for unit in series_units] == ["tv:67890:S2"]
    assert series_units[0]["meta"]["title"] == "示例剧集"

    season_units = plugin._collect_units(season_dir)
    assert season_units[0]["meta"]["key"] == "tv:67890:S2"

    file_units = plugin._collect_units(season_dir / "Show.S02E03.mkv")
    assert file_units[0]["meta"]["kind"] == "tv"
    assert file_units[0]["meta"]["season"] == 2
    assert [item.name for item in file_units[0]["files"]] == ["Show.S02E03.mkv"]


def test_collect_units_falls_back_to_manual_key(tmp_path) -> None:
    """没有 TMDB 标记的目录按手动条目记录，方便重试时定位。"""
    folder = tmp_path / "临时" / "杂项"
    folder.mkdir(parents=True)
    (folder / "a.bin").write_bytes(b"x")

    units = _plugin()._collect_units(folder)

    assert len(units) == 1
    assert units[0]["meta"]["kind"] == "manual"
    assert units[0]["meta"]["key"] == f"manual:{folder}"


def test_resolve_source_path_blocks_escape(tmp_path) -> None:
    """手动浏览/上传只允许源目录范围内的路径。"""
    inner = tmp_path / "电影" / "示例 {tmdb=1}"
    inner.mkdir(parents=True)
    plugin = _plugin(source_path=str(tmp_path))

    assert plugin._resolve_source_path("电影/示例 {tmdb=1}") == inner.resolve()
    assert plugin._resolve_source_path(str(inner)) == inner.resolve()
    assert plugin._resolve_source_path("../outside") is None
    assert plugin._resolve_source_path("不存在") is None
