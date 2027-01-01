"""隔离的 MoviePilot 事务 + 本地文件系统 + 模拟 Plex 传输层。"""

import asyncio
import json
import os
from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest
from app.chain.download import DownloadChain
from app.chain.media import MediaChain
from app.db.models.downloadhistory import DownloadFiles, DownloadHistory
from app.db.models.subscribe import Subscribe
from app.db.models.subscribehistory import SubscribeHistory
from app.db.models.transferhistory import TransferHistory
from app.db.oper.subscribe import SubscribeOper
from app.db.session import get_session_factory
from app.plugins.watchedcleanup import WatchedCleanup, engine, moviepilot, storage, views
from app.plugins.watchedcleanup.engine import Cleanup, Journal
from app.plugins.watchedcleanup.evidence import completed, selection
from app.plugins.watchedcleanup.moviepilot import MoviePilot
from app.plugins.watchedcleanup.storage import Blocked
from app.schemas.types import MediaType
from app.sdk.services import MediaServerHelper
from plexapi.video import Episode


def video(index, filename, played=True):
    """使用真实 PlexAPI 分集解析，未看完的条目只带非零续播位置。"""
    node = ET.Element(
        "Video",
        type="episode",
        parentIndex="1",
        index=str(index),
        ratingKey=str(index + 100),
        grandparentRatingKey="80",
        librarySectionID="5",
        key=f"/library/metadata/{index + 100}",
        viewCount="1" if played else "0",
        viewOffset="0" if played else "50000",
    )
    ET.SubElement(ET.SubElement(node, "Media"), "Part", file="/plex/" + filename)
    return Episode(Mock(), node, initpath=node.get("key"))


@pytest.fixture
def setup(tmp_path, db, monkeypatch):
    base = tmp_path.resolve()
    library, download, journal = (base / name for name in ("library", "download", "journal"))
    managed_download = base / "managed-download"
    for root in library, download, journal, managed_download:
        root.mkdir()
    identity = dict(type="电视剧", media_source="themoviedb", media_id="925")
    sub = db.add(
        Subscribe(
            name="星海",
            username="tester",
            state="R",
            season=1,
            start_episode=1,
            total_episode=5,
            lack_episode=1,
            note=[],
            filter="keep",
            **identity,
        )
    )
    sid = sub.id
    system = NS(
        get=lambda _: [
            {
                "library_path": str(library),
                "library_storage": "local",
                "download_path": str(managed_download),
                "storage": "local",
            }
        ]
    )
    episodes = []
    section = Mock()
    show = NS(type="show", ratingKey=80, guids=[NS(id="tmdb://925")], episodes=lambda: episodes)
    plex = NS(
        machineIdentifier="test",
        _token="demo",
        sessions=lambda: [],
        library=NS(search=lambda **kw: [show], sectionByID=lambda _: section),
        fetchItem=lambda key: show if key == 80 else next(e for e in episodes if e.ratingKey == key),
    )
    monkeypatch.setattr(
        MediaServerHelper, "get_service", lambda *a, **kw: NS(instance=NS(get_plex=lambda: plex))
    )
    host = MoviePilot(system)
    config = dict(
        enabled=True,
        dry_run=False,
        subscriptions=[selection(sub)],
        roots=[str(library)],
        mapping=f"/plex => {library}",
        server="test",
        threshold=90,
        episode_threshold=0,
        notify=False,
    )
    pressure = {"percent": 91}

    def measure(path):
        return replace(actual_measure(path), total=100, free=100 - pressure["percent"])

    actual_measure = storage.measure
    monkeypatch.setattr(storage, "measure", measure)
    monkeypatch.setattr(engine, "measure", measure)
    monkeypatch.setattr(
        MediaChain,
        "recognize_media",
        lambda *a, **kw: NS(type=MediaType.TV, seasons={1: [1, 2, 3, 4, 5]}, title_year="星海"),
    )
    monkeypatch.setattr(
        DownloadChain,
        "get_no_exists_info",
        lambda *a, **kw: (
            False,
            {
                925: {
                    1: NS(
                        season=1,
                        episodes=[1, 2, 3, 4, 5],
                        total_episode=5,
                        start_episode=1,
                        require_complete_coverage=False,
                    )
                }
            },
        ),
    )

    def add(first, last=None, watched=True, root=library, torrent=None, version=""):
        label = f".{version}" if version else ""
        name = f"S01E{first:02}{label}.mkv"
        src, dest = (managed_download if torrent else download) / name, root / name
        src.write_bytes(b"sample")
        os.link(src, dest)
        span = f"E{first:02}" + (f"-E{last:02}" if last else "")
        db.add(
            TransferHistory(
                src=str(src),
                src_storage="local",
                dest=str(dest),
                dest_storage="local",
                seasons="S01",
                episodes=span,
                status=True,
                mode="link",
                date="2026-01-01 00:00:00",
                dest_fileitem=dict(path=str(dest), type="file", storage="local"),
                **(dict(downloader="test-downloader", download_hash=torrent) if torrent else {}),
                **identity,
            )
        )
        for i in range(first, (last or first) + 1):
            episodes.append(video(i, name, watched))
        return dest

    log = Journal(journal)

    def runner():
        return Cleanup(host, log, config, lambda: True)

    return NS(
        add=add,
        config=config,
        host=host,
        sid=sid,
        get=lambda: host.get(sid),
        section=section,
        run=lambda manual=False: runner().run(manual),
        log=log,
        library=library,
        download=download,
        managed_download=managed_download,
        episodes=episodes,
        plex=plex,
        show=show,
        pressure=pressure,
        system=system,
        tmp=base,
    )


@pytest.fixture
def finish_subscription(setup):
    histories = []

    def finish(**overrides):
        with get_session_factory().begin() as session:
            active = session.get(Subscribe, setup.sid)
            history = dict(
                name=active.name,
                username=active.username,
                type=active.type,
                media_source=active.media_source,
                media_id=active.media_id,
                season=active.season,
                start_episode=active.start_episode,
                total_episode=active.total_episode,
                date="2026-02-01 00:00:00",
            )
            session.delete(active)
            older = SubscribeHistory(**(history | {"date": "2026-01-20 00:00:00"}))
            session.add(older)
            latest = SubscribeHistory(**(history | overrides))
            session.add(latest)
            session.flush()
            histories.extend((older.id, latest.id))
            return latest.id

    yield finish
    with get_session_factory().begin() as session:
        for hid in histories:
            session.delete(session.get(SubscribeHistory, hid))


def test_completed_subscription_is_selectable_and_clears_without_writing_progress(
    setup, finish_subscription, monkeypatch, ui_nodes
):
    path = setup.add(3)
    unwatched = setup.add(4, watched=False)
    hid = finish_subscription()
    (archive,) = setup.host.managed_subscriptions()
    assert archive.id == hid and completed(archive) and setup.get() is None
    assert setup.run()["removed"] == 0 and path.exists()
    setup.config["subscriptions"] = [selection(archive)]

    plugin = WatchedCleanup()
    plugin.systemconfig = setup.system
    monkeypatch.setattr(plugin, "get_data_path", lambda: setup.log.path)
    monkeypatch.setattr(plugin, "_schedule", Mock())
    monkeypatch.setattr(MoviePilot, "advance", Mock())
    monkeypatch.setattr(MoviePilot, "refresh", Mock())
    plugin.init_plugin(setup.config)
    form_nodes = list(ui_nodes(plugin.get_form()[0]))
    card = next(item for item in form_nodes if item["props"].get("value") == selection(archive))
    assert "已完成" in card["props"]["title"]
    assert any(item["text"] == "S01 · 已完成" for item in ui_nodes(plugin.get_page()))
    preview = plugin.preview_once()
    assert preview["planned"] == 1 and path.exists()
    assert preview["rows"][0]["old"] == preview["rows"][0]["new"] == 1
    report = plugin.check()
    assert report["removed"] == 1 and not report["errors"] and not report["rows"][0]["error"], report
    assert report["rows"][0]["completed"] and not report["rows"][0].get("committed")
    assert not path.exists() and unwatched.exists() and (setup.download / path.name).exists()
    MoviePilot.advance.assert_not_called()
    MoviePilot.refresh.assert_not_called()
    with get_session_factory()() as session:
        history = session.get(SubscribeHistory, hid)
        assert history.start_episode == 1 and history.total_episode == 5
    assert [entry["id"] for entry in setup.log.read("history", [])] == [report["id"]]
    plugin.stop_service()


