"""
NexusPHP「签到」模块站点的表单式签到适配。

躺平（tangpt.top）与 PlayLet（playlet.cc）的签到入口已改为表单提交：
  GET  attendance.php → 未签到时只返回带提交按钮的签到表单，已签到时才展示签到结果
  POST attendance.php → 才真正执行签到（PlayLet 还需先提交图片验证码）
通用流程只 GET 一次，未签到时拿不到任何签到回执，因此永远被判为「登录成功，签到未确认」。
这里按站点真实契约解析并提交表单，再以提交回执与签到页状态双重复核。
"""

import re
from typing import Optional, Tuple
from urllib.parse import urljoin

from lxml import etree
from ruamel.yaml import CommentedMap

from app.adapters.external.ocr import OcrHelper
from app.plugins.autosignin.result import (has_login_evidence, has_login_form, has_signin_evidence,
                                          is_challenge_page, visible_html)
from app.plugins.autosignin.sites import _ISiteSigninHandler, match_site_domain
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.network import RequestUtils

# 站点在签到成功页之外给出的「今日已完成」回执，出现即视为当天已签到。
_REPEAT_MARKERS = ("已经签到过", "签到过了", "请勿重复", "今日已签到", "今天已经签到", "already attend")
# 站点拒绝验证码时返回的文案，需要重新取一张验证码再提交。
_CAPTCHA_REJECT_MARKERS = ("图片代码无效", "验证码错误", "验证码不正确")
# 单次签到最多尝试的验证码次数，避免无效重试拖长任务时间。
_CAPTCHA_ATTEMPTS = 3
# 签到按钮文案，用于区分签到表单与页面上的全站搜索表单。
_SIGNIN_LABELS = {"签到", "簽到", "立即签到", "立即簽到", "每日签到", "打卡", "checkin", "check in"}


def _request_utils(site_info: CommentedMap) -> RequestUtils:
    """按站点配置构造请求器，沿用站点自身的关键字、代理与超时设置。"""
    return RequestUtils(
        cookies=site_info.get("cookie"),
        ua=site_info.get("ua"),
        referer=site_info.get("url"),
        proxies=settings.PROXY if site_info.get("proxy") else None,
        timeout=site_info.get("timeout") or 60,
    )


def _has_repeat_evidence(html_text: str) -> bool:
    """识别重复签到提示，避免把「今天已签过」当成失败。"""
    return bool(html_text) and any(marker in html_text for marker in _REPEAT_MARKERS)


def _page_failure(html_text: str) -> Optional[str]:
    """返回页面级失败原因；None 表示可以继续判断签到状态。"""
    if not html_text:
        return "站点返回空页面"
    if is_challenge_page(html_text):
        return "站点被Cloudflare防护"
    if has_login_form(html_text):
        return "Cookie已失效"
    if not has_login_evidence(html_text):
        return "未识别到登录状态"
    return None


def _form_score(form) -> int:
    """给表单打分：带验证码或提交到签到页的表单优先，页面搜索框得分为 0。"""
    score = 0
    if form.xpath(".//input[@name='imagestring']"):
        score += 4
    if "attendance" in str(form.get("action") or "").lower():
        score += 3
    for node in form.xpath(".//input[@type='submit'] | .//button"):
        label = re.sub(r"\s+", "", (node.get("value") or "".join(node.itertext())).lower())
        if label in _SIGNIN_LABELS:
            score += 2
    return score


def _signin_form(html_text: str) -> Tuple[bool, dict, Optional[str]]:
    """
    解析签到表单。

    必须解析原始 HTML：签到所需的 imagehash 是隐藏字段，可见正文过滤会把它移除。

    :param html_text: 签到页 HTML
    :return: 是否解析到签到表单、需要提交的字段（隐藏字段与提交按钮）与验证码图片地址
    """
    document = etree.HTML(html_text or "")
    if document is None:
        return False, {}, None
    candidates = [form for form in document.xpath("//form")
                  if form.xpath(".//input[@type='submit'] | .//button")]
    if not candidates:
        return False, {}, None
    form = max(candidates, key=_form_score)
    if _form_score(form) <= 0:
        return False, {}, None

    data = {}
    for node in form.xpath(".//input"):
        name = str(node.get("name") or "").strip()
        if not name:
            continue
        if str(node.get("type") or "").lower() in {"hidden", "submit"}:
            data[name] = node.get("value") or ""

    captcha_src = None
    if form.xpath(".//input[@name='imagestring']"):
        for node in form.xpath(".//img"):
            src = str(node.get("src") or "").strip()
            if src:
                captcha_src = src
                break
    return True, data, captcha_src


