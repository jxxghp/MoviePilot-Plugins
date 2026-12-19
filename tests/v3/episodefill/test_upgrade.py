"""在临时目录模拟分集、Emby、外部来源和任务生命周期。"""

import datetime as dt
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest
from app.plugins.episodefill import EpisodeFill, engine, library, metadata, sources


@pytest.fixture
def demo(tmp_path, monkeypatch):
    root = tmp_path / "shows"
    root.mkdir()
    video = root / "E01.mkv"
    video.touch()
    side = video.with_suffix(".nfo")
    side.write_text(
        "<episodedetails><tmdbid>20</tmdbid><season>1</season><episode>1</episode><title>第1集</title></episodedetails>"
    )
    item = {
        "Id": "2",
        "SeriesId": "3",
        "Type": "Episode",
        "SeriesName": "测试剧",
        "IndexNumber": 1,
        "ParentIndexNumber": 1,
        "ProviderIds": {"Tmdb": "20"},
        "Name": "初见",
        "Overview": "Emby 现有剧情",
        "PremiereDate": "2026-12-01T10:20:00Z",
        "Path": "/shows/E01.mkv",
        "DateCreated": dt.datetime.now(dt.UTC).isoformat(),
        "ImageTags": {"Primary": "exists"},
    }

    def call(path="Items", method="GET", **kw):
        if path == "Library/VirtualFolders":
            return [
                {
                    "Name": "剧集",
                    "ItemId": "8",
                    "CollectionType": "tvshows",
                    "Locations": ["/shows"],
                }
            ]
        if method == "POST":
            return None
        return [item]

    api = Mock(side_effect=call)
    monkeypatch.setattr(engine, "client", lambda _: api)
    monkeypatch.setattr(engine.time, "sleep", lambda *_: None)

    def run(**kwargs):
        return engine.run(
            tmp_path,
            {"dry": False, **kwargs},
            {str(root): "剧集"},
            [root],
            {},
            lambda: False,
        )

    return run, side, item, api


def test_local_only(demo, monkeypatch):
    run, side, _, _ = demo
    remote = Mock()
    monkeypatch.setattr(metadata, "official", remote)
    assert run(fields=["title", "plot", "date"]) == {
        "2": {"title": "初见", "plot": "Emby 现有剧情", "date": "2026-12-01"}
    }
    assert not remote.called and ET.parse(side).findtext("aired") == "2026-12-01"
    assert not run()


def test_only_enabled_fields(demo):
    run, side, _, _ = demo
    assert run(fields=["plot"]) == {"2": {"plot": "Emby 现有剧情"}}
    assert ET.parse(side).findtext("title") == "第1集"


def test_invalid_date_and_full(demo):
    run, _, item, _ = demo
    item["DateCreated"] = "not-a-date"
    assert not run(days=7)
    assert run(kind="full")


def test_refresh_retry_only(demo, tmp_path):
    run, side, _, api = demo
    call = api.side_effect

    def timeout(path="Items", method="GET", **kw):
        if method == "POST":
            raise TimeoutError
        return call(path, method, **kw)

    api.side_effect = timeout
    assert not run()
    after = side.stat().st_mtime_ns
    assert ET.parse(side).findtext("title") == "初见"
    api.side_effect = call
    run(kind="retry")
    assert api.call_args.args == ("Items/2/Refresh", "POST")
    assert side.stat().st_mtime_ns == after and len(list(engine.backups(tmp_path))) == 1
    assert not engine.read(next(tmp_path.glob("queue*.json")))["jobs"]


@pytest.mark.parametrize("create", [False, True])
def test_restore(demo, tmp_path, create):
    run, side, _, _ = demo
    original = side.read_bytes()
    if create:
        side.unlink()
        assert not run()
    assert run(create=create)
    folder = next(engine.backups(tmp_path))[0]
    assert side.exists()
    run(kind="restore", backup=folder.name)
    if create:
        assert not side.exists()
    else:
        assert side.read_bytes() == original


def test_restore_conflict(demo, tmp_path):
    run, side, _, _ = demo
    run()
    folder = next(engine.backups(tmp_path))[0]
    side.write_bytes(side.read_bytes() + b"\n")
    with pytest.raises(ValueError):
        run(kind="restore", backup=folder.name)


def test_retry_schedule():
    now = 1000
    job = {}
    for hours in (6, 24, 72):
        job = engine.retry(job, now)
        assert job["due"] == 1000 + hours * 3600
        now = job["due"]
    assert engine.retry(job, now)["due"] == 0


def test_fallback(demo, monkeypatch):
    _, _, x, _ = demo
    x.update(Name="第1集", Overview="")
    same = "这个简介在多集重复出现，应该过滤并继续寻找其他资料。"
    monkeypatch.setattr(sources, "iqiyi", lambda *_: {})
    monkeypatch.setattr(
        sources,
        "tmdb",
        lambda *_: {1: ("The Beginning", same, ""), 2: ("End", same, "")},
    )
    guide = Mock()
    guide.return_value.episode.return_value = (
        "新标题",
        "这里是真实的第一集剧情介绍，测试启用备用数据源。",
        "",
    )
    monkeypatch.setattr(sources, "Guide", guide)
    season = metadata.Season({}, 1, "")
    for _ in range(2):
        data, labels = season.resolve(x, {"title", "plot"})
        assert data["title"] == "新标题" and data["plot"] != same
        assert set(labels.values()) == {"电视指南"}
    guide.assert_called_once()


