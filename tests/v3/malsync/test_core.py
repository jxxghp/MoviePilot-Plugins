"""列表读取、季数匹配和手动指定的用例，不访问网络。"""

from datetime import date
from typing import Any, Optional

import pytest

from app.plugins.malsync import core


def _resolver(
    mapping: Optional[dict] = None,
    infos: Optional[dict] = None,
    seasons: Optional[dict] = None,
    episodes: Optional[dict] = None,
    found: Any = None,
) -> core.Resolver:
    """用预置数据构造匹配器。"""
    infos = infos or {}
    return core.Resolver(
        mapping or {},
        lambda ids: {mal_id: infos[mal_id] for mal_id in ids if mal_id in infos},
        lambda tmdb_id: (seasons or {}).get(tmdb_id, []),
        lambda tmdb_id, season: (episodes or {}).get((tmdb_id, season), []),
        lambda *_: found,
    )


def _row(mal_id: int) -> dict:
    """一条 MAL 列表记录。"""
    return {"anime_id": mal_id, "anime_title": f"t{mal_id}", "anime_media_type_string": "TV", "status": 6}


def test_username_accepts_name_and_profile_url():
    """用户名、个人页和列表页地址都能识别。"""
    assert core.parse_username(" Foo_1 ") == "Foo_1"
    assert core.parse_username("https://myanimelist.net/profile/Foo-1?x=1") == "Foo-1"
    assert core.parse_username("https://myanimelist.net/animelist/Foo") == "Foo"


@pytest.mark.parametrize("value", ["", "a/../b", "a b"])
def test_username_rejects_unsafe_text(value):
    """空值和会改变请求地址的内容不能当作用户名。"""
    with pytest.raises(core.MalError):
        core.parse_username(value)


def test_list_reads_every_page():
    """第一页满 300 条时继续读下一页。"""
    urls = []

    def get(url: str) -> tuple:
        urls.append(url)
        return 200, [_row(i) for i in range(300)] if "offset=0" in url else [_row(999)]

    assert len(core.fetch_list(get, "u", [6])) == 301
    assert len(urls) == 2


def test_list_failure_is_never_treated_as_partial_list():
    """中途失败必须报错，不能把半份列表当成完整列表。"""

    def get(url: str) -> tuple:
        return (200, [_row(i) for i in range(300)]) if "offset=0" in url else (500, None)

    with pytest.raises(core.MalError):
        core.fetch_list(get, "u", [6])


def test_list_longer_than_the_limit_is_not_truncated_silently():
    """超过能读的上限时报错，不能把前面一部分当成完整列表。"""
    with pytest.raises(core.MalError, match="太长"):
        core.fetch_list(lambda _: (200, [_row(i) for i in range(core.PAGE_SIZE)]), "u", [6])


def test_private_list_explains_the_cause():
    """列表没公开时，提示里要说明原因。"""
    with pytest.raises(core.MalError, match="公开"):
        core.fetch_list(lambda _: (400, None), "u", [6])


def test_first_season_uses_mapping():
    """第一季直接用对照表，并用首播日期核对。"""
    resolver = _resolver(
        {"1": ["tv", 10, 1]},
        {1: core.Info(start=date(2027, 1, 8))},
        {10: [core.Season(0, None), core.Season(1, date(2027, 1, 7))]},
    )
    result = resolver.resolve(core.Entry(1, "x"))
    assert (result.state, result.tmdb_id, result.season, result.start_episode) == ("ok", 10, 1, None)


def test_sequel_is_found_through_prequels():
    """对照表里没有的续作，沿前作找到剧集，再按日期定季数。"""
    infos = {3: core.Info(start=date(2027, 1, 19), prequels=[2]), 2: core.Info(prequels=[1]), 1: core.Info()}
    seasons = {10: [core.Season(1, date(2025, 1, 11)), core.Season(2, date(2027, 1, 18))]}
    result = _resolver({"1": ["tv", 10, 1]}, infos, seasons).resolve(core.Entry(3, "x"))
    assert (result.state, result.season) == ("ok", 2)


def test_sequel_without_air_date_waits():
    """TMDB 还没有播出日期时等待，不猜季数。"""
    infos = {2: core.Info(start=date(2027, 1, 19), prequels=[1])}
    seasons = {10: [core.Season(1, date(2025, 1, 11)), core.Season(2, None)]}
    assert _resolver({"1": ["tv", 10, 1]}, infos, seasons).resolve(core.Entry(2, "x")).state == "wait"


