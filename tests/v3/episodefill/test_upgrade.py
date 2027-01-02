"""在临时目录模拟分集、Emby、外部来源和任务生命周期。"""

import datetime as dt
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest
import requests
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
    assert engine.retry(job, now)["due"] == now + 7 * 86400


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
                "show_id": 42,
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
    monkeypatch.setattr(requests, "request", request)
    season = metadata.Season({"ProviderIds": {"Tmdb": "42"}}, 1, "fake")
    assert season.resolve(x, {"title"})[0] == {"title": "第一天"}
    assert request.call_args.args[1] == "https://api.themoviedb.org/3/tv/42/season/1"
    assert request.call_args.kwargs["allow_redirects"] is False
    x["ProviderIds"] = {"Tmdb": "21"}
    assert season.resolve(x, {"date"})[0] == {}


def test_pages(monkeypatch):
    session = Mock()
    monkeypatch.setattr(library, "RequestUtils", lambda **kw: session)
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
    monkeypatch.setattr(requests, "request", fake)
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


def plugin(tmp_path, monkeypatch, cfg=None):
    obj = object.__new__(EpisodeFill)
    root = tmp_path / "shows"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(
        obj, "options", lambda: ({str(root): "剧集"}, {"home": {"host": "test"}})
    )
    monkeypatch.setattr(obj, "get_data_path", lambda: tmp_path)
    monkeypatch.setattr(obj, "update_config", Mock())
    obj.init_plugin({"libraries": [str(root)], "enabled": True, **(cfg or {})})
    return obj


def test_scheduler_contract(tmp_path, monkeypatch):
    p = plugin(tmp_path, monkeypatch, {"fullcron": "0 5 * * sun"})
    run = Mock(return_value={})
    monkeypatch.setattr(engine, "run", run)
    for s in p.get_service():
        if s["id"] == "EpisodeFillQueue":
            continue
        s["func"](**s.get("func_kwargs", {}))
        assert run.call_args.args[1]["kind"] == s["id"].removeprefix("EpisodeFill")
        assert "kind" not in s.get("kwargs", {})
    assert run.call_count == 2


@pytest.mark.parametrize("preset,days,auto", [("recent", 14, True), ("all", 0, False)])
def test_presets(tmp_path, monkeypatch, preset, days, auto):
    p = plugin(tmp_path, monkeypatch, {"preset": preset})
    assert (
        p.cfg["days"] == days and p.cfg["incremental"] == auto and p.cfg["auto"] == auto
    )
    assert p.cfg["preset"] == "custom" and p.cfg["dry"]
    form, defaults = p.get_form()
    assert (
        defaults["libraries"] == [str(tmp_path / "shows")]
        and defaults["server"] == "home"
    )
    assert "高级设置" in str(form)


def test_transfer_batch(tmp_path, monkeypatch):
    p = plugin(tmp_path, monkeypatch, {"auto": True})
    paths = [str(tmp_path / "shows" / f"{n}.mkv") for n in [1, 2, 1]]
    for path in paths:
        p.on_transfer(
            Mock(
                event_data={
                    "transferinfo": {"target_item": {"path": path, "type": "file"}}
                }
            )
        )
    p.arrival = 1
    call = Mock(return_value=True)
    monkeypatch.setattr(p, "execute", call)
    p.tick()
    assert set(call.call_args.kwargs["cfg"]["_paths"]) == set(paths)
    assert not p.transfers


def test_targeted_transfer(demo):
    run, side, _, _ = demo
    assert not run(kind="transfer", _paths=[str(side.with_name("other.mkv"))])
    assert run(kind="transfer", _paths=[str(side.with_suffix(".mkv"))])


def test_season_traditional(demo, monkeypatch):
    _, _, item, _ = demo
    item.update(Name="第1集", Overview="")

    def api(show, num, key, language):
        return {
            1: (
                "第1集",
                "這是具備足夠長度的一段中文簡介，描述真實的劇情發展。",
                "",
                "",
                "20",
            )
            if language == "zh-TW"
            else ("初见", "", "", "", "20")
        }

    monkeypatch.setattr(metadata, "official", api)
    s = metadata.Season({"ProviderIds": {"Tmdb": "1"}}, 1, "key")
    data, labels = s.resolve(item, {"title", "plot"})
    assert data["title"] == "初见" and "剧情发展" in data["plot"]
    assert labels == {"title": "TMDB API", "plot": "TMDB 繁中"}


