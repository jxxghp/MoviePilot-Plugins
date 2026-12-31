"""季度数据后台更新和缓存的用例。"""

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.plugins.malsync import board as board_module
from app.plugins.malsync import core, season

_SUBJECT = {
    "id": 8,
    "name": "名1",
    "name_cn": "番组译名",
    "date": "2027-01-08",
    "meta_tags": ["奇幻"],
    "tags": [
        {"name": "2027年1月", "count": 90},
        {"name": "漫画改", "count": 50},
        {"name": "战斗", "count": 30},
        {"name": "三重野瞳", "count": 20},
        {"name": "轻百", "count": 9},
    ],
}


class _Source:
    """只返回预置数据的数据来源，并记录调用次数。"""

    def __init__(self) -> None:
        """初始化计数。"""
        self.pages = 0
        self.media_calls = 0
        self.bangumi_calls = 0
        self.month_complete = True
        self.html_error = False
        self.bangumi_error = False

    def html(self, _: str) -> str:
        """返回占位网页；解析函数由夹具替换。"""
        if self.html_error:
            raise core.MalError("MAL 页面暂时打不开")
        self.pages += 1
        return "page"

    def media(self, _kind: str, _tmdb_id: int) -> dict:
        """返回 TMDB 中文信息。"""
        self.media_calls += 1
        return {"title": "电视库名", "overview": "中文简介"}

    @staticmethod
    def anilist(ids: list) -> dict:
        """返回日文原名。"""
        return {mal_id: core.Info(native=f"名{mal_id}", airing=3) for mal_id in ids}

    @staticmethod
    def bangumi_links(_year: int, month: int) -> dict:
        """第二部番有官方译名。"""
        return {2: {"id": 9, "name": "名2", "name_cn": "对照译名"}} if month == 1 else {}

    def bangumi_month(self, _year: int, month: int) -> tuple:
        """返回当月条目和是否读全。"""
        return ([_SUBJECT] if month == 1 and self.month_complete else []), self.month_complete

    def bangumi_subject(self, subject_id: int) -> dict:
        """返回单个条目的标签。"""
        self.bangumi_calls += 1
        if self.bangumi_error:
            raise core.MalError("Bangumi 暂时读取失败")
        return {"id": subject_id, "name": "名2", "tags": [{"name": "百合", "count": 3}]}

    def bangumi_search(self, _: str) -> list:
        """搜索不到条目。"""
        self.bangumi_calls += 1
        if self.bangumi_error:
            raise core.MalError("Bangumi 暂时搜索失败")
        return []

    @staticmethod
    def resolver(_: list) -> Any:
        """第一部番能对上 TMDB，第二部还在等。"""

        def resolve(entry: core.Entry) -> core.Decision:
            return core.Decision("ok", "tv", 11, 1) if entry.mal_id == 1 else core.Decision("wait")

        return SimpleNamespace(resolve=resolve)


def _anime(mal_id: int, adult: bool = False) -> dict:
    """季度页面上的一部番。"""
    return {
        "mal_id": mal_id, "title": f"T{mal_id}", "section": "TV 新番", "members": 100 - mal_id, "date": "2027-01-08",
        "episodes": 0, "image": "", "studios": [], "source": "漫画", "tags": ["动作"], "adult": adult,
        "synopsis": "", "score": 0,
    }  # fmt: skip


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> _Source:
    """用固定的三部番代替网页解析结果。"""
    monkeypatch.setattr(season, "parse_season", lambda _: [_anime(1), _anime(2), _anime(3, True)])
    return _Source()


def _board(path: Path, source: _Source) -> board_module.SeasonBoard:
    """在临时目录里创建季度数据。"""
    return board_module.SeasonBoard(path, source, threading.Event(), lambda _: None)


def _ready(board: board_module.SeasonBoard, force: bool = False) -> dict:
    """等后台更新完成后返回数据。"""
    data = board.get(2027, "winter", force)
    deadline = time.monotonic() + 5
    while data["busy"]:
        assert time.monotonic() < deadline, "后台更新没有结束"
        time.sleep(0.01)
        data = board.get(2027, "winter")
    return data


def test_board_builds_localized_items(tmp_path, source):
    """合并 MAL、TMDB 和 Bangumi 的信息，成人内容不进入页面。"""
    board = _board(tmp_path, source)
    first, second = _ready(board)["items"]
    assert (first["name"], first["plot"], first["tmdb"]["id"]) == ("电视库名", "中文简介", 11)
    assert first["bgm_tags"] == ["战斗", "轻百合", "奇幻"]
    assert (second["name"], second["bgm_tags"], second["tmdb"]["state"]) == ("对照译名", ["百合"], "wait")
    assert board.find(2)["title"] == "T2"
    assert board.find(3) is None


def test_board_reuses_cache_after_restart(tmp_path, source):
    """重启后直接用磁盘缓存；手动刷新时不重复查询已有的 TMDB 信息。"""
    board = _board(tmp_path, source)
    _ready(board)
    _ready(board, force=True)
    assert (source.pages, source.media_calls) == (2, 1)
    assert len(_ready(_board(tmp_path, source))["items"]) == 2
    assert source.pages == 2


def test_failed_refresh_keeps_old_items(tmp_path, source):
    """MAL 打不开时保留旧数据并说明原因。"""
    board = _board(tmp_path, source)
    _ready(board)
    source.html_error = True
    data = _ready(board, force=True)
    assert "打不开" in data["message"]
    assert len(data["items"]) == 2


def test_invalid_season_is_rejected(tmp_path, source):
    """季度名会用作缓存文件名，不能接受路径。"""
    with pytest.raises(ValueError):
        _board(tmp_path, source).get(2027, "../../x")


def test_bangumi_failure_is_retried_sooner(tmp_path, source):
    """Bangumi 读不全时页面照常可用，并比正常情况更早重试。"""
    source.month_complete = False
    source.bangumi_error = True
    board = _board(tmp_path, source)
    data = _ready(board)
    assert data["message"] == ""
    assert (data["items"][1]["name"], data["items"][1]["bgm_tags"]) == ("对照译名", [])
    assert source.bangumi_calls == 0

    source.month_complete = True
    data = _ready(board, force=True)
    age = time.time() - data["time"]
    assert source.bangumi_calls > 0
    assert board_module.FRESH - board_module.PARTIAL_TTL - 5 < age < board_module.FRESH

    source.bangumi_error = False
    data = _ready(board, force=True)
    assert data["items"][1]["bgm_tags"] == ["百合"]
    assert time.time() - data["time"] < 5