def test_completed_subscription_requires_matching_season_group_and_plex_identity(setup, finish_subscription):
    path = setup.add(1)
    hid = finish_subscription(season=2)
    with get_session_factory().begin() as session:
        # The same title and ID with a different season or group cannot be managed.
        older = next(sub for sub in setup.host.managed_subscriptions() if sub.id != hid)
        session.get(SubscribeHistory, older.id).episode_group = "different-group"
    assert setup.host.managed_subscriptions() == []
    with get_session_factory().begin() as session:
        session.get(SubscribeHistory, hid).season = 1
    (archive,) = setup.host.managed_subscriptions()
    setup.config["subscriptions"] = [selection(archive)]
    setup.show.guids = [NS(id="tmdb://926")]
    report = setup.run()
    assert report["rows"][0]["error"] and report["removed"] == 0 and path.exists()


@pytest.mark.parametrize("state", ["R", "S"])
def test_completed_subscription_yields_to_a_current_subscription(setup, finish_subscription, state):
    path = setup.add(1)
    finish_subscription()
    (archive,) = setup.host.managed_subscriptions()
    setup.config["subscriptions"] = [selection(archive)]
    with get_session_factory().begin() as session:
        session.add(
            Subscribe(
                name=archive.name,
                type=archive.type,
                media_source=archive.media_source,
                media_id=archive.media_id,
                season=archive.season,
                state=state,
            )
        )
    assert not any(completed(sub) for sub in setup.host.managed_subscriptions())
    assert setup.run()["removed"] == 0 and path.exists()
    with pytest.raises(Blocked, match="已有在订"):
        setup.host.get_completed(archive)


def test_completed_subscription_retains_mixed_pack_and_clears_independent_watched_file(
    setup, finish_subscription, monkeypatch
):
    first = setup.add(1, torrent="pack-a")
    second = setup.add(2)
    third = setup.add(3, watched=False, torrent="pack-a")
    torrent_manifest(setup, monkeypatch, {"pack-a": [first.name, third.name]})
    finish_subscription()
    (archive,) = setup.host.managed_subscriptions()
    setup.config.update(subscriptions=[selection(archive)], trigger_mode="episodes", episode_threshold=2)
    initial = setup.run()
    assert initial["removed"] == 1 and initial["rows"][0]["retained_torrent"]
    assert not second.exists() and first.exists() and third.exists()
    setup.episodes[-1] = video(3, third.name)
    assert setup.run()["removed"] == 0 and first.exists() and third.exists()
    setup.config["episode_threshold"] = 1
    assert setup.run()["removed"] == 2 and not first.exists() and not third.exists()
    assert all((setup.managed_download / path.name).exists() for path in (first, third))


def test_real_host_and_hardlinks(setup):
    env = setup
    first, second = env.add(1), env.add(2)
    skipped, later = env.add(3, watched=False), env.add(4, watched=False)
    note = first.with_suffix(".nfo")
    note.write_text("metadata")
    report = env.run()
    assert report["removed"] == 2, report
    assert not report["errors"] and not report["rows"][0]["error"], report
    assert env.get().start_episode == 3 and env.get().filter == "keep"
    assert not first.exists() and not second.exists()
    assert skipped.exists() and later.exists() and note.exists()
    assert (env.download / first.name).read_bytes() == b"sample"
    assert len(list(env.host.records(env.get()))) == 4
    env.section.update.assert_called_once_with(path="/plex")
    assert env.run()["removed"] == 0
    # 使用宿主自己的缺集计算验证不会补订已清理的 1-2 集。
    _, missing = env.host.chain.resolve_subscribe_missing(
        subscribe=env.get(),
        meta=NS(),
        mediainfo=NS(type=MediaType.TV, seasons={1: [1, 2, 3, 4, 5]}),
        mediakey=925,
    )
    assert set(missing[925][1].episodes) == {3, 4, 5}


@pytest.mark.parametrize("percent,count", [(89, 0), (90, 0), (91, 1)])
def test_strict_threshold(setup, percent, count):
    setup.pressure["percent"] = percent
    path = setup.add(1)
    result = setup.run()
    assert result["removed"] == count, result
    assert path.exists() == (count == 0)


def test_preview_and_scheduler(setup, monkeypatch, ui_nodes):
    path = setup.add(1)
    setup.pressure["percent"] = 30
    assert setup.run(manual=True)["planned"] == 1
    setup.pressure["percent"] = 93
    setup.config["dry_run"] = True
    assert setup.run()["planned"] == 1
    plugin = WatchedCleanup()
    plugin.systemconfig = setup.system
    monkeypatch.setattr(plugin, "get_data_path", lambda: setup.log.path)
    monkeypatch.setattr(plugin, "_schedule", Mock(return_value=True))
    monkeypatch.setattr(plugin, "update_config", Mock())
    plugin.init_plugin(dict(setup.config, enabled=False, dry_run=False, once=True))
    plugin._schedule.assert_called_once()
    assert not plugin.update_config.call_args.args[0]["once"]
    assert plugin.preview_once()["planned"] == 1
    assert setup.get().start_episode == 1 and path.exists()
    assert str(path) in json.dumps(plugin.get_page(), ensure_ascii=False)
    form, defaults = plugin.get_form()
    group = next(item for item in ui_nodes(form) if item["props"].get("model") == "subscriptions")
    assert group["component"] == "VBtnToggle" and group["props"]["multiple"]
    (card,) = group["content"]
    assert card["component"] == "VBtn" and card["props"]["value"] == selection(setup.get())
    assert defaults["subscriptions"] == []


def test_multi_episode_and_final(setup):
    path = setup.add(1, 2)
    setup.episodes[1].viewCount = 0
    assert setup.run()["removed"] == 0 and path.exists()
    setup.episodes[1].viewCount = 1
    setup.add(3, 5)
    result = setup.run()
    assert result["removed"] == 5, result
    assert setup.get().start_episode == 6
    assert not path.exists()


def test_season_watch_progress_crosses_episodes_with_no_files_or_records(setup):
    last = setup.add(3)
    report = setup.run()
    assert report["removed"] == 1 and not last.exists()
    assert setup.get().start_episode == 4


@pytest.mark.parametrize(
    "case",
    [
        "offline",
        "playing",
        "user",
        "mismatch",
        "unselected",
        "paused",
        "other_download",
        "wrong_root",
        "symbolic_link",
        "changed_key",
    ],
)
def test_fail_closed(setup, case):
    path = setup.add(1)
    if case == "offline":
        setup.plex.sessions = Mock(side_effect=RuntimeError("private information"))
    elif case == "playing":
        setup.plex.sessions = lambda: [NS(ratingKey=101)]
    elif case == "user":
        setup.config["user"] = "unavailable"
    elif case == "mismatch":
        setup.show.guids[0].id = "tmdb://123"
    elif case == "unselected":
        setup.config["subscriptions"] = []
    elif case == "paused":
        SubscribeOper().update(setup.sid, {"state": "S"})
    elif case == "other_download":
        setup.system.get = lambda _: [
            dict(
                storage="local",
                download_path=str(setup.library),
                library_path=str(setup.library),
                library_storage="local",
            )
        ]
    elif case == "wrong_root":
        setup.config["roots"] = [str(setup.download)]
    elif case == "symbolic_link":
        path.unlink()
        path.symlink_to(setup.download / path.name)
    elif case == "changed_key":
        SubscribeOper().update(setup.sid, {"activity_key": "other"})
    report = setup.run()
    assert report["removed"] == 0 and setup.get().start_episode == 1, report
    assert "private information" not in json.dumps(report)
    assert path.exists()
    assert (setup.download / path.name).exists()


def test_concurrent_edit(setup, monkeypatch):
    path = setup.add(1)
    advance = setup.host.advance

    def race(sub, target):
        SubscribeOper().update(sub.id, {"start_episode": 5})
        advance(sub, target)

    monkeypatch.setattr(setup.host, "advance", race)
    assert setup.run()["rows"][0]["error"]
    assert path.exists() and setup.get().start_episode == 5


def test_commit_failure(setup, monkeypatch):
    path = setup.add(1)
    with monkeypatch.context() as changes:
        changes.setattr(setup.host, "advance", Mock(side_effect=RuntimeError("failure")))
        assert setup.run()["removed"] == 0
    assert path.exists() and setup.get().start_episode == 1
    assert setup.run()["removed"] == 1