def test_alias_simplification():
    assert "电视剧" in sources.aliases({"Name": "電視劇", "OriginalTitle": "Drama"})


def test_catalog(tmp_path, monkeypatch):
    from app.plugins.episodefill import catalog

    clock = Mock(return_value=123456)
    monkeypatch.setattr(catalog.time, "time", clock)
    fetch = Mock(return_value={1: ["a", "b", ""]})
    c = catalog.Catalog(tmp_path)
    c.get("a", "1", fetch)
    other = catalog.Catalog(tmp_path)
    assert other.get("a", "1", fetch) == fetch.return_value
    assert fetch.call_count == 1
    clock.return_value += 15000
    other.get("a", "1", fetch)
    assert fetch.call_count == 2
    bad = Mock(side_effect=TimeoutError)
    for _ in range(4):
        c.get("b", "1", bad)
    assert bad.call_count == 3 and c.counts["b"]["paused"] == 1
    clock.return_value += 901
    assert c.get("b", "1", fetch) == fetch.return_value


def test_queue_retry_tiers():
    now = dt.datetime.now(dt.UTC).timestamp()
    j = {"count": 3, "first": now - 4 * 86400}
    new = {"PremiereDate": dt.datetime.now(dt.UTC).date().isoformat()}
    assert engine.retry(j, now, item=new)["due"] == now + 86400
    assert engine.retry(j, now, "分集编号不符", item=new)["due"] == now + 604800
    assert engine.retry({}, now, "网络异常")["due"] == now + 900


def test_group_actions(tmp_path, monkeypatch):
    p = plugin(tmp_path, monkeypatch)
    q = p.context()[-1]
    engine.save(
        q,
        {
            "jobs": {
                "2": {"group": "3", "name": "甲", "due": 1},
                "4": {"group": "5", "name": "乙", "due": 1, "refresh": True},
            }
        },
    )
    assert "甲" in str(p.get_page())
    assert not p.api_group("5", "ignore").success
    assert p.api_group("3", "ignore").success
    assert list(engine.read(q)["jobs"]) == ["4"]
    assert p.api_group("3", "resume").success and not engine.read(q)["ignored"]


def test_one_group_and_dry_stats(demo, tmp_path):
    run, _, item, _ = demo
    run(dry=True)
    assert not (tmp_path / "totals.json").exists()
    q = tmp_path / ("queue-" + engine.scope_id({}, [tmp_path / "shows"]) + ".json")
    engine.save(q, {"jobs": {item["Id"]: {"group": "3", "due": 0}}})
    assert engine.due(tmp_path, engine.scope_id({}, [tmp_path / "shows"]))
    assert not run(kind="retry", _group="4")
    assert run(kind="retry", _group="3")
    assert engine.read(tmp_path / "totals.json")["total"] == 1


def test_approval_and_connectivity(tmp_path, monkeypatch):
    p = plugin(tmp_path, monkeypatch)
    assert not p.api_prepare("123").success
    assert not p.api_restore("123").success
    monkeypatch.setattr(
        engine,
        "client",
        lambda _: lambda path: [{"CollectionType": "tvshows", "Locations": ["/shows"]}],
    )
    monkeypatch.setattr(metadata, "check_api", lambda _: True)
    assert p.api_check().success


