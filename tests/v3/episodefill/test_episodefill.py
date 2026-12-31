"""在独立目录验证补全、保护规则与插件生命周期，不访问真实服务器。"""

from pathlib import Path
from threading import Event
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest
from bs4 import BeautifulSoup
from app.plugins.episodefill import EpisodeFill, engine, library, movies, sources


@pytest.fixture
def movie(tmp_path):
    """提供有标题、缺简介且带有效编号的电影。"""
    video = tmp_path / "film.mkv"
    video.touch()
    nfo = video.with_suffix(".nfo")
    nfo.write_text("<movie><tmdbid>1</tmdbid><title>原名</title><plot /></movie>")
    item = {
        "Id": "1",
        "Path": "/movies/film.mkv",
        "Type": "Movie",
        "Name": "新名",
        "Overview": "A & B",
        "ProviderIds": {"Tmdb": "1"},
    }
    return video, nfo, item


def test_scope_and_overlap(tmp_path):
    """父目录已选时不重复处理子目录。"""
    child = tmp_path / "season"
    child.mkdir()
    row = {"name": "电视剧", "library_path": str(tmp_path)}
    dirs = library.directories([row, row])
    assert len(dirs) == 1
    assert library.scopes(list(dirs), str(child), dirs) == [tmp_path]
    with pytest.raises(ValueError):
        library.scopes([], "", dirs)


def test_mapping(movie):
    """不推断有歧义的映射，不允许跨越子目录边界。"""
    path = movie[0]
    remote = {"CollectionType": "movies", "Locations": ["/media/films"]}
    assert not list(
        library.bindings([remote], ["/a/films", "/b/films"], [Path("/a/films")])
    )
    assert (
        library.translate("/movies/film.mkv", Path("/movies"), path.parent, path.parent)
        == path
    )
    assert (
        library.translate(
            "/movies/film.mkv", Path("/movies"), path.parent, path.parent / "other"
        )
        is None
    )
    assert (
        library.translate(
            "/movies/../film.mkv", Path("/movies"), path.parent, path.parent
        )
        is None
    )


@pytest.mark.parametrize(
    "change",
    [{"LockData": True}, {"ProviderIds": {"Tmdb": "2"}}, {"LockedFields": ["Name"]}],
)
def test_identity(movie, change):
    """拒绝锁定和错误身份。"""
    video, _, x = movie
    assert movies.inspect_movie({**x, **change}, video) is None


def test_episode(movie):
    """分集需同时匹配季号、集号、外部编号。"""
    video, nfo, x = movie
    nfo.write_text(
        "<episodedetails><episode>3</episode><season>1</season><tmdbid>1</tmdbid></episodedetails>"
    )
    x.update(IndexNumber=1, ParentIndexNumber=1, Name="第 1 集", Overview="")
    assert engine.inspect_episode(x, video) is None
    x.update(IndexNumber=3, Name="第 3 集")
    assert engine.inspect_episode(x, video)[2] == {"title", "plot", "image"}


def test_backup(movie, monkeypatch, tmp_path):
    """验证二次补全为空，原名、原文件和刷新范围均正确。"""
    video, f, x = movie
    monkeypatch.setattr(engine.time, "sleep", lambda *_: None)
    api = Mock(return_value=[x])
    _, raw, missing = movies.inspect_movie(x, video)
    updates = movies.lookup(x, missing)
    assert updates == {"plot": "A & B"}
    engine.commit(tmp_path, api, x, f, raw, updates, None, video)
    assert next(tmp_path.glob("backup/*/*.nfo")).read_bytes() == raw
    assert ET.parse(f).findtext("plot") == "A & B"
    assert ET.parse(f).findtext("title") == "原名"
    assert not movies.inspect_movie(x, video)[2]
    assert api.call_args.args == ("Items/1/Refresh", "POST")
    assert api.call_args.kwargs["ReplaceAllMetadata"] == "false"


def test_concurrent_change(tmp_path, movie):
    """在检查和写入之间的人工编辑优先。"""
    video, f, x = movie
    raw = f.read_bytes()
    f.write_bytes(raw.replace(b"<plot />", b"<plot>Edit</plot>"))
    with pytest.raises(ValueError):
        engine.commit(
            tmp_path, Mock(return_value=[x]), x, f, raw, {"plot": "abc"}, None, video
        )
    assert ET.parse(f).findtext("plot") == "Edit"


def test_dry_run(movie, monkeypatch, tmp_path):
    """试跑经过实际选库和取值逻辑，但不备份、不写回。"""
    video, nfo, item = movie
    root = tmp_path / "movies"
    root.mkdir()
    video.rename(root / video.name)
    nfo = nfo.rename(root / nfo.name)
    raw = nfo.read_bytes()
    api = Mock(
        side_effect=[
            [
                {
                    "Name": "电影",
                    "ItemId": "5",
                    "CollectionType": "movies",
                    "Locations": ["/movies"],
                }
            ],
            [item],
        ]
    )
    monkeypatch.setattr(engine, "client", lambda _: api)
    changes = engine.run(
        tmp_path, {"dry": True}, {str(root): "电影"}, [root], {}, Event().is_set
    )
    assert changes == {"1": {"plot": "A & B"}}
    assert (
        api.call_count == 2
        and nfo.read_bytes() == raw
        and not (tmp_path / "backup").exists()
    )


def test_overlap(tmp_path):
    """同一任务不可重入。"""
    with (
        engine.exclusive(tmp_path),
        pytest.raises(BlockingIOError),
        engine.exclusive(tmp_path),
    ):
        pytest.fail("并发进入任务")


def test_iqiyi(monkeypatch):
    """忽略预告和花絮。"""
    html = '<title>示例剧-电视剧</title><script>{"epsodelist":[{"order":1,"shortTitle":"示例剧第1集","subtitle":"重逢"},{"order":2,"shortTitle":"示例剧第2集预告"}]}</script>'
    monkeypatch.setattr(sources, "page", lambda _: BeautifulSoup(html, "html.parser"))
    show = {
        "Name": "示例剧",
        "ProviderIds": {"Official Website": "https://www.iqiyi.com/a_test.html"},
    }
    assert sources.iqiyi(show, 1) == {1: ("重逢", "", "")}
    assert not sources.iqiyi(show, 2)


def test_manual(monkeypatch):
    """关闭定时仍能单次试跑，立即开关在任务开始前复位。"""
    from app.plugins import episodefill

    obj = object.__new__(EpisodeFill)
    thread = Mock()
    monkeypatch.setattr(episodefill, "Thread", thread)
    monkeypatch.setattr(obj, "update_config", Mock())
    obj.init_plugin({"enabled": False, "once": True})
    assert obj.cfg["once"] is False and obj.cfg["dry"] is True
    assert not obj.get_service()
    assert thread.return_value.start.called
    obj.stop_service()
    assert obj.cancel.is_set()