def test_journal_recovers_partial_failure(setup, monkeypatch):
    one, two = setup.add(1), setup.add(2)
    real = engine.inspect_file

    def fail_second(record, *args, **kw):
        if kw.get("remove") and record.first == 2:
            raise PermissionError()
        return real(record, *args, **kw)

    with monkeypatch.context() as changes:
        changes.setattr(engine, "inspect_file", fail_second)
        assert setup.run()["removed"] == 1
    assert not one.exists() and two.exists() and setup.get().start_episode == 3
    assert setup.run()["removed"] == 1 and not two.exists()
    assert setup.run()["removed"] == 0


def test_replaced_after_commit(setup, monkeypatch):
    path = setup.add(1)
    advance = setup.host.advance

    def swap(sub, target):
        advance(sub, target)
        path.unlink()
        path.write_text("replacement")

    monkeypatch.setattr(setup.host, "advance", swap)
    assert setup.run()["removed"] == 0 and setup.run()["removed"] == 0
    assert path.read_text() == "replacement"


def test_separate_disks(setup, monkeypatch):
    other = setup.tmp / "other"
    other.mkdir()
    first = setup.add(1)
    second = setup.add(2, root=other)
    setup.config.update(roots=[str(setup.library), str(other)], mapping=f"/plex => {setup.library}")
    setup.episodes[1].media[0].parts[0].file = str(second)
    get = setup.system.get
    setup.system.get = lambda k: [*get(k), dict(library_storage="local", library_path=str(other))]
    measure = storage.measure
    monkeypatch.setattr(
        storage,
        "measure",
        lambda path: replace(measure(path), device=999999, free=50) if path == str(other) else measure(path),
    )
    result = setup.run()
    assert len(result["disks"]) == 2
    assert not first.exists() and second.exists() and setup.get().start_episode == 2, result


def test_lock_and_history(setup):
    with setup.log.exclusive(), pytest.raises(Blocked):
        setup.run()
    for i in range(104):
        setup.log.save_report({**engine.new_report(False), "id": i, "removed": 1})
    history = setup.log.read("history", [])
    assert len(history) == 100 and history[0]["id"] == 103 and history[-1]["id"] == 4


def test_empty_runs_and_checks_do_not_accumulate_in_history(setup, monkeypatch):
    plugin = WatchedCleanup()
    plugin.systemconfig = setup.system
    monkeypatch.setattr(plugin, "get_data_path", lambda: setup.log.path)
    monkeypatch.setattr(plugin, "_schedule", Mock(return_value=True))
    monkeypatch.setattr(plugin, "post_message", Mock())
    plugin.init_plugin(dict(setup.config, notify=True))
    old = dict(engine.new_report(False), time="旧的无操作记录", errors=["内部错误"])
    setup.log.write("history", [old])

    assert plugin.check()["removed"] == 0
    assert setup.log.read("history", []) == [old]
    assert "旧的无操作记录" not in json.dumps(plugin.get_page(), ensure_ascii=False)
    setup.add(1)
    checked = plugin.preview_once()
    assert checked["planned"] == 1
    assert setup.log.read("manual-result", None)["id"] == checked["id"]
    assert setup.log.read("history", []) == [old]

    result = plugin.check()
    assert result["removed"] == 1
    assert [item["id"] for item in setup.log.read("history", [])] == [result["id"]]
    assert plugin.preview_once()["planned"] == 0
    assert setup.log.read("manual-result", None)["planned"] == 0
    assert [item["id"] for item in setup.log.read("history", [])] == [result["id"]]
    plugin.post_message.assert_called_once()


@pytest.mark.parametrize("failure", ["plex", "journal"])
def test_manual_failure_is_visible_without_diagnostics_or_empty_history(setup, monkeypatch, ui_nodes, failure):
    plugin = WatchedCleanup()
    plugin.systemconfig = setup.system
    monkeypatch.setattr(plugin, "get_data_path", lambda: setup.log.path)
    jobs = []

    def schedule(job, func, name, delay, **kwargs):
        jobs.append((func, kwargs))
        return True

    monkeypatch.setattr(plugin, "_schedule", schedule)
    plugin.init_plugin(setup.config)
    path = setup.add(1, watched=False)

    assert plugin.queue_once().data.queued
    callback, kwargs = jobs.pop()
    if failure == "plex":
        with monkeypatch.context() as changes:
            changes.setattr(setup.plex, "sessions", Mock(side_effect=Blocked("内部 Plex 诊断")))
            assert callback(**kwargs)["rows"][0]["error"] == "内部 Plex 诊断"
    else:
        with setup.log.exclusive():
            assert callback(**kwargs) is None
        assert plugin.run_status().data.error == views.MANUAL_FAILURE

    page = plugin.get_page()
    status = next(
        item
        for item in ui_nodes(page)
        if item["component"] == "VAlert" and item["props"].get("role") == "status"
    )
    assert status["content"][0]["text"] == views.MANUAL_FAILURE
    assert "内部 Plex 诊断" not in json.dumps(page, ensure_ascii=False)
    assert "本轮无清理结果" not in {item["text"] for item in ui_nodes(page)}
    assert setup.log.read("history", []) == []

    assert plugin.queue_once().data.queued
    assert not plugin.run_status().data.error
    assert views.MANUAL_FAILURE not in {item["text"] for item in ui_nodes(plugin.get_page())}
    callback, kwargs = jobs.pop()
    report = callback(**kwargs)
    assert not engine.run_errors(report) and report["planned"] == 0
    assert "本轮无清理结果" in {item["text"] for item in ui_nodes(plugin.get_page())}
    assert setup.log.read("history", []) == [] and path.is_file()
    plugin.stop_service()


def test_manual_check_keeps_partial_results_with_failure_status(ui_nodes):
    manual = dict(engine.new_report(True), planned=1, errors=["内部诊断"])
    nodes = list(ui_nodes(views.manual_feedback(manual, [], {"queued": False, "running": False})))
    text = {item["text"] for item in nodes}
    assert {views.MANUAL_FAILURE, "检查可清理 1 集"} <= text
    assert "内部诊断" not in text


def test_start_episode_advancement_without_files_is_a_record(setup):
    report = engine.new_report(False)
    report["rows"] = [{"old": 8, "new": 10, "committed": True}]
    setup.log.save_report(report)
    assert setup.log.read("history", []) == [report]


def test_home_uses_subscription_cards_and_keeps_diagnostics_internal(setup, monkeypatch, ui_nodes):
    plugin = WatchedCleanup()
    plugin.systemconfig = setup.system
    monkeypatch.setattr(plugin, "get_data_path", lambda: setup.log.path)
    monkeypatch.setattr(plugin, "post_message", Mock())
    plugin.init_plugin(dict(setup.config, notify=True))
    setup.plex.sessions = Mock(side_effect=Blocked("内部 Plex 异常"))
    setup.add(1)
    assert plugin.check()["rows"][0]["error"] == "内部 Plex 异常"
    plugin.post_message.assert_not_called()
    setup.log.write(
        "history",
        [
            dict(engine.new_report(False), time=f"历史 {i}", removed=1, errors=["内部 Plex 异常"])
            for i in range(8)
        ],
    )
    page = plugin.get_page()
    cards = [node for node in ui_nodes(page) if node["component"] == "VCard"]
    assert any(card["props"].get("aria-label") == "星海" and card["props"].get("hover") for card in cards)
    rendered = json.dumps(page, ensure_ascii=False)
    assert "内部 Plex 异常" not in rendered and "历史 7" not in rendered and "历史 5" in rendered


def test_pressure_drops_mid_run(setup, monkeypatch):
    first, second = setup.add(1), setup.add(2)
    actual = engine.inspect_file

    def dropping(record, *args, **kw):
        result = actual(record, *args, **kw)
        if kw.get("remove"):
            setup.pressure["percent"] = 60
        return result

    monkeypatch.setattr(engine, "inspect_file", dropping)
    report = setup.run()
    assert report["removed"] == 2 and report["disks"][0]["delta"] == 31
    assert not first.exists() and not second.exists()


def test_user_switch_and_wrong_identity(setup):
    from app.plugins.watchedcleanup.evidence import choose_user

    user = NS(username="viewer", id=2, title="Guest", get_token=lambda _: "viewer-test")
    account = NS(username="admin", id=1, users=lambda: [user])
    setup.plex.myPlexAccount = lambda: account
    setup.plex.switchUser = lambda _: setup.plex
    with pytest.raises(Blocked):
        choose_user(setup.plex, "viewer")
    selected = NS(machineIdentifier=setup.plex.machineIdentifier, _token="viewer-test")
    setup.plex.switchUser = lambda _: selected
    assert choose_user(setup.plex, "2") == (selected, account.users()[0])
    assert choose_user(setup.plex, "admin") == (setup.plex, account)
    assert choose_user(setup.plex, "") == (setup.plex, None)