def test_api_scope(demo, monkeypatch):
    _, _, x, _ = demo
    x.update(Name="第1集", Overview="", PremiereDate="")
    response = Mock(status_code=200)
    response.json.return_value = {
        "season_number": 1,
        "episodes": [
            {
                "season_number": 1,
                "episode_number": 1,
                "id": 20,
                "name": "第一天",
                "air_date": "2026-01-01",
            }
        ],
    }
    request = Mock()
    request.return_value.__enter__ = Mock(return_value=response)
    request.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(metadata.requests, "get", request)
    season = metadata.Season({"ProviderIds": {"Tmdb": "42"}}, 1, "fake")
    assert season.resolve(x, {"title"})[0] == {"title": "第一天"}
    assert request.call_args.args[0] == "https://api.themoviedb.org/3/tv/42/season/1"
    assert request.call_args.kwargs["allow_redirects"] is False
    x["ProviderIds"] = {"Tmdb": "21"}
    assert season.resolve(x, {"date"})[0] == {}


def test_pages(monkeypatch):
    session = Mock()
    monkeypatch.setattr(library.requests, "Session", lambda: session)
    session.request.return_value.status_code = 200
    session.request.return_value.json.side_effect = [
        {"Items": [{"Id": str(i)}], "TotalRecordCount": 3} for i in range(3)
    ]
    api = library.client({"host": "https://example.invalid", "apikey": "fake"})
    assert [x["Id"] for x in api()] == ["0", "1", "2"]
    assert [
        c.kwargs["params"]["StartIndex"] for c in session.request.call_args_list
    ] == [0, 1, 2]


def test_form_and_actions(tmp_path, monkeypatch):
    obj = object.__new__(EpisodeFill)
    monkeypatch.setattr(obj, "get_data_path", lambda: tmp_path)
    monkeypatch.setattr(obj, "options", lambda: ({}, {}))
    obj.init_plugin({"enabled": True, "auto": True})
    assert obj.get_form()[1]["create"] is False
    assert all(r["auth"] == "bear" and r["methods"] == ["POST"] for r in obj.get_api())
    assert obj.get_page()
    obj.on_transfer(
        Mock(event_data={"transferinfo": {"target_item": {"storage": "local"}}})
    )
    assert obj.arrival > 0
    assert "EpisodeFillQueue" in {s["id"] for s in obj.get_service()}
    cancel = obj.cancel
    obj.api_stop()
    assert cancel.is_set() and not obj.cancel.is_set()
    obj.stop_service()


def test_incremental(demo):
    run, _, _, api = demo
    run(kind="scheduled")
    call = api.side_effect

    def stream(*args, **kw):
        if kw.get("stream"):

            def rows():
                yield {"Id": "7", "Type": "Episode", "DateCreated": "2020-01-01"}
                pytest.fail("不应继续请求旧分集")

            return rows()
        return call(*args, **kw)

    api.side_effect = stream
    assert not run(kind="scheduled")


def test_images_and_rollback(demo, monkeypatch, tmp_path):
    run, side, item, api = demo
    item["ImageTags"] = {}
    call = api.side_effect

    def show(*args, **kwargs):
        if kwargs.get("IncludeItemTypes") == "Series":
            return [{"Id": "3", "Name": "示例", "ProviderIds": {"Tmdb": "5"}}]
        return call(*args, **kwargs)

    api.side_effect = show
    monkeypatch.setattr(
        metadata.Season, "resolve", lambda *_: ({"image": b"photo"}, {"image": "示例"})
    )
    original = side.read_bytes()
    run(fields=["image"])
    thumb = side.with_name("E01-thumb.jpg")
    assert thumb.read_bytes() == b"photo" and side.read_bytes() == original
    folder = next(engine.backups(tmp_path))[0]
    run(kind="restore", backup=folder.name)
    assert not thumb.exists() and side.read_bytes() == original


def test_retention_scope(demo, tmp_path, monkeypatch):
    run, side, _, _ = demo
    run()
    folder, info = next(engine.backups(tmp_path))
    monkeypatch.setattr(engine.time, "time", lambda: folder.stat().st_mtime + 90000)
    engine.cleanup(tmp_path, 1, "another", [side.parent])
    assert folder.exists()
    engine.cleanup(tmp_path, 0, info["server"], [side.parent])
    assert folder.exists()
    monkeypatch.undo()
    import os

    os.utime(folder, (1, 1))
    engine.cleanup(tmp_path, 1, info["server"], [side.parent])
    assert not folder.exists()


def test_no_following_redirect(monkeypatch):
    fake = Mock()
    fake.return_value.__enter__ = Mock(return_value=Mock(status_code=302))
    fake.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(metadata.requests, "get", fake)
    assert not metadata.official({"ProviderIds": {"Tmdb": "1"}}, None, "fake")
    fake.assert_called_once()
    assert not fake.call_args.kwargs["allow_redirects"]


def test_protect_new_edited_title(demo):
    run, side, item, api = demo
    old = side.read_bytes()
    call = api.side_effect
    api.side_effect = lambda *a, **k: (
        [dict(item, Name="人工修订")] if "Ids" in k else call(*a, **k)
    )
    assert not run()
    assert side.read_bytes() == old


def test_stop_and_no_creation(demo, tmp_path):
    run, side, _, _ = demo
    side.unlink()
    run(dry=True, create=True)
    assert not side.exists()
    assert not (tmp_path / "backup").exists()
    assert not list(tmp_path.glob("queue*.json"))
