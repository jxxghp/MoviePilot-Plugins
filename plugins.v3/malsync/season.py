"""解析 MAL 当季页面，并配上中文名、中文简介和中文标签。纯逻辑，网络访问由调用方注入。"""
from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Any, Iterable, Optional

from lxml import html as lxml_html

SEASONS = {"winter": ("冬", 1), "spring": ("春", 4), "summer": ("夏", 7), "fall": ("秋", 10)}
SECTIONS = {"TV (New)": "TV 新番", "TV (Continuing)": "TV 续播", "ONA": "网络动画", "OVA": "OVA", "Movie": "剧场版",
            "Special": "特别篇", "TV Special": "特别篇"}
SOURCES = {
    "Manga": "漫画", "Light novel": "轻小说", "Web manga": "网络漫画", "Web novel": "网络小说", "Novel": "小说", "Original": "原创",
    "Game": "游戏", "Visual novel": "视觉小说", "4-koma manga": "四格漫画", "Mixed media": "跨媒体", "Card game": "卡牌", "Music": "音乐",
    "Book": "书籍", "Picture book": "绘本", "Radio": "广播", "Other": "其他", "Unknown": "未知",
}
TAGS = {
    # 类型
    "Action": "动作", "Adventure": "冒险", "Avant Garde": "先锋", "Award Winning": "获奖", "Boys Love": "BL", "Comedy": "喜剧",
    "Drama": "剧情", "Fantasy": "奇幻", "Girls Love": "百合", "Gourmet": "美食", "Horror": "恐怖", "Mystery": "悬疑", "Romance": "恋爱",
    "Sci-Fi": "科幻", "Slice of Life": "日常", "Sports": "运动", "Supernatural": "超自然", "Suspense": "惊悚", "Ecchi": "卖肉",
    "Erotica": "情色", "Hentai": "里番",
    # 主题
    "Adult Cast": "成人主角", "Anthropomorphic": "拟人", "CGDCT": "萌系日常", "Childcare": "育儿", "Combat Sports": "格斗竞技",
    "Crossdressing": "异装", "Delinquents": "不良少年", "Detective": "侦探", "Educational": "科普", "Gag Humor": "搞笑", "Gore": "血腥",
    "Harem": "后宫", "High Stakes Game": "赌局", "Historical": "历史", "Idols (Female)": "女偶像", "Idols (Male)": "男偶像",
    "Isekai": "异世界", "Iyashikei": "治愈", "Love Polygon": "多角恋", "Love Status Quo": "暧昧拉扯", "Magical Sex Shift": "性转",
    "Mahou Shoujo": "魔法少女", "Martial Arts": "武术", "Mecha": "机战", "Medical": "医疗", "Military": "军事", "Music": "音乐",
    "Mythology": "神话", "Organized Crime": "黑帮", "Otaku Culture": "宅文化", "Parody": "恶搞", "Performing Arts": "舞台表演",
    "Pets": "宠物", "Psychological": "心理", "Racing": "赛车", "Reincarnation": "转生", "Reverse Harem": "逆后宫", "Samurai": "武士",
    "School": "校园", "Showbiz": "演艺圈", "Space": "太空", "Strategy Game": "策略游戏", "Super Power": "超能力", "Survival": "生存",
    "Team Sports": "团队运动", "Time Travel": "时间旅行", "Urban Fantasy": "都市奇幻", "Vampire": "吸血鬼", "Video Game": "电子游戏",
    "Villainess": "恶役千金", "Visual Arts": "美术", "Workplace": "职场",
    # 受众
    "Shounen": "少年", "Shoujo": "少女", "Seinen": "青年", "Josei": "女性", "Kids": "儿童",
}