def test_changed_watch_state_before_update(setup):
    file = setup.add(1)
    index = 0

    def sessions():
        nonlocal index
        index += 1
        return [NS(ratingKey=101)] if index > 1 else []

    setup.plex.sessions = sessions
    assert setup.run()["removed"] == 0
    assert setup.get().start_episode == 1 and file.exists()


def test_interruption_after_commit(setup, monkeypatch):
    file = setup.add(1)
    real = setup.host.advance

    def interrupt(*args):
        real(*args)
        raise InterruptedError()

    with monkeypatch.context() as changes:
        changes.setattr(setup.host, "advance", interrupt)
        assert setup.run()["removed"] == 0
    assert file.exists() and setup.get().start_episode == 2
    assert setup.run()["removed"] == 1 and not file.exists()


def test_lock_released_on_error(setup, monkeypatch):
    with monkeypatch.context() as changes:
        changes.setattr(setup.log, "save_report", Mock(side_effect=OSError()))
        with pytest.raises(OSError):
            setup.run()
    with setup.log.exclusive():
        assert setup.log.path.exists()


def test_notification_and_delayed_check(setup, monkeypatch):
    setup.add(1)
    plugin = WatchedCleanup()
    plugin.systemconfig = setup.system
    monkeypatch.setattr(plugin, "get_data_path", lambda: setup.log.path)
    monkeypatch.setattr(plugin, "_schedule", Mock(return_value=True))
    monkeypatch.setattr(plugin, "post_message", Mock())
    plugin.init_plugin(dict(setup.config, notify=True))
    result = plugin.check()
    assert result["removed"] == 1 and result["disks"][0]["delta"] == 0
    plugin._schedule.assert_called_once()
    plugin.post_message.assert_called_once()
    assert str(setup.download) not in json.dumps(setup.log.read("history", []))
    setup.pressure["percent"] = 75
    plugin.recheck(result["id"])
    assert setup.log.read("history", [])[0]["disks"][0]["later"] == 16


@pytest.mark.parametrize("case", ["delayed", "legacy-reload", "changed-start"])
def test_failed_progress_rechecks_only_the_matching_subscription(setup, monkeypatch, case):
    removed = setup.add(1)
    keep = setup.add(2, watched=False)
    refresh = Mock(side_effect=[Blocked("MP 暂时无法获取剧集元数据"), None])
    monkeypatch.setattr(MoviePilot, "refresh", refresh)
    schedule = Mock(return_value=True)
    plugin = WatchedCleanup()
    plugin.systemconfig = setup.system
    monkeypatch.setattr(plugin, "get_data_path", lambda: setup.log.path)
    monkeypatch.setattr(plugin, "_schedule", schedule)
    plugin.init_plugin(setup.config)

    report = plugin.check()
    assert report["removed"] == 1 and setup.get().start_episode == 2
    assert engine.progress_failures(report)
    assert schedule.call_args.kwargs == {"report_id": report["id"]}
    if case == "legacy-reload":
        report["rows"][0].pop("progress_error")
        setup.log.write("history", [report])
        schedule.reset_mock()
        plugin.init_plugin(setup.config)
        assert schedule.call_args.kwargs == {"report_id": report["id"], "measure_space": False}
    elif case == "changed-start":
        SubscribeOper().update(setup.sid, {"start_episode": 3})

    schedule.call_args.args[1](**schedule.call_args.kwargs)
    (stored,) = setup.log.read("history", [])
    if case == "changed-start":
        assert refresh.call_count == 1
        assert engine.progress_failures(stored)
    else:
        assert refresh.call_count == 2 and refresh.call_args.args[0].start_episode == 2
        assert stored["rows"][0]["progress_refreshed"]
        assert not stored["errors"] and not engine.progress_failures(stored)
    assert keep.exists() and not removed.exists() and (setup.download / removed.name).exists()


@pytest.mark.parametrize("case", ["confirmed", "wrong-identity", "missing-unknown", "subscription-changed"])
def test_progress_refresh_reuses_host_media_and_checks_before_writing(setup, monkeypatch, case):
    sub = setup.get()
    loop = object()

    def submit(lookup, target):
        assert target is loop
        future = Future()
        future.set_result(asyncio.run(lookup))
        return future

    async def recognize(_chain, **kwargs):
        assert str(kwargs["media_source"]) == str(sub.media_source)
        assert kwargs["media_id"] == sub.media_id and kwargs["episode_group"] == sub.episode_group
        return NS(
            type=MediaType.TV,
            media_source=sub.media_source,
            media_id="124" if case == "wrong-identity" else sub.media_id,
            episode_group=sub.episode_group,
        )

    def resolve(**kwargs):
        if case == "subscription-changed":
            SubscribeOper().update(sub.id, {"start_episode": 2})
        return (case != "missing-unknown"), {}

    monkeypatch.setattr(moviepilot, "run_coroutine_threadsafe", submit)
    monkeypatch.setattr(MediaChain, "async_recognize_media", recognize)
    monkeypatch.setattr(setup.host.chain, "resolve_subscribe_missing", resolve)
    if case == "confirmed":
        setup.host.refresh_from_media(sub, loop)
        assert setup.get().lack_episode == 0 and setup.get().start_episode == 1
    else:
        with pytest.raises(Blocked):
            setup.host.refresh_from_media(sub, loop)
        assert setup.get().lack_episode == sub.lack_episode


def test_unmounted_and_same_disk(setup):
    paths = [str(setup.library), str(setup.download), str(setup.tmp / "absent")]
    mounts, failed = storage.volumes(paths)
    assert failed == paths[-1:]
    assert len(storage.disk_rows(mounts, 90)) == 1


@pytest.mark.parametrize("bad", [100, -2, "NaN", "", None, True])
def test_invalid_threshold(setup, bad):
    path = setup.add(1)
    setup.config["threshold"] = bad
    assert setup.run()["errors"] and path.exists()


def test_zero_disables_both_thresholds_without_disabling_explicit_check(setup):
    setup.config.update(threshold=0, episode_threshold=0)
    path = setup.add(1)
    assert setup.run()["removed"] == 0 and path.exists()
    assert setup.run(manual=True)["planned"] == 1


def test_source_replacement_after_commit_preserves_the_remaining_entry(setup, monkeypatch):
    path = setup.add(1)
    source = setup.download / path.name
    advance = setup.host.advance

    def replace_source(sub, target):
        advance(sub, target)
        source.unlink()
        source.write_bytes(b"replacement")

    monkeypatch.setattr(setup.host, "advance", replace_source)
    assert setup.run()["removed"] == 0
    assert path.read_bytes() == b"sample" and source.read_bytes() == b"replacement"


def test_directory_links_and_traversal(setup):
    alias = setup.tmp / "alias"
    alias.symlink_to(setup.library, target_is_directory=True)
    assert not storage.volumes([str(alias)])[0]
    for path in ["/", "/tmp/folder/../path", "relative/name", "//server/share", ""]:
        with pytest.raises(Blocked):
            storage.absolute(path)


def test_detail_actions_respect_threshold_preview_and_busy_status(setup, monkeypatch):
    path = setup.add(1)
    plugin = WatchedCleanup()
    plugin.systemconfig = setup.system
    monkeypatch.setattr(plugin, "get_data_path", lambda: setup.log.path)
    jobs = []

    def schedule(job, func, name, delay, **kwargs):
        jobs.append((func, kwargs))
        return True

    monkeypatch.setattr(plugin, "_schedule", schedule)
    plugin.init_plugin(dict(setup.config, dry_run=True))
    setup.pressure["percent"] = 85

    assert plugin.queue_once(preview=False).data.queued
    assert not plugin.queue_once(preview=False).data.queued
    assert plugin.run_status().data.queued
    assert plugin.check() is None
    func, kwargs = jobs.pop()
    below_threshold = func(**kwargs)
    assert below_threshold["planned"] == 0 and below_threshold["trigger"] == "manual"
    assert path.exists() and setup.get().start_episode == 1

    assert plugin.queue_once().data.queued
    func, kwargs = jobs.pop()
    preview = func(**kwargs)
    assert preview["planned"] == 1 and preview["preview"]
    assert path.exists() and setup.get().start_episode == 1
    assert not plugin.run_status().data.queued

    setup.pressure["percent"] = 91
    plugin.init_plugin(dict(setup.config, dry_run=False))
    assert plugin.queue_once(preview=False).data.queued
    func, kwargs = jobs.pop()
    assert func(**kwargs)["removed"] == 1
    assert not path.exists()
    assert setup.get().start_episode == 2
    assert (setup.download / path.name).exists()


