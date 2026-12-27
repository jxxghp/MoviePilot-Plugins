"""仅访问公开资料，外部请求不复用媒体服务器的认证会话。"""

import json
import re
import time
from urllib.parse import quote

from app.sdk.config import settings
from app.sdk.network import RequestUtils
from app.sdk.utilities import convert
from bs4 import BeautifulSoup


def external_get(url, *, timeout, stream=False, params=None):
    """每次读取宿主代理；不跟随跳转，不在代理失败后改为直连。"""
    if (
        params
        and "api_key" in params
        and not url.startswith("https://api.themoviedb.org/3/")
    ):
        raise ValueError("不允许向该来源传递密钥")
    response = RequestUtils(proxies=settings.PROXY, verify=True).get_res(
        url,
        params=params,
        raise_exception=True,
        timeout=timeout,
        stream=stream,
        allow_redirects=False,
    )
    if response is None:
        raise ValueError("MP 网络策略未放行")
    return response


def generic(text):
    """识别空标题或纯集号占位符。"""
    return not (text or "").strip() or bool(
        re.fullmatch(
            r"(?:第\s*\d+\s*[集话期]|(?:episode|ep|e|s\d+e)?\s*\d+)",
            text.strip(),
            re.IGNORECASE,
        )
    )


def useful(s):
    """排除过短的简介和站点提示。"""
    return bool(
        s
        and len(s.strip()) >= 15
        and re.search("[一-鿿]", s)
        and not re.search("暂无.{0,10}简介|帮助我们完善|尚无简介|暂无剧情|暂无介绍", s)
    )


def page(url):
    """读取公开页面，仅允许同一 TMDB 编号的规范化跳转。"""

    def fetch(address):
        """限制单次响应大小，防止意外加载过大页面。"""
        with external_get(address, timeout=(4, 10), stream=True) as response:
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 8 * 1024 * 1024:
                    raise ValueError("页面过大")
            return (
                response.status_code,
                response.headers.get("Location", ""),
                bytes(data),
            )

    status, dest, data = fetch(url)
    match = re.fullmatch(
        r"https://www.themoviedb.org/(tv/\d+/season/\d+|movie/\d+)\?language=zh-CN", url
    )
    if match:
        slug = (
            match[1].replace("/season/", r"-[^/?]+/season/")
            if match[1].startswith("tv/")
            else match[1] + r"-[^/?]+"
        )
    if (
        match
        and status in (301, 302)
        and re.fullmatch(rf"/{slug}\?language=zh-CN", dest)
    ):
        status, _, data = fetch("https://www.themoviedb.org" + dest)
    if status != 200:
        raise ValueError("HTTP " + str(status))
    return BeautifulSoup(data, "html.parser")


def aliases(series):
    """只使用媒体库已经关联的名称，保留季号及版本差异。"""
    result = []
    for name in (
        series.get("Name"),
        series.get("OriginalTitle"),
        *(series.get("AlternateTitles") or []),
    ):
        if isinstance(name, str) and name.strip():
            for v in [name.strip(), convert(name.strip(), "zh-hans")]:
                if v not in result:
                    result.append(v)
    return result[:5]


def tmdb(series, season):
    """核对剧名和季号后解析各集资料。"""
    sid = series["ProviderIds"]["Tmdb"]
    if not str(sid).isdigit():
        return {}
    soup = page(f"https://www.themoviedb.org/tv/{sid}/season/{season}?language=zh-CN")
    if not soup.title or not any(
        soup.title.text.startswith(name + ":") for name in aliases(series)
    ):
        return {}
    data = {}
    for row in soup.select("div.episode"):
        a = row.select_one('h3 a[href*="/episode/"]')
        if not a:
            continue
        m = re.search(rf"/season/{season}/episode/(\d+)(?:\?|$)", a["href"])
        if not m:
            continue
        plot = next(
            (p.get_text(strip=True) for p in row.select("p") if useful(p.text)), ""
        )
        img = row.select_one("img.backdrop")
        src = img.get("src", "") if img else ""
        data[int(m[1])] = (
            a.get_text(strip=True),
            plot,
            re.sub("/w227_and_h127_face/", "/w780/", src),
        )
    return data


def album(series, season):
    """限定已关联的爱奇艺专辑，移除分享参数。"""
    if season != 1:
        return ""
    urls = [
        (series.get("ProviderIds") or {}).get("Official Website"),
        series.get("HomePageUrl"),
    ]
    urls.extend(
        x.get("Url") for x in series.get("ExternalUrls") or [] if isinstance(x, dict)
    )
    paths = set()
    for url in urls:
        m = re.fullmatch(
            r"https?://(?:m|www)[.]iqiyi[.]com/(a_[a-zA-Z0-9_]+[.]html)(?:[?#].*)?",
            str(url),
        )
        if m:
            paths.add(m[1])
    return "https://www.iqiyi.com/" + paths.pop() if len(paths) == 1 else ""


