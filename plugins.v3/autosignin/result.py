"""签到结果及页面证据校验，禁止用登录状态或缺失按钮推断签到完成。"""

import re
from typing import NamedTuple

from app.adapters.network.cloudflare import under_challenge
from app.sdk.network import SiteUtils
from lxml import etree

# 宿主只认三个挑战页标题，这里补充常见的挑战与拦截页标题片段。
CHALLENGE_TITLE_HINTS = (
    'just a moment', 'attention required', 'checking your browser',
    'verifying you are human', 'one more step', 'ddos-guard',
    '请稍候', '人机验证', '安全验证',
)
# 挑战页与拦截页的正文特征；不用单独的 challenge-platform，正常页面也会注入 jsd 脚本。
CHALLENGE_BODY_MARKERS = (
    'cf_chl_opt', 'challenge-platform/h/', 'orchestrate/chl_page', 'cf-browser-verification',
    'cf-error-details', 'attention required! | cloudflare',
    'verifying you are human', 'enable javascript and cookies to continue',
    'checking your browser before accessing',
)


class SiteResult(NamedTuple):
    """分别保留请求动作的完成状态与登录证据，登录保号不能冒充签到。"""

    site_name: str
    message: str
    success: bool
    logged_in: bool = False
    # 展示文案细化时沿用原文本匹配自定义正则，不持久化此字段。
    retry_message: str = ""
    # 仅由通用签到分支提供固定说明，回退成功时不转发原始错误或站点返回值。
    fallback_reason: str = ""

    @classmethod
    def login_only(cls, site_name: str, reason: str) -> "SiteResult":
        """只确认登录，附加安全诊断不改变重试语义。"""
        original = "登录成功，签到未确认"
        if not reason:
            return cls(site_name, original, False, True)
        return cls(site_name, f"{original}（{reason}）", False, True, retry_message=original)

    @property
    def completed(self) -> bool:
        """已签到或确认登录均完成本轮访问任务，签到 API 仍单独使用 success。"""
        return self.success or self.logged_in


def merge_failure_messages(*messages: str) -> str:
    """移除动作前缀后去重失败原因，保留不同入口返回的全部实际原因。"""
    reasons = []
    for message in messages:
        for part in re.split(r"[；;]", str(message or "")):
            reason = re.sub(r"^(?:模拟登录|登录|签到)失败\s*[，,:：]?\s*", "", part.strip()).strip()
            key = re.sub(r"\s+", " ", reason).rstrip("！!。.")
            if key and all(key != existing[0] for existing in reasons):
                reasons.append((key, reason))
    return "；".join(reason for _, reason in reasons)


def visible_html(source: str) -> str:
    """移除脚本、注释和显式隐藏内容，避免把模板中的成功提示当作实际结果。"""
    document = etree.HTML(source or "")
    if document is None:
        return ""
    for node in document.xpath(
        "//head | //script | //style | //template | //noscript | //textarea | //comment() | "
        "//*[@hidden or @aria-hidden='true'] | //input[@type='hidden']"
    ):
        parent = node.getparent()
        if parent is not None:
            if node.tail:
                previous = node.getprevious()
                if previous is None:
                    parent.text = (parent.text or "") + node.tail
                else:
                    previous.tail = (previous.tail or "") + node.tail
            parent.remove(node)
    for node in document.xpath("//*[@style]"):
        if re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", node.get("style", ""), re.IGNORECASE):
            parent = node.getparent()
            if parent is not None:
                parent.remove(node)
    return etree.tostring(document, encoding="unicode", method="html")


def is_challenge_page(source: str) -> bool:
    """识别 Cloudflare、DDoS-GUARD 等挑战与拦截页，先按宿主既有特征，再补充标题和正文。"""
    if not source:
        return False
    if under_challenge(source):
        return True
    lowered = source.lower()
    if any(marker in lowered for marker in CHALLENGE_BODY_MARKERS):
        return True
    document = etree.HTML(source)
    if document is None:
        return False
    title = re.sub(r"\s+", " ", " ".join(document.xpath("//title//text()"))).strip().lower()
    return bool(title) and any(hint in title for hint in CHALLENGE_TITLE_HINTS)


def has_login_form(source: str) -> bool:
    """仅在可见页面确实要求输入密码时判定 Cookie 登录已失效。"""
    document = etree.HTML(visible_html(source))
    return document is not None and bool(document.xpath(
        "//input[translate(@type, 'PASSWORD', 'password')='password']"
    ))