# Bangumi 标签里混着声优、公司、年份，只留下能帮人选番的词
BANGUMI_TAGS = set("""
战斗 日常 搞笑 奇幻 恋爱 校园 异世界 喜剧 治愈 百合 热血 后宫 冒险 穿越 青春 科幻 轻百合 女性向 少年向 少女向 青年向 子供向 乙女向 泡面番 悬疑 厕纸
纯爱 龙傲天 凤傲天 风傲天 魔法 萝莉 萌 萌系 职场 音乐 转生 玄幻 卖肉 偶像 运动 群像 剧情 励志 竞技 魔法少女 推理 超能力 异能 历史 战争 催泪 猎奇
抽象 乙女 美食 肉 科普 恋爱喜剧 机战 正太 扭曲 重制 党争 性转 公路片 旅行 亲情 乐队 致郁 网游 成长 恐怖 轮回 文艺 耽美 智斗 单元剧 末世 恶役
恶役大小姐 逆天 妖怪 社团 童话 温馨 魔女 复仇 中华风 中国风 古风 宫廷 胃疼 棒球 都市 杀手 恶搞 怪异 忍者 外传 体育 灵异 空气系 无厘头 落语 政治
修仙 幼驯染 青梅竹马 辣妹 伪娘 现代 僵尸 误解系 黑道 猫 机器人 旅游 吸血鬼 人外 架空 摇滚 少女乐队 大叔 大女主 勇者 机娘 武侠 巨大娘 叔妹 王道
黑暗 兄妹 姐弟 师生 年上 年下 社畜 赛车 足球 篮球 排球 格斗 侦探 犯罪 医疗 宠物 动物 恶魔 天使 死神 龙 精灵 迷宫 经营 种田 慢生活 养成 续命 复古
半年番 年番 原创 BL GL NTR
""".split())
# 两边叫法不同的合并成一个，免得同一部番同时挂着「喜剧」和「搞笑」
TAG_ALIAS = {
    "轻百": "轻百合", "真百": "百合", "GL": "百合", "耽美": "BL", "泡面": "泡面番", "萌豚": "萌系", "萌": "萌系", "萌系日常": "萌系", "公路": "公路片",
    "肉": "卖肉", "肉番": "卖肉", "女主": "大女主", "风傲天": "凤傲天", "动作": "战斗", "喜剧": "搞笑", "少年": "少年向", "少女": "少女向", "青年": "青年向",
    "女性": "女性向", "儿童": "子供向", "乙女": "乙女向", "恶役": "恶役大小姐", "恶役千金": "恶役大小姐", "女偶像": "偶像", "男偶像": "偶像", "黑帮": "黑道",
    "体育": "运动", "团队运动": "运动", "格斗竞技": "格斗", "异能": "超能力", "旅游": "旅行", "中国风": "中华风",
}


def bangumi_tags(subject: Optional[dict], limit: int = 8) -> list[str]:
    """取 Bangumi 用户打得最多的标签，去掉声优、公司、年份和改编来源。"""
    if not subject:
        return []
    ranked = sorted(subject.get("tags") or [], key=lambda tag: -(tag.get("count") or 0))
    names = [tag.get("name") or "" for tag in ranked] + list(subject.get("meta_tags") or [])
    names = [TAG_ALIAS.get(name, name) for name in names]
    return [name for name in dict.fromkeys(names) if name in BANGUMI_TAGS][:limit]


def merge_tags(bangumi: Iterable[str], genres: Iterable[str]) -> list[str]:
    """Bangumi 标签在前，MAL 类型补在后面，同义的只留一个。"""
    return list(dict.fromkeys(TAG_ALIAS.get(name, name) for name in [*bangumi, *genres]))