def test_external_proxy(monkeypatch):
    proxy = {"https": "http://localhost:12345"}
    monkeypatch.setattr(sources, "settings", Mock(PROXY=proxy))
    fake = Mock()
    resp = Mock(status_code=200)
    resp.iter_content.return_value = [b"<html></html>"]
    resp.json.return_value = {"images": {"abc": 1}}
    resp.raw.read.return_value = b"\xff\xd8" + b"x" * 3200 + b"\xff\xd9"
    fake.return_value.__enter__ = Mock(return_value=resp)
    fake.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(requests, "request", fake)
    assert metadata.check_api("fake")
    metadata.official({"ProviderIds": {"Tmdb": "123"}}, 1, "fake")
    sources.page("https://www.tvzn.com/")
    sources.picture("https://image.tmdb.org/t/p/w780/aa.jpg")
    assert fake.call_count == 4
    assert all(
        c.kwargs["proxies"] == proxy and not c.kwargs["allow_redirects"]
        for c in fake.call_args_list
    )
    assert all(not c.kwargs["params"] for c in fake.call_args_list[2:])
    with pytest.raises(ValueError):
        sources.external_get(
            "https://example.invalid", params={"api_key": "fake"}, timeout=1
        )
    sources.settings.PROXY = None
    sources.page("https://www.tvzn.com/")
    assert fake.call_args.kwargs["proxies"] is None


def test_proxy_failure_never_retries_direct(monkeypatch):
    get = Mock(side_effect=requests.exceptions.ProxyError)
    monkeypatch.setattr(requests, "request", get)
    monkeypatch.setattr(
        sources, "settings", Mock(PROXY={"https": "http://localhost:12345"})
    )
    with pytest.raises(requests.exceptions.ProxyError):
        sources.page("https://www.tvzn.com/")
    assert (
        get.call_count == 1
        and get.call_args.kwargs["proxies"] == sources.settings.PROXY
    )


def test_emby_uses_mp_default(monkeypatch):
    factory = Mock()
    monkeypatch.setattr(library, "RequestUtils", factory)
    client = library.client({"host": "https://example.invalid", "apikey": "fake"})
    r = factory.return_value.request
    r.return_value.status_code = 200
    r.return_value.json.return_value = []
    client("Library/VirtualFolders")
    client("Items/1/Refresh", "POST")
    factory.assert_called_once_with(verify=True)
    for call in r.call_args_list:
        assert "proxies" not in call.kwargs and not call.kwargs["allow_redirects"]
        assert call.kwargs["headers"]["X-Emby-Token"] == "fake"
    assert len(r.call_args_list) == 2


def test_id_conflict_stops_fallback(demo, monkeypatch):
    run, side, item, api = demo
    item["Name"] = "第1集"
    before = side.read_bytes()
    call = api.side_effect

    def series(*args, **kw):
        if kw.get("IncludeItemTypes") == "Series":
            return [{"Id": "3", "Name": "示例", "ProviderIds": {"Tmdb": "42"}}]
        return call(*args, **kw)

    api.side_effect = series
    monkeypatch.setattr(
        metadata, "official", lambda *_: {1: ("错位标题", "", "", "", "999")}
    )
    fallback = Mock(return_value={1: ("无编号标题", "", "")})
    for name in ("iqiyi", "tmdb", "Guide"):
        monkeypatch.setattr(sources, name, fallback)
    assert not run(fields=["title", "plot"], _key="fake")
    fallback.assert_not_called()
    assert side.read_bytes() == before
    assert (
        engine.read(next(side.parents[1].glob("queue-*.json")))["jobs"]["2"]["reason"]
        == "分集编号不符"
    )


@pytest.mark.parametrize("lang", ["zh-TW", "zh-HK"])
def test_plot_normalized_before_count(demo, monkeypatch, lang):
    _, _, item, _ = demo
    item["Overview"] = ""
    plot = "這是所有集數重複使用的一段整季介紹，沒有單集劇情。"

    def official(*args):
        return (
            {1: ("", plot, "", "", "20"), 2: ("", plot, "", "", "21")}
            if args[-1] == lang
            else {}
        )

    monkeypatch.setattr(metadata, "official", official)
    for name in ("iqiyi", "tmdb", "Guide"):
        monkeypatch.setattr(sources, name, lambda *_: {})
    season = metadata.Season({"Name": "示例", "ProviderIds": {"Tmdb": "42"}}, 1, "fake")
    assert season.resolve(item, {"plot"}) == ({}, {})