def test_manual_job_canceled_on_configuration_reload(setup, monkeypatch):
    plugin = WatchedCleanup()
    plugin.init_plugin(dict(setup.config, dry_run=False))
    schedule = Mock(return_value=True)
    monkeypatch.setattr(plugin, "_schedule", schedule)
    plugin.queue_once(preview=False)
    func = schedule.call_args.args[1]
    plugin.init_plugin(dict(setup.config, enabled=False))
    assert func(**schedule.call_args.kwargs) is None
    assert not plugin.run_status().data.queued


def test_manual_routes_require_superuser(setup, monkeypatch):
    from app.adapters.web.plugin.routes import FastAPIDynamicRouteRegistry
    from app.api.dependencies.auth import get_current_active_user
    from fastapi import FastAPI
    from fastapi.security import HTTPBearer
    from fastapi.testclient import TestClient

    plugin = WatchedCleanup()
    plugin.init_plugin(dict(setup.config, enabled=False))
    schedule = Mock(return_value=True)
    monkeypatch.setattr(plugin, "_schedule", schedule)
    app = FastAPI()
    is_admin = False
    app.dependency_overrides[get_current_active_user] = lambda: NS(is_superuser=is_admin)
    registry = FastAPIDynamicRouteRegistry(
        app,
        lambda: ["WatchedCleanup"],
        lambda pid: [{**route, "path": f"/{pid}{route['path']}"} for route in plugin.get_api()],
        HTTPBearer(),
        HTTPBearer(),
        "/api/v1/plugin",
        Mock(),
    )
    registry.update("WatchedCleanup", "add")
    client = TestClient(app)
    url = "/api/v1/plugin/WatchedCleanup/run-once"
    assert client.post(url, json={"preview": False}).status_code in (401, 403)
    headers = {"Authorization": "Bearer test-only"}
    assert client.post(url, json={"preview": False}, headers=headers).status_code == 403
    is_admin = True
    assert client.post(url, json={"preview": "false"}, headers=headers).status_code == 422
    assert client.post(url, json={"preview": False}, headers=headers).status_code == 409
    schedule.assert_not_called()
    assert client.post(url, json={"preview": True}, headers=headers).json()["data"]["queued"]
    schedule.assert_called_once()


@pytest.mark.parametrize("limit, disk_usage, removed", [(4, 99, 0), (3, 99, 0), (2, 30, 1)])
def test_episode_trigger_is_strict_and_independent_of_storage(setup, limit, disk_usage, removed):
    setup.config.update(trigger_mode="episodes", episode_threshold=str(limit), threshold="无效值")
    setup.pressure["percent"] = disk_usage
    first = setup.add(1)
    unwatched = setup.add(2, watched=False)
    later = setup.add(3, watched=False)
    report = setup.run()
    assert report["condition"] == {"mode": "episodes", "limit": limit}
    assert report["rows"][0]["episode_count"] == 3
    assert report["removed"] == removed
    assert first.exists() == (removed == 0)
    assert unwatched.exists() and later.exists()
    assert setup.get().start_episode == removed + 1


def test_legacy_storage_trigger_ignores_episode_limit(setup):
    setup.config.update(trigger_mode="storage", episode_threshold="无效值")
    setup.pressure["percent"] = 90
    setup.add(1)
    setup.add(2)
    result = setup.run()
    assert result["condition"] == {"mode": "storage", "limit": 90}
    assert result["rows"] == [] and result["removed"] == 0


@pytest.mark.parametrize("percent,limit,removed", [(91, 2, 1), (90, 1, 1), (91, 1, 1), (90, 2, 0)])
def test_thresholds_trigger_when_either_is_exceeded(setup, percent, limit, removed):
    setup.pressure["percent"] = percent
    setup.config.update(threshold=90, episode_threshold=limit)
    watched = setup.add(1)
    unwatched = setup.add(2, watched=False)

    report = setup.run()

    assert report["condition"] == {"mode": "either", "storage_limit": 90, "episode_limit": limit}
    assert report["rows"][0]["episode_count"] == 2
    assert report["removed"] == removed
    assert watched.exists() == (removed == 0)
    assert unwatched.exists()


@pytest.mark.parametrize("case", ["copy", "unrelated-link", "source-removed", "source-symlink"])
def test_only_verified_library_hardlinks_can_be_removed(setup, case):
    target = setup.add(1)
    source = setup.download / target.name
    if case in ("copy", "unrelated-link"):
        target.unlink()
        target.write_bytes(b"sample")
        if case == "unrelated-link":
            os.link(target, setup.download / "unrelated.mkv")
    elif case == "source-removed":
        source.unlink()
    else:
        another_entry = source.with_suffix(".original")
        source.rename(another_entry)
        source.symlink_to(another_entry)

    assert setup.run(manual=True)["planned"] == 0
    assert setup.run()["removed"] == 0
    assert target.is_file() and setup.get().start_episode == 1


@pytest.mark.parametrize("date,managed", [("2026-02-01 00:00:00", False), ("2026-02-03 00:00:00", True)])
def test_new_subscriptions_are_managed_only_after_opt_in(setup, date, managed):
    setup.config.update(subscriptions=[], auto_manage_new=True, auto_manage_since="2026-02-02 00:00:00")
    with get_session_factory().begin() as session:
        session.get(Subscribe, setup.sid).date = date
    video_path = setup.add(1)

    assert setup.run()["removed"] == int(managed)
    assert video_path.exists() != managed


def test_legacy_threshold_and_auto_start_are_saved_once(setup, monkeypatch):
    plugin = WatchedCleanup()
    save = Mock()
    monkeypatch.setattr(plugin, "update_config", save)
    plugin.init_plugin(dict(setup.config, trigger_mode="storage", episode_threshold=20, auto_manage_new=True))
    updated = save.call_args.args[0]
    assert "trigger_mode" not in updated and updated["episode_threshold"] == 0
    assert updated["auto_manage_since"]
    plugin.init_plugin(updated)
    save.assert_called_once()
    plugin.init_plugin(dict(updated, auto_manage_new=False))
    assert "auto_manage_since" not in save.call_args.args[0]
    plugin.stop_service()


def test_episode_count_uses_active_season_real_files_and_deduplicates_versions(setup, db):
    setup.config.update(trigger_mode="episodes", episode_threshold=2)
    SubscribeOper().update(setup.sid, {"start_episode": 2})
    setup.add(1)
    setup.add(2, 3)
    removed = setup.add(4)
    removed.unlink()
    other = setup.tmp / "outside"
    other.mkdir()
    setup.add(5, root=other)
    duplicate = setup.library / "S01E02.other.mkv"
    second_source = setup.download / duplicate.name
    second_source.write_bytes(b"alternative encode")
    os.link(second_source, duplicate)
    db.add(
        TransferHistory(
            src=str(second_source),
            src_storage="local",
            dest=str(duplicate),
            dest_storage="local",
            type="电视剧",
            media_source="themoviedb",
            media_id="925",
            seasons="S01",
            episodes="E02-E03",
            status=True,
        )
    )
    report = setup.run()
    assert report["rows"][0]["episode_count"] == 2
    assert report["removed"] == 0
    assert duplicate.exists()


def test_episode_threshold_applies_to_each_subscription(setup, db, monkeypatch):
    setup.config.update(trigger_mode="episodes", episode_threshold=2)
    first = setup.add(1)
    setup.add(2)
    other = db.add(
        Subscribe(
            name="另一个订阅",
            username="tester",
            state="R",
            season=1,
            start_episode=1,
            total_episode=5,
            type="电视剧",
            media_source="themoviedb",
            media_id="926",
        )
    )
    setup.config["subscriptions"].append(selection(other))
    dest, source = setup.library / "Other.S01E01.mkv", setup.download / "Other.S01E01.mkv"
    source.write_bytes(b"sample")
    os.link(source, dest)
    db.add(
        TransferHistory(
            src=str(source),
            src_storage="local",
            dest=str(dest),
            dest_storage="local",
            type="电视剧",
            media_source="themoviedb",
            media_id="926",
            seasons="S01",
            episodes="E01",
            status=True,
        )
    )
    plex = Mock(side_effect=AssertionError("集数没有达到阈值，不需要查询 Plex"))
    monkeypatch.setattr(setup.host, "plex", plex)
    report = setup.run()
    assert {row["episode_count"] for row in report["rows"]} == {1, 2}
    plex.assert_not_called()
    assert report["removed"] == 0 and first.exists() and dest.exists()


