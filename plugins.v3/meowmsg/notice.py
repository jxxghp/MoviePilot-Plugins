"""将 MoviePilot V3 的消息内容转换为 MeoW 的 JSON 和查询参数（v2.3.1 精简防超长双布局版）。"""

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from html import escape
from pathlib import PureWindowsPath
import struct
import threading
from typing import Any
from urllib.parse import urlsplit

from app.sdk.config import settings
from app.sdk.network import RequestUtils


MP_ICON = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Frontend/v3/public/android-chrome-192x192.png"
DEFAULT_CARD_WIDTH = 260
_HTML_MSG_BUDGET = 1450  # 远低于 MeoW ~2KB 限制，防止触发 413 导致退化为纯文本摘要
_RATIO_CACHE_LIMIT = 256
_RATIO_CACHE: OrderedDict[str, float] = OrderedDict()
_RATIO_LOCK = threading.Lock()


def as_mapping(value: Any) -> Mapping:
    """兼容事件字典及宿主的 Pydantic 消息对象。"""
    if isinstance(value, Mapping):
        return value
    dump = getattr(value, "model_dump", None) or getattr(value, "to_dict", None)
    result = dump() if callable(dump) else None
    return result if isinstance(result, Mapping) else {}


def clean(value: Any) -> str:
    """仅将字符串作为消息文本处理。"""
    return value.strip() if isinstance(value, str) else ""


def web_url(value: Any, *, relative: bool = False) -> str:
    """仅传递网页地址；使用 MP 对外地址补全相对路由。"""
    url = clean(value)
    if not url or "\\" in url or url.startswith("//") or any(ord(c) < 32 or ord(c) == 127 for c in url):
        return ""
    if relative and url.startswith(("/", "#/", "?")):
        url = settings.MP_DOMAIN(url) or ""
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("http", "https") and parts.hostname and parts.username is None
                and not any(c.isspace() for c in parts.netloc)):
            _ = parts.port
            return url
    except ValueError:
        pass
    return ""


def clip_units(text: str, limit: int) -> str:
    """按 UTF-16 代码单元裁剪，同时保留完整的 Unicode 字符。"""
    raw = text.encode("utf-16-le")
    if len(raw) <= limit * 2:
        return text
    return raw[: (limit - 1) * 2].decode("utf-16-le", errors="ignore").rstrip() + "…"


# ----------------------------------------------------------------------
# 纯 Python 轻量图片尺寸探测（仅读前 32KB 文件头，走宿主代理，零第三方依赖）
# ----------------------------------------------------------------------
def parse_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """从 PNG / JPEG / WebP / GIF / BMP 文件头解析像素宽高 (width, height)。"""
    n = len(data)
    if n < 10:
        return None

    if n >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return w, h

    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        if w > 0 and h > 0:
            return w, h

    if n >= 26 and data[:2] == b"BM":
        w, h = struct.unpack("<ii", data[18:26])
        if w > 0 and abs(h) > 0:
            return w, abs(h)

    if n >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X":
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            if w > 0 and h > 0:
                return w, h
        elif chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            w &= 0x3FFF
            h &= 0x3FFF
            if w > 0 and h > 0:
                return w, h
        elif chunk == b"VP8L" and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            if w > 0 and h > 0:
                return w, h

    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 4 <= n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2:
                break
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    if w > 0 and h > 0:
                        return w, h
                break
            i += seg_len

    return None


def _guess_ratio_by_hint(url: str, hint: str) -> float:
    """网络探测超时或失败时，按字段来源与 URL 关键词给出合理比例。"""
    low = url.lower()
    if url == MP_ICON or "icon" in low or "192x192" in low or "avatar" in low:
        return 1.0
    if hint == "poster" or "poster" in low:
        return 0.667
    if hint == "backdrop" or "backdrop" in low or "still" in low or "fanart" in low:
        return 1.778
    return 1.5