def test_image_retry_after_partial_write(demo, tmp_path, monkeypatch):
    run, side, item, api = demo
    item["ImageTags"] = {}
    call = api.side_effect

    def series(*args, **kw):
        if kw.get("IncludeItemTypes") == "Series":
            return [{"Id": "3", "Name": "示例", "ProviderIds": {"Tmdb": "42"}}]
        return call(*args, **kw)

    api.side_effect = series

    def resolve(self, x, missing):
        values = {"title": "初见", "image": b"pic"}
        return {k: values[k] for k in missing}, dict.fromkeys(missing, "测试")

    monkeypatch.setattr(metadata.Season, "resolve", resolve)
    with monkeypatch.context() as mp:
        mp.setattr(engine, "exclusive_write", Mock(side_effect=OSError("disk")))
        assert not run(fields=["title", "image"])
    q = next(tmp_path.glob("queue-*.json"))
    job = engine.read(q)["jobs"]["2"]
    assert job["remaining"] and job["missing"] == ["image"]
    assert job["reason"] == "剧照写入失败"
    after = side.stat().st_mtime_ns
    run(kind="retry", fields=["title", "image"])
    assert side.with_name("E01-thumb.jpg").read_bytes() == b"pic"
    assert after == side.stat().st_mtime_ns
    assert not engine.read(q)["jobs"]


def test_dry_queue_count(demo, tmp_path):
    run, side, _, _ = demo
    q = tmp_path / ("queue-" + engine.scope_id({}, [side.parent]) + ".json")
    engine.save(q, {"jobs": {"2": {"due": 0, "group": "3"}}})
    before = q.read_bytes()
    assert run(kind="retry", dry=True, fields=["title"])
    assert engine.read(tmp_path / "progress.json")["pending"] == 1
    assert q.read_bytes() == before


def test_transfer_limit_requeues(demo, tmp_path, monkeypatch):
    _, side, item, api = demo
    p = plugin(
        tmp_path,
        monkeypatch,
        {"limit": 1, "fields": ["title"], "dry": False, "retry": False},
    )
    rows = []
    for n in range(1, 7):
        video = side.with_name(f"E{n:02}.mkv")
        video.touch()
        video.with_suffix(".nfo").write_bytes(side.read_bytes())
        rows.append({**item, "Id": str(n), "Path": "/shows/" + video.name})
        p.transfers[str(video)] = 0
    call = api.side_effect

    def batch(*args, **kw):
        if kw.get("stream"):
            return rows
        if "Ids" in kw:
            return [rows[int(kw["Ids"]) - 1]]
        return call(*args, **kw)

    api.side_effect = batch
    for n in range(1, 7):
        p.arrival = 1
        p.tick()
        assert len(p.transfers) == 6 - n
        assert ET.parse(side.with_name(f"E{n:02}.nfo")).findtext("title") == "初见"


def test_image_failure_has_separate_stats(demo, monkeypatch):
    _, _, item, _ = demo
    season = metadata.Season({"Name": "示例", "ProviderIds": {"Tmdb": "42"}}, 1, "fake")
    monkeypatch.setattr(metadata, "official", lambda *_: {1: ("", "", "url", "", "20")})
    for name in ("iqiyi", "tmdb", "Guide"):
        monkeypatch.setattr(sources, name, lambda *_: {})
    monkeypatch.setattr(
        sources, "picture", Mock(side_effect=requests.Timeout("private"))
    )
    assert season.resolve(item, {"image"}) == ({}, {})
    assert season.reason == "网络异常"
    assert season.catalog.counts["TMDB API剧照"]["errors"] == 1


def test_upgrade_arrival(tmp_path, monkeypatch):
    old = {"days": 30, "cron": "0 3 * * *", "dry": False, "limit": 100}
    p = plugin(tmp_path, monkeypatch, old)
    assert p.cfg["auto"] and p.cfg["limit"] == 100 and not p.cfg["dry"]
    p.update_config.assert_called_once()
    p.init_plugin({**p.cfg, "auto": False})
    assert not p.cfg["auto"]
    p.update_config.assert_called_once()


@pytest.mark.parametrize(
    "target,season,episode",
    [("", 1, 1), ("甲|乙", 1, None), ("甲", "", 2), ("甲", 0, 1), ("甲", 1, -1)],
)
def test_invalid_scope(demo, target, season, episode):
    run, _side, _, api = demo
    with pytest.raises(ValueError):
        run(target=target, season=season, episode=episode)
    api.assert_not_called()


