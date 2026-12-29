"""MAL 季度页面解析、中文名和标签的用例。"""

from datetime import date

import pytest

from app.plugins.malsync import season

_CARD = """<div class="seasonal-anime-list js-x"><div class="anime-header">TV (New)</div>
<div class="js-seasonal-anime seasonal-anime">
<h2><a class="link-title" href="https://myanimelist.net/anime/{mal_id}/X">{title}</a></h2>
<span class="js-members">{members}</span><span class="js-score">7.5</span><span class="js-start_date">20270110</span>
<div class="info"><span class="item">Jan 10, 2027</span><span class="item"><span>12 eps</span></span></div>
<span class="genre"><a>{genre}</a></span><div class="image"><img src="a.webp"></div><p class="preline">Text</p>
<div class="property"><span class="caption">Studios</span><span class="item">A</span><span class="item">B</span></div>
<div class="property"><span class="caption">Source</span><span class="item">Light novel</span></div>
<div class="property"><span class="caption">Themes</span><span class="item">Isekai</span></div></div></div>"""
_ITEM = {"title": "Sakamoto Days 3rd Season", "synopsis": "English"}


def test_page_is_parsed_and_sorted_by_members():
    """按关注人数排序，并读出日期、集数、公司和翻译后的标签。"""
    cards = _CARD.format(mal_id=1, title="a", members=5, genre="Action")
    cards += _CARD.format(mal_id=2, title="b", members=9, genre="Hentai")
    adult, normal = season.parse_season(f"<html><body>{cards}</body></html>")
    assert (adult["mal_id"], adult["adult"], normal["mal_id"], normal["adult"]) == (2, True, 1, False)
    assert normal["tags"] == ["动作", "异世界"]
    assert normal["studios"] == ["A", "B"]
    assert normal["source"] == "轻小说"
    assert (normal["date"], normal["episodes"], normal["section"], normal["score"]) == ("2027-01-10", 12, "TV 新番", 7.5)


@pytest.mark.parametrize(("text", "members"), [("123,456", 123456), ("", 0), ("N/A", 0)])
def test_unexpected_member_format_does_not_break_the_page(text, members):
    """一部番的人数格式不对，不能让整页读不出来。"""
    cards = _CARD.format(mal_id=1, title="a", members=text, genre="Action")
    cards += _CARD.format(mal_id=2, title="b", members=9, genre="Action")
    rows = {row["mal_id"]: row["members"] for row in season.parse_season(f"<html><body>{cards}</body></html>")}
    assert rows == {1: members, 2: 9}


@pytest.mark.parametrize(
    ("text", "expected"), [("坂本日常", True), ("姫騎士様のヒモ", False), ("SEKIRO", False), (None, False)]
)
def test_chinese_detection(text, expected):
    """含假名或只有英文的名字不算中文名。"""
    assert season.is_chinese(text) is expected


def test_name_and_plot_priority():
    """中文名先用 TMDB，续作先用 Bangumi，都没有时保留日文名。"""
    tmdb = {"title": "坂本日常", "overview": "中文简介"}
    bangumi = {"name_cn": "坂本日常 第三季", "summary": "日本語です"}
    first = season.localize({"title": "X", "synopsis": ""}, "名", tmdb, bangumi)
    assert (first["name"], first["name_from"], first["plot_from"]) == ("坂本日常", "TMDB", "TMDB")
    assert season.localize(_ITEM, "名", tmdb, bangumi, True)["name"] == "坂本日常 第三季"
    assert season.localize(_ITEM, "名", tmdb, None, True)["name"] == "坂本日常 第 3 季"
    none = season.localize(_ITEM, "ヒモ", None, {"name_cn": "", "name": "ヒモ", "summary": ""})
    assert (none["name"], none["name_from"], none["plot_from"]) == ("ヒモ", "", "MAL")


def test_bangumi_match_needs_name_and_date():
    """忽略全半角和大小写，但日期必须接近。"""
    rows = [
        {"name": "別の話", "date": "2027-01-10"},
        {"name": "ＳＡＫＡＭＯＴＯ　ＤＡＹＳ 第2期", "date": "2027-01-19"},
        {"name": "長い名前の作品 完結編", "date": "2027-01-11"},
    ]
    assert season.match_bangumi("SAKAMOTO DAYS 第2期", "2027-01-19", rows) is rows[1]
    assert season.match_bangumi("長い名前の作品", "2027-01-10", rows) is rows[2]
    assert season.match_bangumi("長い名前の作品", "2026-01-10", rows) is None
    assert season.match_bangumi("", "2027-01-10", rows) is None


def test_page_url_rejects_unknown_season():
    """季度参数不能改变请求路径。"""
    assert season.page_url(2027, "winter").endswith("/2027/winter")
    for year, name in ((2027, "../x"), (1, "fall")):
        with pytest.raises(ValueError):
            season.page_url(year, name)


def test_upcoming_season_and_months():
    """季末自动切到下一季，冬季番包含前一年 12 月。"""
    assert season.upcoming(date(2026, 12, 29)) == (2027, "winter")
    assert season.upcoming(date(2026, 12, 1)) == (2026, "fall")
    assert season.upcoming(date(2027, 3, 20)) == (2027, "spring")
    assert season.months(2027, "winter") == [(2026, 12), (2027, 1), (2027, 2), (2027, 3)]


def test_synonym_tags_are_merged():
    """Bangumi 标签在前，同义的 MAL 类型不重复显示。"""
    assert season.merge_tags(["战斗", "搞笑"], ["动作", "喜剧", "少年", "超自然"]) == ["战斗", "搞笑", "少年向", "超自然"]
    known = season.BANGUMI_TAGS | set(season.TAGS.values())
    assert all(value in known and value not in season.TAG_ALIAS for value in season.TAG_ALIAS.values())


def test_links_connect_mal_and_bangumi():
    """只收同时有 MAL 和 Bangumi 编号的条目。"""
    both = [{"site": "bangumi", "id": "609035"}, {"site": "mal", "id": "62978"}]
    rows = [
        {"title": "魔", "titleTranslate": {"zh-Hans": ["译"]}, "sites": both},
        {"title": "x", "sites": [{"site": "mal", "id": "5"}]},
    ]
    assert season.parse_links(rows) == {62978: {"id": 609035, "name": "魔", "name_cn": "译"}}