def test_split_cour_starts_from_later_episode():
    """TMDB 把两部分并成一季时，从后半部分的第一集开始。"""
    infos = {2: core.Info(start=date(2027, 1, 9), prequels=[1])}
    aired = [(number, date(2025, 10, 1)) for number in range(1, 13)]
    aired += [(13, date(2027, 1, 10)), (14, date(2027, 1, 17))]
    seasons = {10: [core.Season(1, date(2015, 10, 5)), core.Season(3, date(2025, 10, 5))]}
    result = _resolver({"1": ["tv", 10, 3]}, infos, seasons, {(10, 3): aired}).resolve(core.Entry(2, "x"))
    assert (result.state, result.season, result.start_episode) == ("ok", 3, 13)


def test_mapped_season_with_wrong_date_needs_confirmation():
    """对照表给出的季日期对不上时不订阅。"""
    resolver = _resolver(
        {"1": ["tv", 10, 1]}, {1: core.Info(start=date(2027, 1, 9))}, {10: [core.Season(1, date(2020, 1, 1))]}
    )
    assert resolver.resolve(core.Entry(1, "x")).state == "unsure"


@pytest.mark.parametrize(("aired", "state"), [(date(2027, 1, 9), "ok"), (date(2019, 1, 9), "unsure")])
def test_search_result_must_match_date(aired, state):
    """按名字搜到的条目也要核对日期。"""
    infos = {1: core.Info(native="名", start=date(2027, 1, 9), year=2027)}
    resolver = _resolver({}, infos, {7: [core.Season(1, aired)]}, found=(7, None))
    assert resolver.resolve(core.Entry(1, "x")).state == state


def test_nothing_found_waits():
    """搜不到时等待重试。"""
    infos = {1: core.Info(native="名", start=date(2027, 1, 9), year=2027)}
    assert _resolver({}, infos).resolve(core.Entry(1, "x")).state == "wait"


def test_original_work_never_matches_mid_season():
    """不是续作的条目，不能落到别的番的中间集数。"""
    infos = {1: core.Info(native="名", start=date(2027, 1, 9))}
    resolver = _resolver(
        {}, infos, {7: [core.Season(1, date(2026, 10, 1))]}, {(7, 1): [(15, date(2027, 1, 9))]}, (7, None)
    )
    assert resolver.resolve(core.Entry(1, "x")).state == "unsure"


def test_movie_and_ova():
    """剧场版按电影处理，年份不符要确认；OVA 不处理。"""
    assert _resolver({"1": ["movie", 5, None]}).resolve(core.Entry(1, "x", "Movie")).kind == "movie"
    wrong_year = _resolver({}, {1: core.Info(year=2027)}, found=(5, date(2020, 1, 1)))
    assert wrong_year.resolve(core.Entry(1, "x", "Movie")).state == "unsure"
    assert _resolver().resolve(core.Entry(1, "x", "OVA")).state == "skip"


def test_prequel_loop_terminates():
    """前作关系成环时也能结束。"""
    infos = {1: core.Info(prequels=[2], start=date(2027, 1, 1)), 2: core.Info(prequels=[1])}
    assert _resolver({}, infos).resolve(core.Entry(1, "x")).state == "wait"


def test_compact_mapping_keeps_usable_rows():
    """只保留有 TMDB 编号的条目。"""
    rows = [
        {"mal_id": 1, "themoviedb_id": {"tv": 9}, "season": {"tmdb": 2}},
        {"mal_id": 2},
        {"mal_id": 3, "themoviedb_id": {"movie": [4, 5]}},
    ]
    assert core.compact_mapping(rows) == {"1": ["tv", 9, 2], "3": ["movie", 4, None]}


def test_overrides():
    """手动指定支持剧集、起始集、电影和跳过，写错时报错。"""
    result = core.parse_overrides("1=9:S2:E13\n2=movie:8\n3=skip # 不看\n\n")
    assert (result[1].season, result[1].start_episode, result[2].kind, result[3].state) == (2, 13, "movie", "skip")
    with pytest.raises(core.MalError):
        core.parse_overrides("abc")