def test_episode_mode_retries_committed_work_even_if_count_has_dropped(setup, monkeypatch):
    setup.config.update(trigger_mode="episodes", episode_threshold=2)
    first, second, third = setup.add(1), setup.add(2), setup.add(3)
    inspect = engine.inspect_file

    def fail_second(record, *args, **kwargs):
        if record.first == 2 and kwargs.get("remove"):
            raise PermissionError()
        return inspect(record, *args, **kwargs)

    with monkeypatch.context() as changes:
        changes.setattr(engine, "inspect_file", fail_second)
        assert setup.run()["removed"] == 1
    assert setup.get().start_episode == 4
    assert not first.exists() and second.exists() and third.exists()
    assert setup.run()["removed"] == 2
    assert not second.exists() and not third.exists()


@pytest.mark.parametrize("mode,limit", [("episodes", "-1"), ("episodes", "1.5"), ("unknown", "10")])
def test_invalid_trigger_config_blocks_cleanup_but_allows_explicit_check(setup, mode, limit):
    setup.config.update(trigger_mode=mode, episode_threshold=limit)
    path = setup.add(1)
    assert setup.run()["errors"]
    assert setup.run(manual=True)["planned"] == 1
    assert path.exists()


def add_history_version(db, setup, dest, tag, *, episode="E01", media_id="925"):
    source = setup.download / f"{dest.stem}.{tag}.mkv"
    source.write_bytes(tag.encode())
    db.add(
        TransferHistory(
            src=str(source),
            src_storage="local",
            dest=str(dest),
            dest_storage="local",
            seasons="S01",
            episodes=episode,
            status=True,
            mode="link",
            type="电视剧",
            media_source="themoviedb",
            media_id=media_id,
        )
    )
    return source


@pytest.mark.parametrize("mode", ["storage", "episodes"])
def test_overwritten_library_hardlink_advances_past_duplicate_history(setup, db, mode):
    SubscribeOper().update(setup.sid, {"start_episode": 183, "total_episode": 187})
    first, second = setup.add(183), setup.add(184)
    unwatched = setup.add(185, watched=False)
    old = setup.download / first.name
    current = add_history_version(db, setup, first, "current", episode="E183")
    # 旧记录既可能早于当前版本，也可能因重扫在之后进入历史。
    stale = add_history_version(db, setup, first, "late-history", episode="E183")
    first.unlink()
    os.link(current, first)
    setup.config.update(trigger_mode=mode, episode_threshold=1)

    report = setup.run()

    assert report["removed"] == 2 and setup.get().start_episode == 185
    assert not first.exists() and not second.exists() and unwatched.exists()
    assert old.read_bytes() == b"sample" and current.read_bytes() == b"current"
    assert stale.read_bytes() == b"late-history"
    assert len(list(setup.host.records(setup.get()))) == 5
    if mode == "episodes":
        assert report["rows"][0]["episode_count"] == 3


@pytest.mark.parametrize("conflict", ["no-hardlink", "two-hardlinks", "different-episode", "different-media"])
def test_duplicate_history_stays_blocked_when_current_source_is_uncertain(setup, db, conflict):
    target = setup.add(1)
    source = add_history_version(
        db,
        setup,
        target,
        "alternate",
        episode="E02" if conflict == "different-episode" else "E01",
        media_id="926" if conflict == "different-media" else "925",
    )
    if conflict == "no-hardlink":
        target.unlink()
        target.write_bytes(b"copy")
    elif conflict == "two-hardlinks":
        source.unlink()
        os.link(target, source)
    report = setup.run()
    assert report["removed"] == 0 and setup.get().start_episode == 1 and target.exists()
    assert report["rows"][0]["note"]


def test_duplicate_hardlink_source_is_rechecked_before_removal(setup, db, monkeypatch):
    target = setup.add(1)
    current = add_history_version(db, setup, target, "current")
    target.unlink()
    os.link(current, target)
    advance = setup.host.advance

    def change_source(sub, next_episode):
        advance(sub, next_episode)
        current.unlink()
        current.write_bytes(b"replaced source")

    monkeypatch.setattr(setup.host, "advance", change_source)

    report = setup.run()

    assert report["removed"] == 0 and setup.get().start_episode == 2
    assert report["rows"][0]["files"][0]["status"] == "等待重新核验"
    assert target.read_bytes() == b"current" and current.read_bytes() == b"replaced source"


def torrent_manifest(setup, monkeypatch, videos, *, paths=None):
    paths = paths or {}
    instances = {
        torrent: NS(
            downloader="test-downloader",
            hash=torrent,
            save_path=str(setup.managed_download),
            content_path=paths.get(torrent),
        )
        for torrent in videos
    }
    monkeypatch.setattr(
        setup.host.chain,
        "list_torrents",
        lambda *, hashs, downloader, include_all_tags: [
            instances[key] for key in (hashs if hashs is not None else instances) if key in videos
        ],
    )
    monkeypatch.setattr(
        setup.host.chain,
        "torrent_files",
        lambda key, *, downloader: [NS(name=path) for path in videos.get(key, [])],
    )
    return videos


def test_library_gap_never_blocks_later_watched_episodes(setup, monkeypatch, ui_nodes):
    first = setup.add(1, watched=False)
    later = setup.add(3)
    unwatched = setup.add(4, watched=False)
    monkeypatch.setattr(setup.host, "subscriptions", lambda: [replace(setup.get(), note=[2])])

    report = setup.run(manual=True)
    row = report["rows"][0]
    assert report["planned"] == 2 and row["new"] == 4, report
    assert row["watched_through"] == 3
    assert {"可清理 2 集", "已看至 E03"} <= {
        node["text"] for node in ui_nodes([views.series_panel(report, row)])
    }
    assert row["error"] == "" and setup.get().start_episode == 1
    assert first.exists() and later.exists() and unwatched.exists()


def test_episode_watch_proof_applies_to_multiple_mp_versions(setup):
    original = setup.add(1, watched=False, version="first")
    alternate = setup.add(1, watched=True, version="second")
    unseen = setup.add(2, watched=False)
    setup.episodes[1].ratingKey = 201
    setup.episodes[1].media[0].parts[0].file = "/plex/S01E01.different-version.mkv"

    report = setup.run()
    assert not report["rows"][0]["error"] and report["removed"] == 1, report
    assert len(report["rows"][0]["files"]) == 2 and setup.get().start_episode == 2
    assert not original.exists() and not alternate.exists() and unseen.exists()
    assert all((setup.download / file.name).is_file() for file in (original, alternate))


def test_a_playing_copy_protects_every_version_of_the_episode(setup):
    original = setup.add(1, version="first")
    alternate = setup.add(1, watched=False, version="second")
    second = setup.add(2)
    setup.episodes[1].ratingKey = 201
    setup.plex.sessions = lambda: [NS(ratingKey=201)]

    report = setup.run()
    assert report["removed"] == 0 and setup.get().start_episode == 1, report
    assert all(path.exists() for path in (original, alternate, second))


def test_file_with_watch_evidence_is_removed_after_other_versions(setup):
    combined = setup.add(1, 3)
    alternate = setup.add(2, version="alternate", watched=False)
    lookup = setup.plex.fetchItem

    def fetch(key):
        if key == 103 and not combined.exists():
            raise LookupError("Plex has already rescanned the deleted file")
        return lookup(key)

    setup.plex.fetchItem = fetch
    report = setup.run()
    assert report["removed"] == 3 and not report["rows"][0]["error"], report
    assert not combined.exists() and not alternate.exists()


def test_watch_progress_from_a_different_season_never_applies(setup):
    current = setup.add(1, watched=False)
    other_season = video(5, "S02E05.mkv")
    other_season.parentIndex = 2
    setup.episodes.append(other_season)

    report = setup.run()
    assert current.exists() and report["removed"] == 0 and setup.get().start_episode == 1, report