def iqiyi(series, season):
    """只读取公开专辑中的正片条目。"""
    if season != 1:
        return {}
    url = album(series, season)
    if not re.fullmatch(r"https?://www\.iqiyi\.com/a_\w+\.html", url):
        return {}
    soup = page(url.replace("http:", "https:"))
    name = next(
        (
            n
            for n in aliases(series)
            if soup.title and soup.title.text.startswith(n + "-")
        ),
        None,
    )
    if not name:
        return {}
    data = {}
    html = str(soup)
    for match in re.finditer(r'"(?:epsodelist|episodeList)"\s*:\s*', html):
        try:
            entries = json.JSONDecoder().raw_decode(html[match.end() :])[0]
        except ValueError:
            continue
        if not isinstance(entries, list):
            continue
        for x in entries:
            if not isinstance(x, dict) or not re.fullmatch(
                "[1-9][0-9]{0,4}", str(x.get("order"))
            ):
                continue
            n = int(x["order"])
            if re.sub(r"\s", "", str(x.get("shortTitle") or "")) != name + f"第{n}集":
                continue
            data[n] = (
                x.get("subtitle") or "",
                x.get("description") or "",
                (x.get("imageUrl") or "").replace("http:", "https:"),
            )
    return data


class Guide:
    """按年份和演员核验同名剧，查找缺少的中文分集资料。"""

    base = "https://www.tvzn.com"

    def __init__(self, series, season):
        """核验剧集身份后缓存目录链接。"""
        self.links = {}
        names = [v for v in aliases(series) if re.fullmatch("[一-鿿]{2,20}", v)]
        if season != 1 or not names:
            return
        sid = series["ProviderIds"].get("Tmdb")
        if not sid:
            return
        for name in names[:2]:
            s = page(self.base + "/search.aspx?keyword=" + quote(name))
            if any(a.get_text(strip=True) == name for a in s.select("a[href]")):
                break
        self.name = name
        roots = {
            a["href"]
            for a in s.select("a[href]")
            if a.get_text(strip=True) == name and re.fullmatch("/[0-9]+/", a["href"])
        }
        if len(roots) != 1:
            return
        root = roots.pop()
        s = page(self.base + root)
        text = s.get_text(strip=True)
        if not s.title or not s.title.text.startswith(name + "剧情介绍"):
            return
        year = re.search(r"\((\d{4})\)", series.get("Path", "")) or re.fullmatch(
            r"(\d{4})", str(series.get("ProductionYear", ""))
        )
        cast = {
            a["Name"]
            for a in series.get("People", [])
            if a.get("Type") == "Actor" and len(a["Name"]) > 1
        }
        if (
            not year
            or not re.search(year[1] + r"\s*年", text)
            or sum(a in text for a in cast) < 2
        ):
            return
        self.root = root
        self.pages = set()
        self.read(s)

    def read(self, s):
        """建立集号和实际详情地址的映射。"""
        for a in s.select("a[href]"):
            if not re.fullmatch(self.root + r"juqingjieshao/\d+\.html", a["href"]):
                continue
            m = re.fullmatch(
                r"(?:" + re.escape(self.name) + r")?第\s*(\d+)\s*集(.*)",
                a.get_text(strip=True),
            )
            if m:
                self.links[int(m[1])] = (
                    a["href"],
                    m[2].replace("剧情介绍", "").strip(),
                )

    def episode(self, n):
        """按需查询并核对单集详情页。"""
        if not hasattr(self, "root"):
            return ("", "", "")
        num = (n - 1) // 6 + 1
        if n not in self.links and num not in self.pages:
            self.pages.add(num)
            self.read(
                page(
                    self.base
                    + self.root
                    + "juqingjieshao"
                    + (str(num) if num > 1 else "")
                    + ".html"
                )
            )
        if n not in self.links:
            return ("", "", "")
        path, title = self.links[n]
        time.sleep(0.7)
        soup = page(self.base + path)
        if not soup.title or not soup.title.text.startswith(
            self.name + f"第{n}集剧情介绍"
        ):
            return ("", "", "")
        paragraphs = [
            x.get_text(strip=True)
            for x in soup.select(".episode__body p")
            if useful(x.text)
        ]
        img = soup.find("img", alt=self.name + f"第{n}集剧照")
        return (
            title,
            "".join(paragraphs[:2])[:500].rsplit("。", 1)[0]
            + ("。" if paragraphs else ""),
            img.get("src", "") if img else "",
        )


def pictures(url):
    """同一个 TMDB 文件优先使用官方图片域名。"""
    match = re.fullmatch(
        r"https://(?:media[.]themoviedb[.]org|image[.]tmdb[.]org)/t/p/[a-zA-Z0-9_]+/([a-zA-Z0-9_-]+[.]jpg)",
        url,
    )
    if match:
        for size in ("w780", "w300"):
            yield "https://image.tmdb.org/t/p/" + size + "/" + match[1]
    else:
        yield url


def picture(url):
    """限制剧照来源、类型及大小。"""
    if not re.fullmatch(
        r"https://(?:pic\d+\.iqiyipic\.com|media\.themoviedb\.org|image\.tmdb\.org|tvzn-episode-images-1344514045\.cos\.ap-guangzhou\.myqcloud\.com)/[a-zA-Z0-9_./-]+\.jpg",
        url,
    ):
        return None
    with external_get(url, stream=True, timeout=8) as r:
        if r.status_code != 200:
            raise ValueError("HTTP " + str(r.status_code))
        data = r.raw.read(5_000_001)
        if (
            3000 < len(data) <= 5_000_000
            and data.startswith(b"\xff\xd8")
            and data.endswith(b"\xff\xd9")
        ):
            return data
        raise ValueError("剧照格式或大小异常")