def test_episode_filter_stats(demo, tmp_path):
    run, _side, _, _ = demo
    assert not run(target="测试剧", season=2)
    assert not run(target="测试剧", season=1, episode=2)
    assert run(target="测试剧", season="01", episode="1", dry=True)
    assert engine.read(tmp_path / "totals.json")["attempts"] == 0
    assert run(target="测试剧", season="01", episode="1")
    stats = engine.read(tmp_path / "totals.json")
    assert stats["attempts"] == stats["complete"] == 1
    assert stats["sources"]["Emby"]["written"] == 2


def test_previous_queue(demo, tmp_path):
    run, side, _item, _ = demo
    q = tmp_path / ("queue-" + engine.scope_id({}, [side.parent]) + ".json")
    old = {"group": "3", "due": 9999999999, "count": 5}
    engine.save(q, {"jobs": {"2": old}})
    assert not run(kind="full")
    assert engine.read(q)["jobs"]["2"] == {**old, "season": 1, "episode": 1}
    assert run(kind="retry", _group="3")


def test_stagger():
    jobs = {str(i): {"due": 1, "group": str(i % 15)} for i in range(279)}
    jobs["278"]["refresh"] = True
    jobs["279"] = {"due": 2}
    first = engine.retry_batch(jobs, 1)
    assert len(first) == 24 and "278" in first and "279" not in first
    deadlines = {
        engine.retry(
            {"count": 5, "reason": "暂无独立标题"},
            1,
            "暂无独立标题",
            item={"SeriesId": str(i)},
        )["due"]
        for i in range(15)
    }
    assert len(deadlines) > 10 and min(deadlines) >= 28 * 86400


def test_details():
    from app.plugins.episodefill import dashboard

    data = dashboard.view(
        {"attempts": 4, "complete": 3},
        {
            "jobs": {
                "42": {
                    "season": 2,
                    "episode": 3,
                    "due": 1,
                    "missing": ["title"],
                    "reason": "暂无独立标题",
                }
            }
        },
        "Asia/Shanghai",
    )
    assert all(k in str(data) for k in ("75.0%", "S02E03", "标题", "暂无独立标题"))


def test_cover_fallback(demo, monkeypatch):
    _, _, item, _ = demo
    s = metadata.Season({"ProviderIds": {"Tmdb": "11"}}, 1, "test")
    url = "https://image.tmdb.org/t/p/w780/demo.jpg"
    monkeypatch.setattr(metadata, "official", lambda *_: {1: ("", "", url, "", "20")})
    fetch = Mock(side_effect=[ValueError("HTTP 404"), b"jpg"])
    monkeypatch.setattr(sources, "picture", fetch)
    assert s.resolve(item, {"image"})[0] == {"image": b"jpg"}
    assert [c.args[0] for c in fetch.call_args_list] == [url, url.replace("780", "300")]


def test_album_links(monkeypatch):
    from bs4 import BeautifulSoup

    show = {
        "Name": "测试",
        "ExternalUrls": [{"Url": "https://m.iqiyi.com/a_demo.html?abc=1"}],
    }
    assert sources.album(show, 1) == "https://www.iqiyi.com/a_demo.html"
    html = '<title>测试-电视剧</title><script>{"episodeList":[null,{"order":"1","shortTitle":"测试第1集","subtitle":"归来"}]}</script>'
    monkeypatch.setattr(sources, "page", lambda _: BeautifulSoup(html, "html.parser"))
    assert sources.iqiyi(show, 1)[1][0] == "归来"
    show["ExternalUrls"].append({"Url": "https://www.iqiyi.com/a_other.html"})
    assert not sources.album(show, 1)


def test_backoff_reset():
    job = engine.retry({"count": 9, "reason": "网络异常"}, 100, "暂无独立标题")
    assert job["due"] == 100 + 7 * 86400 and job["title_retries"] == 1
    assert engine.retry(job, 200, "网络异常")["title_retries"] == 0