def test_next_episode_outside_current_library_waits_for_organization(setup):
    first = setup.add(1)

    report = setup.run(manual=True)
    row = report["rows"][0]
    assert report["planned"] == 1 and row["new"] == 2, report
    assert row["boundary"] == "waiting" and "E02 起暂无" in row["note"]
    assert row["error"] == "" and first.exists()


@pytest.mark.parametrize("organized", [False, True])
def test_empty_plex_show_is_waiting_only_without_organized_episodes(setup, organized):
    if organized:
        setup.add(1)
    setup.plex.library.search = lambda **kwargs: []

    report = setup.run(manual=True)
    row = report["rows"][0]
    assert report["planned"] == 0 and row["new"] == setup.get().start_episode == 1, report
    if organized:
        assert row["error"] == "Plex 当前媒体库没有这部剧"
    else:
        assert row["error"] == "" and row["boundary"] == "waiting"


def plex_history(setup, **event_overrides):
    setup.show.title = "星海"
    setup.show.librarySectionID = 5
    setup.section.search.return_value = [setup.show]
    setup.plex.myPlexAccount = lambda: NS(username="viewer", id=900)
    setup.plex.systemAccounts = lambda: [NS(name="viewer", id=7), NS(name="other", id=8)]
    page = ET.Element("MediaContainer", totalSize="1")
    event = dict(
        accountID="7",
        librarySectionID="5",
        type="episode",
        grandparentTitle="星海",
        parentIndex="1",
        index="1",
        viewedAt="1790000000",
        historyKey="/status/sessions/history/123",
    )
    ET.SubElement(page, "Video", event | event_overrides)
    setup.plex.query = Mock(return_value=page)
    setup.plex.library.sectionByID = {5: setup.section}.__getitem__


def test_later_watch_progress_covers_a_missing_episode_in_the_same_pack(setup, monkeypatch):
    missing, current = setup.add(1, torrent="batch"), setup.add(2, torrent="batch")
    torrent_manifest(setup, monkeypatch, {"batch": [missing.name, current.name]})
    missing.unlink()
    setup.episodes.pop(0)
    plex_history(setup)

    check = setup.run(manual=True)
    assert check["rows"][0]["new"] == 3 and check["planned"] == 1, check
    assert check["rows"][0]["files"][0]["status"] == "已看且库文件缺失"
    setup.plex.query.assert_not_called()
    assert current.exists() and setup.get().start_episode == 1

    report = setup.run()
    assert report["removed"] == 1 and setup.get().start_episode == 3, report
    assert not report["errors"] and not report["rows"][0]["error"], report
    assert not current.exists()
    assert all((setup.managed_download / item.name).exists() for item in (missing, current))


def test_missing_episode_history_uses_the_selected_user_identity(setup):
    missing = setup.add(1)
    missing.unlink()
    setup.episodes.clear()
    plex_history(setup, accountID="8")
    user = NS(id=900, title="other", username="", get_token=lambda _: "switched-token")
    account = NS(id=100, title="viewer", username="viewer", users=lambda: [user])
    switched = NS(machineIdentifier="test", _token="switched-token", library=setup.plex.library)
    setup.plex.myPlexAccount = lambda: account
    setup.plex.switchUser = lambda _: switched
    setup.config["user"] = "900"

    check = setup.run(manual=True)
    assert check["rows"][0]["new"] == 2 and check["planned"] == 0, check
    assert setup.plex.query.call_args.kwargs["params"]["accountID"] == "8"


@pytest.mark.parametrize("shared", [False, True])
def test_ambiguous_seed_of_absent_episode_cannot_block_or_split_other_packs(setup, db, monkeypatch, shared):
    missing = setup.add(1, torrent="first-hash")
    current = setup.add(2, torrent="current-hash")
    missing.unlink()
    setup.episodes.pop(0)
    plex_history(setup)
    db.add(
        DownloadFiles(
            download_hash="stale-hash",
            downloader="test-downloader",
            fullpath=str(setup.managed_download / missing.name),
            savepath=str(setup.managed_download),
            filepath=missing.name,
            state=1,
        )
    )
    names = [missing.name, current.name] if shared else [current.name]
    torrent_manifest(setup, monkeypatch, {"current-hash": names})

    report = setup.run()
    assert report["removed"] == (0 if shared else 1), report
    assert setup.get().start_episode == (2 if shared else 3)
    assert current.exists() == shared
    assert (setup.managed_download / missing.name).exists()
    assert (setup.managed_download / current.name).exists()


@pytest.mark.parametrize("case", ["other-account", "old-history", "path-present", "unknown-pack-member"])
def test_missing_episode_requires_verified_history_absence_and_whole_pack(setup, monkeypatch, case):
    missing = setup.add(1, torrent="batch")
    current = setup.add(2, torrent="batch", watched=case == "unknown-pack-member")
    names = [missing.name, current.name]
    if case == "unknown-pack-member":
        names.append("S01E03.mkv")
        (setup.managed_download / names[-1]).write_bytes(b"sample")
    torrent_manifest(setup, monkeypatch, {"batch": names})
    setup.episodes.pop(0)
    if case != "path-present":
        missing.unlink()
    overrides = {"other-account": {"accountID": "8"}, "old-history": {"viewedAt": "1700000000"}}
    plex_history(setup, **overrides.get(case, {}))

    report = setup.run()
    assert report["removed"] == 0 and setup.get().start_episode == 1 and current.exists(), report
    assert bool(report["rows"][0].get("retained_torrent")) == (case == "unknown-pack-member")


@pytest.mark.parametrize("case", ["verified", "wrong-version", "unavailable"])
def test_stale_shared_hash_requires_exact_source_in_the_correct_inventory(setup, db, monkeypatch, case):
    first = setup.add(1, torrent="first-torrent")
    second = setup.add(2, torrent="first-torrent")
    db.add(
        DownloadHistory(
            type="电视剧",
            media_source="themoviedb",
            media_id="925",
            title="星海",
            seasons="S01",
            episodes="E02",
            path=str(setup.managed_download),
            downloader="test-downloader",
            download_hash="other-torrent",
        )
    )
    inventories = {"first-torrent": [first.name]}
    if case != "unavailable":
        inventories["other-torrent"] = [second.name if case == "verified" else "Other.S01E02.mkv"]
    torrent_manifest(setup, monkeypatch, inventories)

    report = setup.run()
    verified = case == "verified"
    assert report["removed"] == (2 if verified else 1), report
    assert setup.get().start_episode == (3 if verified else 2)
    assert not first.exists() and second.exists() != verified
    assert bool(report["rows"][0].get("retained_torrent")) != verified


@pytest.mark.parametrize("case", ["exact", "missing-manifest", "ambiguous", "unchecked-member"])
def test_live_content_path_only_identifies_candidates_for_a_complete_seed(setup, db, monkeypatch, case):
    first = setup.add(1, torrent="wrong-hash")
    second = setup.add(2, torrent="wrong-hash")
    db.add(
        DownloadHistory(
            type="电视剧",
            media_source="themoviedb",
            media_id="925",
            title="星海",
            seasons="S01",
            episodes="E02",
            path=str(setup.managed_download),
            downloader="test-downloader",
            download_hash="unavailable-old-release",
        )
    )
    verified = [second.name]
    if case == "missing-manifest":
        verified = []
    if case == "unchecked-member":
        verified.append("S01E03.mkv")
    files = {"wrong-hash": [first.name], "current": verified, "another": ["Other.S01E02.mkv"]}
    if case == "ambiguous":
        files["another"] = [second.name]
    folder = str(setup.managed_download)
    torrent_manifest(setup, monkeypatch, files, paths={"current": folder, "another": folder})

    report = setup.run()
    can_remove = case == "exact"
    assert report["removed"] == (2 if can_remove else 1), report
    assert setup.get().start_episode == (3 if can_remove else 2)
    assert not first.exists() and second.exists() != can_remove
    assert bool(report["rows"][0].get("retained_torrent")) != can_remove