def has_login_evidence(source: str) -> bool:
    """识别可见的用户导航或退出控件，兼容新模板且排除隐藏模板和登录表单。"""
    # 挑战页自带导航和外链，先排除，避免把人机验证页当成已登录。
    if is_challenge_page(source):
        return False
    source = visible_html(source)
    document = etree.HTML(source)
    if document is None or document.xpath("//input[translate(@type, 'PASSWORD', 'password')='password']"):
        return False
    if SiteUtils.is_logged_in(source):
        return True
    for node in document.xpath("//a | //button | //form | //*[@role='button'] | //shark-icon-button"):
        for attr in ("href", "action", "formaction", "data-url", "onclick", "lay-on"):
            if re.search(r"\b(?:logout|logoff|signout)\b", node.get(attr, ""), re.IGNORECASE):
                return True
        label = re.sub(r"\s+", "", "".join(node.itertext())).lower()
        if node.tag != "form" and label in {"退出登录", "退出登錄", "登出", "logout", "signout"}:
            return True
    return False


def has_signin_evidence(source: str) -> bool:
    """只接受可见的完成状态或本次奖励，未完成表单和否定提示优先拒绝。"""
    # 挑战页上的说明文案不是当天签到凭据。
    if is_challenge_page(source):
        return False
    document = etree.HTML(visible_html(source))
    if document is None or document.xpath("//input[@type='password']"):
        return False
    text = re.sub(r"\s+", " ", " ".join(document.itertext())).strip()
    compact = re.sub(r"\s+", "", text)
    if re.search(r"(?:签到|簽到)(?:失败|失敗|未成功)|(?:未|没有|沒有)(?:签到|簽到)成功", compact):
        return False
    # 带验证码或提交按钮的签到表单仍等待用户操作，页面上的说明不构成成功证据。
    for node in document.xpath("//input[@type='submit'] | //button"):
        label = re.sub(r"\s+", "", node.get("value") or "".join(node.itertext())).lower()
        if label in {"签到", "簽到", "立即签到", "立即簽到", "每日签到", "打卡", "checkin", "checkinnow"}:
            return False
    for node in document.iter():
        label = re.sub(r"\s+", "", "".join(node.itertext()))
        if re.fullmatch(r"(?:您|你)?(?:今天|今日)?(?:尚未|还未|還未|未|没有|沒有)(?:签到|簽到)[！!。.]?", label):
            return False
    for node in document.iter():
        if node.tag == "input" and node.get("type", "").lower() not in {"button", "submit"}:
            continue
        label = re.sub(r"\s+", "", node.get("value") or "".join(node.itertext()))
        if re.fullmatch(
                r"(?:签到成功|簽到成功|(?:今日|今天)(?:已签到|已簽到|已经签到|已經簽到)|已经打卡)[✓✔✅]?[！!。.]?"
                r"(?:[（(]连续\d+天[，,]今日获得\d+魔力值[）)])?",
                label):
            return True
        # 裸状态仅接受独立接口回执或签到状态控件，日历图例和历史单元格不是当天证据。
        if re.fullmatch(r"(?:已签到|已簽到|已经签到|已經簽到)[！!。.]?", label) and (
                re.sub(r"\s+", "", source or "") == label or node.tag in {"input", "button"} or
                (node.tag == "a" and "attendance.php" in node.get("href", ""))):
            return True
    # NexusPHP 的当前用户签到结果；普通奖励说明或累计天数不是当天签到凭据。
    # 学校（btschool）的到账提示是一次性文案“今天签到您获得X点魔力值”，只在签到响应里出现。
    return bool(re.search(
        r"(?:您|你)(?:今天|今日)(?:已(?:经)?签(?:到|过到)|已經簽到)(?:过|過|了)|"
        r"(?:本次|此次)(?:签到|簽到)(?:您)?(?:获得|獲得)(?:了)?\d|(?:签到|簽到)已得\d|"
        r"(?:今天|今日)(?:签到|簽到)(?:您|你)?(?:获得|獲得)(?:了)?\d+(?:点|點)魔力值",
        compact,
    ) or re.search(
        r"You have already attend, no refresh please\.|"
        r"You have already attended \d+ days, Continuous \d+ days, this time you will get \d+ bonus\.",
        text,
        re.IGNORECASE,
    ))