def test_same_title_different_series(demo):
    run, side, item, api = demo
    call = api.side_effect

    def items(path="Items", **kw):
        if path == "Items":
            return [item, {**item, "SeriesId": "33", "Id": "44"}]
        return call(path, **kw)

    api.side_effect = items
    before = side.read_bytes()
    with pytest.raises(ValueError, match="同名剧"):
        run(target="测试剧", season=1)
    assert side.read_bytes() == before


@pytest.mark.parametrize("phase,action", [("已结束", "retry"), ("补全中", "stop")])
def test_task_actions_spacing(tmp_path, monkeypatch, phase, action):
    p = plugin(tmp_path, monkeypatch)
    engine.save(tmp_path / "progress.json", {"phase": phase, "total": 8, "done": 4})
    (tmp_path / "history.log").write_text("完成\n")
    page = p.get_page()
    header = page[0]["content"]
    buttons = header[-1]
    assert {"d-flex", "flex-wrap", "ga-3", "my-4"} <= set(
        buttons["props"]["class"].split()
    )
    assert [v["events"]["click"]["api"] for v in buttons["content"]] == [
        "plugin/EpisodeFill/" + action,
        "plugin/EpisodeFill/check",
    ]
    bars = [v for v in header if v["component"] == "VProgressLinear"]
    assert [v["props"]["modelValue"] for v in bars] == (
        [50] if action == "stop" else []
    )
    assert "运行日志" in str(page[-2]) and page[-2]["component"] == "VExpansionPanels"


def test_due_batches_keep_future_jobs(demo, tmp_path):
    """连续两轮只处理已到期条目，下一轮不重复提交。"""
    run, side, item, api = demo
    queue = tmp_path / ("queue-" + engine.scope_id({}, [side.parent]) + ".json")
    rows = {}
    jobs = {}
    for n in range(1, 27):
        video = side.with_name(f"E{n:02}.mkv")
        video.touch()
        video.with_suffix(".nfo").write_bytes(side.read_bytes())
        rows[str(n)] = {**item, "Id": str(n), "Path": "/shows/" + video.name}
        jobs[str(n)] = {"group": "3", "due": 0 if n <= 25 else 9999999999}
    engine.save(queue, {"jobs": jobs})
    call = api.side_effect

    def items(*args, **kwargs):
        if "Ids" in kwargs:
            return [rows[k] for k in kwargs["Ids"].split(",")]
        return call(*args, **kwargs)

    api.side_effect = items
    first = run(kind="due", fields=["title"])
    second = run(kind="due", fields=["title"])
    assert len(first) == 24 and len(second) == 1
    assert set(first).isdisjoint(second)
    assert not run(kind="due", fields=["title"])
    assert engine.read(queue)["jobs"] == {"26": jobs["26"]}
    totals = engine.read(tmp_path / "totals.json")
    assert (
        totals["attempts"]
        == totals["complete"]
        == totals["sources"]["Emby"]["written"]
        == 25
    )


def bare_episode(demo, monkeypatch, filename="示例 - S01E01"):
    run, side, item, api = demo
    side.with_suffix(".mkv").rename(side.with_name(filename + ".mkv"))
    side = side.rename(side.with_name(filename + ".nfo"))
    side.write_text(side.read_text().replace("<tmdbid>20</tmdbid>", ""))
    item.update(
        Path="/shows/" + filename + ".mkv",
        ProviderIds={},
        Name="第 1 集",
        Overview="",
        PremiereDate="",
    )
    call = api.side_effect

    def lookup(*args, **kw):
        if kw.get("IncludeItemTypes") == "Series":
            return [{"Id": "3", "Name": "示例", "ProviderIds": {"Tmdb": "42"}}]
        return call(*args, **kw)

    api.side_effect = lookup
    official = Mock(
        return_value={
            1: (
                "独立中文标题",
                "这是一段用于交叉验证剧集和编号的中文剧情介绍。",
                "",
                "2026-12-07",
                "20",
            )
        }
    )
    monkeypatch.setattr(metadata, "official", official)
    for key in ("tmdb", "Guide", "iqiyi"):
        monkeypatch.setattr(
            sources, key, Mock(side_effect=AssertionError("不得降级到网页"))
        )
    return run, side, item, api, official