def _solve_captcha(image_url: str, site_info: CommentedMap) -> str:
    """下载站点验证码图片并交给宿主 OCR 服务识别，失败返回空字符串。"""
    site = site_info.get("name")
    try:
        response = _request_utils(site_info).get_res(image_url)
    except Exception as error:  # noqa: BLE001
        logger.warning(f"{site} 验证码图片获取失败：{str(error)}")
        return ""
    if response is None or response.status_code != 200 or not response.content:
        logger.warning(f"{site} 验证码图片为空，跳过识别")
        return ""
    try:
        return str(OcrHelper().get_captcha_text(image_data=response.content) or "").strip()
    except Exception as error:  # noqa: BLE001
        logger.warning(f"{site} 验证码识别失败：{str(error)}")
        return ""


def nexus_attendance_signin(site_info: CommentedMap) -> Tuple[bool, str]:
    """
    按 NexusPHP 签到模块的 POST 契约完成签到。

    :param site_info: 站点地址、Cookie、UA、代理与超时配置
    :return: 是否确认签到及说明
    """
    site = site_info.get("name")
    site_url = site_info.get("url")
    if not site_url or not str(site_info.get("cookie") or "").strip():
        return False, "签到失败，未配置站点地址或Cookie"

    checkin_url = urljoin(site_url if site_url.endswith("/") else f"{site_url}/", "attendance.php")
    requests_utils = _request_utils(site_info)

    # 第一步：读取签到页，判断登录态与当天是否已签到。
    page = requests_utils.get_res(url=checkin_url)
    if page is None:
        return False, "签到失败，无法打开网站"
    if page.status_code != 200:
        return False, f"签到失败，状态码：{page.status_code}！"
    failure = _page_failure(page.text)
    if failure:
        return False, f"签到失败，{failure}"
    if has_signin_evidence(page.text):
        return True, "今日已签到"

    found, data, captcha_src = _signin_form(page.text)
    if not found:
        # 页面结构变化时仍按站点的 POST 契约尝试一次，回执与状态复核决定最终结果。
        logger.info(f"{site} 未解析到签到表单，直接提交签到入口")
        data, captcha_src = {}, None

    # 第二步：提交签到表单，必要时识别图片验证码并重试。
    last_message = "未确认签到结果"
    for attempt in range(_CAPTCHA_ATTEMPTS if captcha_src else 1):
        form_data = dict(data)
        if captcha_src:
            code = _solve_captcha(urljoin(checkin_url, captcha_src), site_info)
            if not code:
                return False, "签到失败，验证码识别失败"
            form_data["imagestring"] = code

        response = requests_utils.post_res(url=checkin_url, data=form_data)
        if response is None:
            return False, "签到失败，无法打开网站"
        if response.status_code != 200:
            return False, f"签到失败，状态码：{response.status_code}！"
        text = response.text or ""
        if is_challenge_page(text):
            return False, "签到失败，站点被Cloudflare防护"
        if has_login_form(text):
            return False, "签到失败，Cookie已失效"
        if _has_repeat_evidence(text):
            logger.info(f"{site} 今日已签到")
            return True, "今日已签到"
        if has_signin_evidence(text):
            logger.info(f"{site} 签到成功")
            return True, "签到成功"
        if any(marker in text for marker in _CAPTCHA_REJECT_MARKERS):
            last_message = "验证码未通过"
            logger.info(f"{site} 验证码未通过，重新获取验证码（第 {attempt + 1} 次）")
            refreshed = requests_utils.get_res(url=checkin_url)
            if refreshed is None or refreshed.status_code != 200:
                break
            found, data, captcha_src = _signin_form(refreshed.text)
            if not found:
                break
            continue
        break

    # 第三步：提交后回读签到页状态复核，站点可能在提交响应里省略成功文案。
    verify = requests_utils.get_res(url=checkin_url)
    if verify is not None and verify.status_code == 200:
        if has_signin_evidence(verify.text):
            return True, "签到成功"
        if _has_repeat_evidence(verify.text):
            return True, "今日已签到"
    return False, f"签到失败，{last_message}"


class TangPT(_ISiteSigninHandler):
    """躺平：签到入口以表单提交完成签到，未签到时 GET 只返回签到表单。"""

    site_url = "tangpt.top"

    @classmethod
    def match(cls, url: str) -> bool:
        """按域名匹配躺平站点。"""
        return match_site_domain(url, cls.site_url)

    def signin(self, site_info: CommentedMap) -> Tuple[bool, str]:
        """提交签到表单并以回执或签到页状态复核结果。"""
        return nexus_attendance_signin(site_info)


class PlayLet(_ISiteSigninHandler):
    """PlayLet：签到表单附带图片验证码，需要识别后再提交。"""

    site_url = "playlet.cc"

    @classmethod
    def match(cls, url: str) -> bool:
        """按域名匹配 PlayLet 站点。"""
        return match_site_domain(url, cls.site_url)

    def signin(self, site_info: CommentedMap) -> Tuple[bool, str]:
        """识别图片验证码后提交签到，并以回执或签到页状态复核结果。"""
        return nexus_attendance_signin(site_info)