def probe_image_ratio(url: str, *, hint: str = "", timeout: float = 1.5) -> float:
    """轻量探测图片宽高比 (width / height)，带线程安全内存缓存。"""
    if not url:
        return 1.5
    if url == MP_ICON:
        return 1.0
    with _RATIO_LOCK:
        cached = _RATIO_CACHE.get(url)
        if cached is not None:
            _RATIO_CACHE.move_to_end(url)
            return cached

    ratio: float | None = None
    response = None
    try:
        proxies = getattr(settings, "PROXY", None)
        req = RequestUtils(timeout=timeout, proxies=proxies, headers={"Range": "bytes=0-32767"})
        response = req.get_res(url, stream=True)
        if response is not None and 200 <= getattr(response, "status_code", 0) < 300:
            buf = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                buf.extend(chunk)
                dims = parse_image_dimensions(bytes(buf))
                if dims is not None:
                    w, h = dims
                    ratio = max(0.35, min(3.5, w / h))
                    break
                if len(buf) >= 65536:
                    break
    except Exception:
        ratio = None
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass

    if ratio is None:
        return _guess_ratio_by_hint(url, hint)

    with _RATIO_LOCK:
        _RATIO_CACHE[url] = ratio
        _RATIO_CACHE.move_to_end(url)
        while len(_RATIO_CACHE) > _RATIO_CACHE_LIMIT:
            _RATIO_CACHE.popitem(last=False)
    return ratio


# ----------------------------------------------------------------------
# 按需精简 CSS + 精准高度估算 + 极简防超长渲染
# ----------------------------------------------------------------------
def _line_width(line: str) -> int:
    return sum(1 if ord(ch) < 128 else 2 for ch in line)