@pytest.mark.parametrize("mode", ["storage", "episodes"])
def test_torrent_stays_until_all_episodes_are_watched(setup, monkeypatch, mode):
    first = setup.add(1, torrent="pack-a")
    second = setup.add(2, torrent="pack-a", watched=False)
    torrent_manifest(setup, monkeypatch, {"pack-a": [first.name, second.name, "info.nfo"]})
    setup.config.update(trigger_mode=mode, episode_threshold=1)

    report = setup.run()
    assert report["removed"] == 0 and report["rows"][0]["retained_torrent"]
    assert first.exists() and second.exists() and setup.get().start_episode == 1
    assert setup.run(manual=True)["planned"] == 0

    setup.episodes[1].viewCount = 1
    report = setup.run()
    assert report["removed"] == 2 and not report["rows"][0].get("retained_torrent")
    assert setup.get().start_episode == 3
    assert not first.exists() and not second.exists()
    assert (setup.managed_download / first.name).exists() and (setup.managed_download / second.name).exists()


def test_torrent_video_missing_from_library_keeps_other_members(setup, monkeypatch):
    first = setup.add(1, torrent="pack-a")
    torrent_manifest(setup, monkeypatch, {"pack-a": [first.name, "S01E02.mkv"]})
    result = setup.run()
    assert result["removed"] == 0 and result["rows"][0]["retained_torrent"]
    assert setup.get().start_episode == 1 and first.exists()


def test_earlier_complete_torrent_can_be_cleaned_before_retained_torrent(setup, monkeypatch):
    earlier = setup.add(1, torrent="pack-a")
    first = setup.add(2, torrent="pack-b")
    second = setup.add(3, torrent="pack-b", watched=False)
    torrent_manifest(setup, monkeypatch, {"pack-a": [earlier.name], "pack-b": [first.name, second.name]})
    report = setup.run()
    assert report["removed"] == 1 and report["rows"][0]["retained_torrent"]
    assert setup.get().start_episode == 2
    assert not earlier.exists() and first.exists() and second.exists()


def test_interleaved_torrents_are_kept_when_boundary_would_split_them(setup, monkeypatch):
    one = setup.add(1, torrent="pack-a")
    two = setup.add(2, torrent="pack-b")
    three = setup.add(3, torrent="pack-a")
    four = setup.add(4, torrent="pack-b", watched=False)
    torrent_manifest(setup, monkeypatch, {"pack-a": [one.name, three.name], "pack-b": [two.name, four.name]})
    report = setup.run()
    assert report["removed"] == 0 and report["rows"][0]["retained_torrent"]
    assert setup.get().start_episode == 1 and all(path.exists() for path in (one, two, three, four))


def test_download_history_recovers_torrent_membership_when_transfer_hash_is_missing(setup, db, monkeypatch):
    target = setup.add(1)
    src = setup.download / target.name
    db.add(
        DownloadFiles(
            download_hash="pack-a",
            downloader="test-downloader",
            fullpath=str(src),
            savepath=str(src.parent),
            filepath=src.name,
            state=1,
        )
    )
    torrent_manifest(setup, monkeypatch, {"pack-a": [target.name, "S01E02.mkv"]})
    monkeypatch.setattr(
        setup.host.chain,
        "list_torrents",
        lambda **kw: [
            NS(downloader="test-downloader", hash="pack-a", save_path=str(src.parent)),
        ],
    )
    report = setup.run()
    assert report["removed"] == 0 and report["rows"][0]["retained_torrent"]
    assert target.exists() and setup.get().start_episode == 1


@pytest.mark.parametrize(
    ("inventory", "reason"),
    [
        ("missing-task", "原下载器「test-downloader」及已启用下载器均未返回该种子任务"),
        ("missing-path", "下载器「test-downloader」未返回该任务的保存路径"),
        ("missing-files", "无法读取完整的种子文件清单"),
    ],
)
def test_unavailable_downloader_retains_torrent(setup, monkeypatch, inventory, reason):
    target = setup.add(1, torrent="pack-a")
    torrent_manifest(setup, monkeypatch, {"pack-a": []})
    if inventory != "missing-files":
        tasks = (
            []
            if inventory == "missing-task"
            else [NS(downloader="test-downloader", hash="pack-a", save_path=None)]
        )
        monkeypatch.setattr(setup.host.chain, "list_torrents", lambda **kwargs: tasks)
    report = setup.run()
    assert report["removed"] == 0 and report["rows"][0]["retained_torrent"]
    assert reason in report["rows"][0]["note"]
    assert target.exists() and setup.get().start_episode == 1


@pytest.mark.parametrize("case", ["verified", "unwatched", "different-path", "ambiguous"])
def test_migrated_torrent_requires_unique_hash_and_complete_local_manifest(setup, monkeypatch, case):
    first = setup.add(1, torrent="pack-a")
    second = setup.add(2, torrent="pack-a", watched=case != "unwatched")
    matches = [NS(downloader="new-downloader", hash="PACK-A", save_path=str(setup.managed_download))]
    if case == "different-path":
        matches[0].save_path = str(setup.download)
    if case == "ambiguous":
        matches.append(NS(downloader="other-downloader", hash="pack-a", save_path=str(setup.managed_download)))

    def list_torrents(*, hashs, downloader, include_all_tags):
        if hashs is None:
            assert case == "different-path" and downloader is None and include_all_tags
            return matches
        assert hashs == ["pack-a"] and include_all_tags
        return [] if downloader == "test-downloader" else matches

    def files(key, *, downloader):
        assert key == "pack-a" and downloader == "new-downloader"
        return [NS(name=first.name), NS(name=second.name)]

    monkeypatch.setattr(setup.host.chain, "list_torrents", list_torrents)
    monkeypatch.setattr(setup.host.chain, "torrent_files", files)
    report = setup.run()

    if case == "verified":
        assert report["removed"] == 2 and setup.get().start_episode == 3
        assert not first.exists() and not second.exists()
    else:
        assert report["removed"] == 0 and report["rows"][0]["retained_torrent"]
        assert first.exists() and second.exists() and setup.get().start_episode == 1
    assert (setup.managed_download / first.name).exists() and (setup.managed_download / second.name).exists()


def test_torrent_inventory_change_blocks_before_subscription_advance(setup, monkeypatch):
    first = setup.add(1, torrent="pack-a")
    videos = torrent_manifest(setup, monkeypatch, {"pack-a": [first.name]})
    original = setup.host.torrent_videos

    def add_member_after_scan(torrent):
        manifest = original(torrent)
        videos["pack-a"].append("S01E02.mkv")
        return manifest

    monkeypatch.setattr(setup.host, "torrent_videos", add_member_after_scan)
    report = setup.run()
    assert report["rows"][0]["error"]
    assert report["removed"] == 0 and setup.get().start_episode == 1 and first.exists()


@pytest.mark.parametrize("archived", [False, True])
def test_torrent_removal_retries_from_journal_without_removing_sources(
    setup, monkeypatch, finish_subscription, archived
):
    first, second = setup.add(1, torrent="pack-a"), setup.add(2, torrent="pack-a")
    torrent_manifest(setup, monkeypatch, {"pack-a": [first.name, second.name]})
    if archived:
        finish_subscription()
        (archive,) = setup.host.managed_subscriptions()
        setup.config["subscriptions"] = [selection(archive)]
    original = engine.inspect_file

    def fail_second(record, *args, **kwargs):
        if kwargs.get("remove") and record.first == 2:
            raise PermissionError()
        return original(record, *args, **kwargs)

    with monkeypatch.context() as changes:
        changes.setattr(engine, "inspect_file", fail_second)
        assert setup.run()["removed"] == 1
    assert not first.exists() and second.exists()
    assert setup.run()["removed"] == 1 and not second.exists()
    assert all((setup.managed_download / path.name).exists() for path in (first, second))


def test_late_plex_change_keeps_pack_before_first_unlink(setup, monkeypatch):
    first, second = setup.add(1, torrent="pack-a"), setup.add(2, torrent="pack-a")
    torrent_manifest(setup, monkeypatch, {"pack-a": [first.name, second.name]})
    original = setup.host.advance

    def change_watch_status(sub, new):
        original(sub, new)
        setup.episodes[1].viewCount = 0

    monkeypatch.setattr(setup.host, "advance", change_watch_status)
    report = setup.run()
    assert report["removed"] == 0 and first.exists() and second.exists()
    assert report["rows"][0]["files"][0]["status"] == "等待重新核验"
    setup.episodes[1].viewCount = 1
    assert setup.run()["removed"] == 2


def test_source_in_download_directory_without_torrent_evidence_is_protected(setup):
    target = setup.add(1)
    get = setup.system.get
    setup.system.get = lambda key: [{**config, "download_path": str(setup.download)} for config in get(key)]
    report = setup.run()
    assert report["removed"] == 0 and target.exists() and setup.get().start_episode == 1
    assert report["rows"][0]["retained_torrent"]