def test_episode_without_id_round_trip(demo, monkeypatch):
    run, side, item, api, official = bare_episode(demo, monkeypatch)
    before = side.read_bytes()
    assert run(_key="fake", fields=["title", "plot", "date"], dry=True)
    assert before == side.read_bytes()
    assert run(_key="fake", fields=["title", "plot", "date"])
    root = ET.parse(side)
    assert root.findtext("title") == "独立中文标题"
    assert root.findtext("aired") == "2026-12-07"
    assert root.findtext("plot").startswith("这是一段")
    assert root.findtext("tmdbid") is None
    token = next(engine.backups(side.parents[1]))[0].name
    run(kind="restore", backup=token)
    assert side.read_bytes() == before


@pytest.mark.parametrize(
    "variant",
    [
        "no_key",
        "no_record",
        "conflict",
        "wrong_season",
        "multi",
        "locked",
        "changed_parent",
        "nfo_conflict",
    ],
)
def test_missing_id_protection(demo, monkeypatch, variant):
    filename = {"wrong_season": "示例 S02E01", "multi": "示例 S01E01E02"}.get(
        variant, "示例 S01E01"
    )
    run, side, item, api, official = bare_episode(demo, monkeypatch, filename)
    if variant == "no_record":
        official.return_value = {}
    if variant == "conflict":
        item["ProviderIds"] = {"Tmdb": "99"}
    if variant == "locked":
        item["LockData"] = True
    if variant == "nfo_conflict":
        item["ProviderIds"] = {"Tmdb": "20"}
        side.write_text(
            side.read_text().replace("<title>", "<tmdbid>99</tmdbid><title>")
        )
    if variant == "changed_parent":
        lookup = api.side_effect

        def changed(*args, **kw):
            if kw.get("Fields") == "ProviderIds":
                return [{"Id": "3", "ProviderIds": {"Tmdb": "99"}}]
            return lookup(*args, **kw)

        api.side_effect = changed
    before = side.read_bytes()
    assert not run(_key="" if variant == "no_key" else "fake", fields=["title"])
    assert side.read_bytes() == before
    if variant == "nfo_conflict":
        assert (
            "Emby 与 NFO 分集编号不符" in (side.parents[1] / "history.log").read_text()
        )


@pytest.mark.parametrize("show_id,repeat", [(12, False), (42, True), (None, False)])
def test_official_rejects_ambiguous_episode(monkeypatch, show_id, repeat):
    response = Mock(status_code=200)
    row = dict(show_id=show_id, season_number=1, episode_number=1, id=20)
    response.json.return_value = {
        "season_number": 1,
        "episodes": [row] * (2 if repeat else 1),
    }
    request = Mock()
    request.return_value.__enter__ = Mock(return_value=response)
    request.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(sources, "external_get", request)
    assert metadata.official({"ProviderIds": {"Tmdb": "42"}}, 1, "test") == {}


def test_missing_episode_respects_local_fields(demo, monkeypatch):
    run, side, item, _, official = bare_episode(demo, monkeypatch)
    item["Name"] = "保留本地标题"
    assert run(_key="fake", fields=["title"])
    official.assert_called_once()
    assert ET.parse(side).findtext("title") == "保留本地标题"


def test_placeholder_and_out_of_range(demo, monkeypatch, tmp_path):
    run, side, item, _, api = bare_episode(demo, monkeypatch)
    item["ProviderIds"] = {"Tmdb": "None"}
    side.write_text(side.read_text().replace("<title>", "<tmdbid>None</tmdbid><title>"))
    api.return_value = {2: ("候选", "剧情", "", "2026-01-01", "42", 45)}
    before = side.read_bytes()
    assert not run(_key="fake", fields=["title"])
    assert side.read_bytes() == before
    assert "季集错位" in next(tmp_path.glob("preview-*.json")).read_text()