def _estimate_lines(text: str, cols: int) -> int:
    total = 0
    for line in text.splitlines() or [""]:
        width = _line_width(line)
        total += max(1, (width + cols - 1) // cols)
    return total


def _estimate_sections_vw(sections: list[tuple[str, str]], *, portrait: bool) -> float:
    h_cols, b_cols = (24, 25) if portrait else (35, 37)
    h_line, b_line = (7.4, 7.6) if portrait else (7.7, 8.0)
    total = 0.0
    for idx, (heading, content) in enumerate(sections):
        if heading:
            total += _estimate_lines(heading, h_cols) * h_line + 0.8
        if content:
            total += _estimate_lines(content, b_cols) * b_line
        if idx < len(sections) - 1:
            total += 2.0
    return total


def estimate_html_height(
    layout: str,
    ratio: float,
    sections: list[tuple[str, str]],
    button_count: int,
    *,
    has_extra_image: bool = False,
    card_width: int = DEFAULT_CARD_WIDTH,
    fixed_height: int = 0,
) -> int:
    """按 vw 布局比例与参考卡片宽度精准计算 MeoW htmlHeight。"""
    if fixed_height and fixed_height > 0:
        return max(100, min(1200, int(fixed_height)))

    cw = max(180, min(500, int(card_width or DEFAULT_CARD_WIDTH)))
    total_actions = button_count + (1 if has_extra_image else 0)
    action_vw = (2.4 + ((total_actions + 1) // 2) * 9.5) if total_actions > 0 else 0.0

    if layout == "portrait":
        poster_vw = min(32.0 / max(ratio, 0.35), 54.0)
        text_vw = _estimate_sections_vw(sections, portrait=True)
        body_vw = max(poster_vw, text_vw)
    elif layout == "landscape":
        image_vw = min(100.0 / max(ratio, 0.5), 68.0)
        text_vw = _estimate_sections_vw(sections, portrait=False)
        body_vw = image_vw + (2.4 + text_vw if text_vw > 0 else 0.0)
    else:
        body_vw = _estimate_sections_vw(sections, portrait=False)

    total_vw = 2.0 + body_vw + action_vw + 4.5
    if has_extra_image:
        total_vw = max(total_vw, 66.0)

    height = int(round(total_vw * (cw / 100.0)))
    return max(110, min(620, height))


def _lockscreen_preview(text: str, *, has_picture: bool) -> str:
    """构造无 HTML 标签的锁屏推送摘要，并用零宽占位换行把 <style> 挤出锁屏预览区。"""
    compact = " ".join(line.strip() for line in text.splitlines() if line.strip())
    if not compact:
        compact = "[海报图文消息]" if has_picture else "点击查看详情"
    preview = clip_units(compact, 72)
    return f"{preview}\n\u200b\n\u200b\n\u200b\n"


def _build_css(layout: str, *, has_actions: bool, has_extra: bool) -> str:
    """按当前消息实际元素生成极简 CSS（约 260~560 字节），杜绝 413 超长。"""
    rules = [
        "*{box-sizing:border-box}",
        "body{margin:0;font-size:0;line-height:0;color:transparent}",
        ".c{font:5.2vw/1.48 sans-serif;color:#222;word-break:break-word;padding:1vw 0}",
        ".h{font-weight:600;margin:0 0 .6vw;color:#111}",
        ".s{margin:0 0 2vw}.s:last-child{margin:0}.b{white-space:pre-line}",
    ]
    if layout == "portrait":
        rules.append(
            ".r{display:flex;gap:3.2vw;align-items:flex-start}"
            ".p{width:32vw;flex:none;height:auto;max-height:54vw;object-fit:cover;border-radius:2.5vw;display:block}"
            ".t{flex:1;min-width:0;font-size:5vw}"
        )
    elif layout == "landscape":
        rules.append(
            ".p{width:100%;height:auto;max-height:66vw;object-fit:cover;border-radius:3vw;margin:0 0 2.4vw;display:block}"
        )
    if has_actions:
        rules.append(
            ".g{display:flex;flex-wrap:wrap;gap:2vw;margin-top:2.4vw}"
            ".k{display:inline-block;padding:1.4vw 3vw;border-radius:2vw;background:#f2effd;"
            "color:#6c47ff;text-decoration:none;font-size:4.4vw;font-weight:500}"
        )
    if has_extra:
        rules.append(
            "#w,.va,#w:checked~.vm{display:none}#w:checked~.va{display:block}"
            ".a{width:100%;height:auto;max-height:calc(100vh - 14vw);object-fit:contain;border-radius:3vw;display:block;margin:0 auto 2vw}"
        )
    dark = ".c{color:#eee}.h{color:#fff}" + (".k{background:#32285a;color:#d6ccff}" if has_actions else "")
    rules.append(f"@media(prefers-color-scheme:dark){{{dark}}}")
    return "".join(rules)


def _render_sections(sections: list[tuple[str, str]]) -> str:
    parts: list[str] = []
    for heading, content in sections:
        block: list[str] = []
        if heading:
            block.append(f'<div class=h>{escape(heading)}</div>')
        if content:
            block.append(f'<div class=b>{escape(content)}</div>')
        if block:
            parts.append(f'<div class=s>{"".join(block)}</div>')
    return "".join(parts)


def render_html(
    layout: str,
    picture: str,
    sections: list[tuple[str, str]],
    buttons: list[tuple[str, str]],
    *,
    extra_image: tuple[str, str] | None = None,
    preview_text: str = "",
) -> str:
    """构建锁屏净化、vw 自适应且字节极简的 HTML 卡片。"""
    sec_html = _render_sections(sections)

    if layout == "portrait" and picture:
        img = f'<img class=p src="{escape(picture)}">'
        if extra_image:
            img = f'<label for=w>{img}</label>'
        main_body = f'<div class=r>{img}<div class=t>{sec_html}</div></div>'
    elif layout == "landscape" and picture:
        img = f'<img class=p src="{escape(picture)}">'
        if extra_image:
            img = f'<label for=w>{img}</label>'
        main_body = f"{img}{sec_html}"
    else:
        main_body = sec_html

    actions: list[str] = []
    if extra_image:
        actions.append(f'<label class=k for=w>{escape(extra_image[0])} ⇄</label>')
    for label, url in buttons:
        actions.append(f'<a class=k href="{escape(url)}">{escape(label)}</a>')
    act_html = f'<div class=g>{"".join(actions)}</div>' if actions else ""

    if extra_image:
        _, alt_url = extra_image
        content = (
            '<input id=w type=checkbox>'
            f'<div class=vm>{main_body}{act_html}</div>'
            f'<div class=va><label for=w><img class=a src="{escape(alt_url)}"></label>'
            '<label class=k for=w>↩ 返回</label></div>'
        )
    else:
        content = f"{main_body}{act_html}"

    css = _build_css(layout, has_actions=bool(actions), has_extra=bool(extra_image))
    preview = _lockscreen_preview(preview_text, has_picture=bool(picture))
    return f"{preview}<style>{css}</style><div class=c>{content}</div>"


def render_mini_image_html(layout: str, picture: str, text: str) -> str:
    """当常规图文仍偶发 413 时，先降级到极简保图 HTML（<450 字节），保住海报显示。"""
    short = escape(clip_units(" ".join(text.split()), 90))
    preview = _lockscreen_preview(text, has_picture=True)
    if layout == "portrait":
        css = (
            "body{margin:0;font-size:0;line-height:0;color:transparent}"
            ".c{display:flex;gap:3vw;align-items:flex-start;font:5vw/1.45 sans-serif;color:#222}"
            ".p{width:32vw;flex:none;max-height:54vw;object-fit:cover;border-radius:2.5vw}"
        )
        return f'{preview}<style>{css}</style><div class=c><img class=p src="{escape(picture)}"><div>{short}</div></div>'
    css = (
        "body{margin:0;font-size:0;line-height:0;color:transparent}"
        ".c{font:5.2vw/1.48 sans-serif;color:#222}"
        ".p{width:100%;max-height:66vw;object-fit:cover;border-radius:3vw;margin-bottom:2vw;display:block}"
    )
    return f'{preview}<style>{css}</style><div class=c><img class=p src="{escape(picture)}"><div>{short}</div></div>'


@dataclass
class Notice:
    """同一条通知的标题、纯文本回退、HTML 正文、极简保图 HTML 及点击目标。"""

    title: str
    text: str
    html: str
    html_height: int
    url: str
    category: str
    icon_url: str = MP_ICON
    layout: str = "text"
    mini_html: str = ""
    mini_height: int = 160

    @property
    def mode_label(self) -> str:
        mapping = {
            "portrait": "左图右文",
            "landscape": "上图下文",
            "html": "富文本卡片",
            "text": "纯文本",
        }
        return mapping.get(self.layout, "纯文本")

    def payload(self, *, tier: str = "full") -> tuple[dict, dict]:
        """tier: full(完整卡片) -> mini_html(极简保图卡片) -> compact(纯文本摘要)。"""
        title = self.title or "MoviePilot"
        url = self.url
        if tier == "mini_html" and self.mini_html:
            title = clip_units(title, 72)
            body = self.mini_html
            url = url if len(url.encode("utf-8")) <= 300 else ""
            params = {"msgType": "html", "htmlHeight": self.mini_height}
        elif tier == "compact":
            title = clip_units(title, 72)
            body = clip_units(self.text or title, 560) + "\n（此通知为摘要）"
            url = url if len(url.encode("utf-8")) <= 350 else ""
            params = {}
        else:
            body = self.html or self.text or title
            params = {"msgType": "html", "htmlHeight": self.html_height} if self.html else {}

        payload = {"title": title, "msg": body, "imgUrl": self.icon_url or MP_ICON}
        if self.category:
            category = "".join(c for c in self.category if c.isprintable()).strip()[:10]
            if category:
                payload["category"] = category
        if url:
            payload["url"] = url
        return payload, params


def _fit_sections_to_budget(
    layout: str,
    picture: str,
    sections: list[tuple[str, str]],
    buttons: list[tuple[str, str]],
    extra_image: tuple[str, str] | None,
    preview_text: str,
) -> tuple[str, list[tuple[str, str]], tuple[str, str] | None]:
    """确保最终 HTML 字节数落在 MeoW 安全预算内，超预算时先精简正文，尽量保住主副图。"""
    html = render_html(
        layout, picture, sections, buttons, extra_image=extra_image, preview_text=preview_text
    )
    if len(html.encode("utf-8")) <= _HTML_MSG_BUDGET:
        return html, sections, extra_image

    # 第一步：压缩过长正文段到 180 字符
    trimmed_sections = [
        (clip_units(h, 40) if h else "", clip_units(c, 160) if c else "")
        for h, c in sections[:4]
    ]
    html = render_html(
        layout, picture, trimmed_sections, buttons[:2], extra_image=extra_image, preview_text=preview_text
    )
    if len(html.encode("utf-8")) <= _HTML_MSG_BUDGET:
        return html, trimmed_sections, extra_image

    # 第二步：若仍超预算（通常因 URL 极长），舍弃副图切换保住主海报与正文
    html = render_html(
        layout, picture, trimmed_sections[:2], buttons[:1], extra_image=None, preview_text=preview_text
    )
    return html, trimmed_sections[:2], None


def build_notice(
    data: Mapping,
    category: str,
    *,
    render_mode: str = "auto",
    layout_mode: str = "auto",
    image_priority: str = "poster",
    card_width: int = DEFAULT_CARD_WIDTH,
    html_height: int = 0,
    icon_url: str = "",
) -> Notice | None:
    """解析 V3 通知并按图片真实比例自动选择「左图右文 / 上图下文 / 原生纯文本」。"""
    rich = as_mapping(data.get("rich_content"))
    title = clean(data.get("title")) or clean(rich.get("title"))
    sections: list[tuple[str, str]] = []
    if clean(rich.get("title")) and clean(rich["title"]) != title:
        sections.append((clean(rich["title"]), ""))
    for block in rich.get("blocks") or []:
        item = as_mapping(block)
        heading, content = clean(item.get("title")), clean(item.get("text"))
        if heading or content:
            sections.append((heading, content))

    if not any(content for _, content in sections):
        fallback = clean(data.get("text")) or clean(data.get("rich_message"))
        if fallback and fallback != "\n".join(heading for heading, _ in sections):
            sections.append(("", fallback))

    caption = clean(data.get("voice_caption"))
    if caption and all(caption != content for _, content in sections):
        sections.append(("", caption))
    if data.get("file_path"):
        name = PureWindowsPath(clean(data.get("file_name")) or clean(data["file_path"])).name
        sections.append(("", f"附件：{name or '文件'}（请在原渠道查看）"))
    if data.get("voice_path"):
        sections.append(("", "语音请在原渠道收听"))

    image_ref = clean(data.get("image"))
    native = bool(data.get("native_image"))
    image = web_url(image_ref, relative=not native or image_ref.startswith(("/api/", "/static/")))
    poster = web_url(data.get("poster"), relative=True)
    backdrop = web_url(data.get("backdrop"), relative=True)

    prefer_image = native or image_priority == "image"
    ordered = (
        [(image, "image"), (poster, "poster"), (backdrop, "backdrop")]
        if prefer_image
        else [(poster, "poster"), (image, "image"), (backdrop, "backdrop")]
    )
    candidates: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for url, kind in ordered:
        if url and url not in seen_urls:
            seen_urls.add(url)
            candidates.append((url, kind))

    picture, picture_kind = candidates[0] if candidates else ("", "")
    other, other_kind = candidates[1] if len(candidates) > 1 else ("", "")

    if (image_ref and not image and native) or (not picture and (image_ref or data.get("poster") or data.get("backdrop"))):
        sections.append(("", "图片请在 MoviePilot 中查看"))

    extra_image: tuple[str, str] | None = None
    if other and other != picture:
        extra_label = "切换海报" if other_kind == "poster" else "切换配图"
        extra_image = (extra_label, other)

    link = web_url(data.get("link"), relative=True)
    buttons: list[tuple[str, str]] = []
    for row in data.get("buttons") or []:
        if not isinstance(row, (list, tuple)):
            continue
        for button in row:
            item = as_mapping(button)
            target = web_url(item.get("url"), relative=True)
            label = clean(item.get("text"))
            if target:
                buttons.append((label or "打开链接", target))
            elif label and item.get("callback_data"):
                sections.append(("", f"{label}（请在原渠道操作）"))

    if not (title or sections or picture or link or buttons):
        return None

    text_blocks: list[str] = []
    for heading, content in sections:
        if heading and content:
            text_blocks.append(f"▸ {heading}\n{content}")
        elif heading:
            text_blocks.append(f"▸ {heading}")
        elif content:
            text_blocks.append(content)
    text = "\n\n".join(text_blocks)
    if not text:
        text = title or ("查看图片" if picture else "打开链接")

    mode = render_mode if render_mode in ("auto", "html", "text") else "auto"
    use_html = (mode == "html") or (mode == "auto" and bool(picture or buttons))

    html = ""
    mini_html = ""
    calc_height = 0
    mini_height = 160
    final_layout = "text"

    if use_html:
        ratio = probe_image_ratio(picture, hint=picture_kind) if picture else 1.5
        if picture:
            if layout_mode == "portrait":
                final_layout = "portrait"
            elif layout_mode == "landscape":
                final_layout = "landscape"
            else:
                final_layout = "portrait" if ratio < 1.1 else "landscape"
        else:
            final_layout = "html"

        html, used_sections, used_extra = _fit_sections_to_budget(
            final_layout, picture, sections, buttons, extra_image, text
        )
        calc_height = estimate_html_height(
            final_layout,
            ratio,
            used_sections,
            len(buttons),
            has_extra_image=bool(used_extra),
            card_width=card_width,
            fixed_height=html_height,
        )
        if picture:
            mini_html = render_mini_image_html(final_layout, picture, text)
            mini_height = estimate_html_height(
                final_layout,
                ratio,
                [("", clip_units(text, 90))],
                0,
                has_extra_image=False,
                card_width=card_width,
                fixed_height=html_height,
            )

    target = link or (image if native else "") or picture
    if not target and buttons:
        target = buttons[0][1]

    final_icon = web_url(icon_url) or MP_ICON
    return Notice(
        title=title,
        text=text,
        html=html,
        html_height=calc_height,
        url=target,
        category=category,
        icon_url=final_icon,
        layout=final_layout,
        mini_html=mini_html,
        mini_height=mini_height,
    )