def upcoming(today: date) -> tuple[int, str]:
    """默认显示哪一季：提前两周切到下一季，方便选番。"""
    day = date.fromordinal(today.toordinal() + 14)
    return day.year, list(SEASONS)[(day.month - 1) // 3]


def months(year: int, season: str) -> list[tuple[int, int]]:
    """这一季对应的月份，外加前一个月，兼顾提前开播的。"""
    first = SEASONS[season][1]
    before = (year - 1, 12) if first == 1 else (year, first - 1)
    return [before] + [(year, first + i) for i in range(3)]


def page_url(year: int, season: str) -> str:
    """当季页面地址。"""
    if season not in SEASONS or not 1950 <= int(year) <= 2100:
        raise ValueError("季度不对")
    return f"https://myanimelist.net/anime/season/{int(year)}/{season}"


def _text(node: Any) -> str:
    return re.sub(r"\s+", " ", node.text_content()).strip() if node is not None else ""


def _one(node: Any, path: str) -> Any:
    found = node.xpath(path)
    return found[0] if found else None


def _cls(name: str) -> str:
    return f"contains(concat(' ',normalize-space(@class),' '),' {name} ')"


def _count(text: str) -> int:
    """读数字，允许千分位逗号；不是数字时算 0，不影响其他条目。"""
    digits = text.replace(",", "")
    return int(digits) if re.fullmatch(r"[0-9]+", digits) else 0


def parse_season(source: str) -> list[dict]:
    """解析页面里的全部条目，保留 MAL 自己的关注人数。"""
    root = lxml_html.fromstring(source)
    result: dict[int, dict] = {}
    for block in root.xpath(f"//div[{_cls('seasonal-anime-list')}]"):
        section = _text(_one(block, f".//div[{_cls('anime-header')}]"))
        for card in block.xpath(f".//div[{_cls('js-seasonal-anime')}]"):
            link = _one(card, f".//a[{_cls('link-title')}]")
            found = re.search(r"/anime/(\d+)", link.get("href", "")) if link is not None else None
            if not found:
                continue
            mal_id = int(found.group(1))
            props: dict[str, list[str]] = {}
            for prop in card.xpath(f".//div[{_cls('property')}]"):
                name = _text(_one(prop, f".//span[{_cls('caption')}]")).rstrip("s")
                props[name] = [t for t in (_text(i) for i in prop.xpath(f".//span[{_cls('item')}]")) if t]
            genres = [_text(a) for a in card.xpath(f".//span[{_cls('genre')}]/a")]
            image = _one(card, f".//div[{_cls('image')}]//img")
            start = _text(_one(card, f".//span[{_cls('js-start_date')}]"))
            details = [_text(i) for i in card.xpath(f".//div[{_cls('info')}]//span[{_cls('item')}]")]
            episodes = next((hit for hit in (re.match(r"(\d+)\s*eps?\b", text) for text in details) if hit), None)
            score = _text(_one(card, f".//span[{_cls('js-score')}]"))
            synopsis = _text(_one(card, ".//p[contains(@class,'preline')]"))
            result.setdefault(mal_id, {
                "mal_id": mal_id, "title": _text(link), "english": _text(_one(card, f".//h3[{_cls('h3_anime_subtitle')}]")),
                "section": SECTIONS.get(section, section), "members": _count(_text(_one(card, f".//span[{_cls('js-members')}]"))),
                "score": float(score) if re.fullmatch(r"[0-9]+(\.[0-9]+)?", score) else 0.0,
                "date": f"{start[:4]}-{start[4:6]}-{start[6:8]}" if re.fullmatch(r"\d{8}", start) else "",
                "episodes": int(episodes.group(1)) if episodes else 0,
                "image": (image.get("src") or image.get("data-src") or "") if image is not None else "",
                "studios": [s for s in props.get("Studio", []) if s != "Unknown"],
                "source": SOURCES.get((props.get("Source") or [""])[0], (props.get("Source") or [""])[0]),
                "tags": [TAGS.get(t, t) for t in dict.fromkeys(genres + props.get("Theme", []) + props.get("Demographic", []))],
                "adult": "Hentai" in genres,
                "synopsis": "" if synopsis.startswith("(No synopsis") or synopsis.startswith("No synopsis") else synopsis,
            })
    return sorted(result.values(), key=lambda item: -item["members"])


def is_chinese(text: Optional[str]) -> bool:
    """有汉字且没有假名才算中文，避免把没翻译的日文名当成中文名。"""
    return bool(text and re.search(r"[\u4e00-\u9fff]", text) and not re.search(r"[\u3041-\u3096\u30a1-\u30fa]", text))


def normalize(title: str) -> str:
    """统一全半角、大小写和标点，用于比较日文原名。"""
    text = unicodedata.normalize("NFKC", title or "").lower()
    return re.sub(r"[\W_]+", "", text)


def match_bangumi(native: str, start: str, subjects: Iterable[dict]) -> Optional[dict]:
    """按日文原名和首播日匹配 Bangumi 条目。名字完全一致，或一方包含另一方且日期相差不超过 3 天。"""
    name = normalize(native)
    if not name:
        return None
    best = None
    for subject in subjects:
        other = normalize(subject.get("name") or "")
        if not other:
            continue
        if other == name:
            return subject
        try:
            gap = abs((date.fromisoformat(subject.get("date") or "") - date.fromisoformat(start)).days)
        except ValueError:
            continue
        if gap <= 3 and min(len(name), len(other)) >= 4 and (name in other or other in name):
            best = best or subject
    return best


def parse_links(rows: list[dict]) -> dict[int, dict]:
    """把 bangumi-data 的一个月数据整理成 {MAL 编号: {Bangumi 编号, 中文名}}。"""
    result = {}
    for row in rows:
        sites = {site.get("site"): str(site.get("id") or "") for site in row.get("sites") or []}
        if not sites.get("mal", "").isdigit() or not sites.get("bangumi", "").isdigit():
            continue
        names = (row.get("titleTranslate") or {}).get("zh-Hans") or [""]
        result[int(sites["mal"])] = {"id": int(sites["bangumi"]), "name": row.get("title") or "", "name_cn": names[0]}
    return result


def slim(subject: dict) -> dict:
    """只留下页面要用的 Bangumi 字段。"""
    return {"id": subject.get("id"), "name": subject.get("name") or "", "name_cn": subject.get("name_cn") or "",
            "summary": subject.get("summary") or "", "meta_tags": subject.get("meta_tags") or [],
            "tags": [{"name": t.get("name"), "count": t.get("count")} for t in (subject.get("tags") or [])[:30]]}


def season_number(*titles: str) -> Optional[int]:
    """从 MAL 或日文标题里取第几季。"""
    for title in titles:
        for pattern in (r"(\d+)(?:st|nd|rd|th) Season", r"Season (\d+)", r"第\s*(\d+)\s*[期季]"):
            found = re.search(pattern, title or "", re.I)
            if found:
                return int(found.group(1))
    return None


def localize(item: dict, native: str, tmdb: Optional[dict], bangumi: Optional[dict], sequel: bool = False) -> dict:
    """选中文名和简介：TMDB 优先，其次 Bangumi，都没有就保留日文原名，不做机翻。

    续作反过来先用 Bangumi 的名字：它带「第二季」，TMDB 各季共用一个剧名。
    """
    tmdb, bangumi = tmdb or {}, bangumi or {}
    choices = [(tmdb.get("title"), "TMDB"), (bangumi.get("name_cn"), "Bangumi"),
               (bangumi.get("name") if is_chinese(bangumi.get("name")) else "", "Bangumi")]
    if sequel:
        choices = choices[1:] + choices[:1]
    title, origin = next(((t, o) for t, o in choices if is_chinese(t)), (native or item["title"], ""))
    number = season_number(item["title"], native) if origin == "TMDB" else None
    if number and number > 1 and not re.search(r"第.{1,3}[季期]", title):
        title = f"{title} 第 {number} 季"
    plots = [(tmdb.get("overview"), "TMDB"), (bangumi.get("summary"), "Bangumi")]
    plot, plot_origin = next(((t.strip(), o) for t, o in plots if is_chinese(t)), (item["synopsis"], "MAL" if item["synopsis"] else ""))
    return {**item, "name": title, "name_from": origin, "native": native, "plot": plot, "plot_from": plot_origin, "bgm_tags": bangumi_tags(bangumi)}