def test_version_evidence():
    item = dict(
        IndexNumber=31,
        Name="独立片名",
        Path="/example.mkv",
        PremiereDate="2026-01-01",
        RunTimeTicks=45 * 600000000,
    )
    rows = {1: ("独立片名", "", "", "2026-01-01", "123", 45)}
    assert "候选第 1 集" in engine.review.compare(item, rows)
    item["IndexNumber"] = 1
    assert not engine.review.compare(item, rows)
    item["RunTimeTicks"] *= 2
    assert "时长" in engine.review.compare(item, rows)


def test_manual_series(demo, monkeypatch):
    run, side, item, _, official = bare_episode(demo, monkeypatch)
    assert run(mapping="3=125", _key="test", fields=["title"])
    assert official.call_args.args[0]["ProviderIds"]["Tmdb"] == "125"
    assert ET.parse(side).findtext("title") == "独立中文标题"
    for mapping in ("3=4\n3=5", "3=0", "bad"):
        with pytest.raises(ValueError):
            engine.review.mappings(mapping)


def test_delayed_cleanup_and_priority():
    jobs = {
        "2": {"group": "12", "season": 1, "episode": 1, "due": 1000},
        "5": {"refresh": True, "due": 1},
        "8": {"due": 4},
    }
    state = {}
    engine.review.prioritize(jobs, "12", 1, {1: ["a"]}, state, 100)
    engine.review.prioritize(jobs, "12", 1, {1: ["b"]}, state, 200)
    assert jobs["2"]["priority"] and jobs["2"]["due"] < 200
    assert engine.retry_batch(jobs, 200, 2) == {"2", "5"}
    api = Mock(return_value=[])
    assert not engine.review.reconcile(jobs, {"2"}, 100, api)
    assert not engine.review.reconcile(jobs, {"2"}, 600, api)
    assert engine.review.reconcile(jobs, {"2"}, 90000, api) == ["8"]
    assert set(jobs) == {"2", "5"}
    assert (
        engine.retry({"count": 6, "reason": "暂无匹配资料"}, 1)["due"] == 1 + 28 * 86400
    )


def test_batch_restore_and_verify(demo, tmp_path):
    run, side, item, api = demo
    before = side.read_bytes()
    run()
    folder, data = next(engine.backups(tmp_path))
    run(kind="verify")
    assert engine.read(tmp_path / "progress.json")["failed"] == 0
    args = dict(kind="batch", _batch=data["batch"], _tokens=[folder.name])
    with pytest.raises(ValueError):
        run(**args, dry=True)
    after = side.read_bytes()
    side.write_bytes(after + b"\n")
    with pytest.raises(ValueError):
        run(**args)
    side.write_bytes(after)
    run(**args)
    assert side.read_bytes() == before


def test_inventory_cache_invalidation(demo, tmp_path, monkeypatch):
    run, side, item, _ = demo
    side.write_text(side.read_text().replace("第1集", "自定标题"))
    run(fields=["title"])
    q = engine.read(next(tmp_path.glob("queue-*.json")))
    assert q["inventory"]["3"]["total"] == 1
    run(fields=["title"])
    assert engine.read(tmp_path / "progress.json")["cached"] == 1
    side.write_text(side.read_text().replace("自定标题", "第1集"))
    assert run(fields=["title"])
    assert "初见" in next(tmp_path.glob("preview-*.json")).read_text()


def test_group_pause_and_filter(tmp_path, monkeypatch):
    p = plugin(
        tmp_path,
        monkeypatch,
        {"dry": False, "query": "S02E01", "filter_field": "title"},
    )
    _, _, _, q = p.context()
    job = dict(
        group="3", season=2, episode=1, missing=["title"], reason="季集错位", due=0
    )
    engine.save(q, {"jobs": {"11": job, "12": {**job, "episode": 2}}})
    assert p.api_group("3", "pause").success
    assert not p.api_single("filtered").success
    assert p.api_group("3", "unpause").success
    assert "筛选结果 · 1" in str(p.get_page())
    assert list(
        engine.review.filtered(engine.read(q)["jobs"], "S02E02", "conflict")
    ) == ["12"]


def test_duplicate_report():
    rows = {i: {"series": True, "name": "重名剧"} for i in ("2", "3")}
    assert engine.review.duplicates(rows) == ["疑似重复剧集：重名剧 · Emby 2 / 3"]
