"""
北洋园（TJUPT）新版前端的登录检测与签到。

站点规则明确禁止使用自动化脚本/程序进行签到，使用前请自行确认。
"""

import json
import os
import time
from io import BytesIO
from typing import List, Optional, Tuple
from urllib.parse import quote

from PIL import Image
from ruamel.yaml import CommentedMap

from app.plugins.autosignin.sites import _ISiteSigninHandler
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.network import RequestUtils
from app.sdk.utilities import StringUtils


class Tjupt(_ISiteSigninHandler):
    """
    北洋园签到：站点已改版为 v2 API，登录检测与签到都走 /api/v2。
    """

    # 匹配的站点Url，每一个实现类都需要设置为自己的站点Url
    site_url = "tjupt.org"

    _base_url = "https://www.tjupt.org"
    _api_url = "https://www.tjupt.org/api/v2"
    _unauthorized = "unauthenticated"

    # 首次签到需抄写站点承诺；断签时按站点主按钮选择补签
    _modes = {
        "first": "continue",
        "continue": "continue",
        "restart": "restart",
        "can_complement": "complement",
    }

    # 存储正确的答案，后续可直接查
    _answer_path = settings.TEMP_PATH / "signin/"
    _answer_file = _answer_path / "tjupt.json"

    @classmethod
    def match(cls, url: str) -> bool:
        """
        根据站点Url判断是否匹配当前站点签到类
        :param url: 站点Url
        :return: 是否匹配，如匹配则会调用该类的signin方法
        """
        return True if StringUtils.url_equal(url, cls.site_url) else False

    def login(self, site_info: CommentedMap) -> Tuple[bool, str]:
        """
        用 /me/summary 判断 Cookie 是否仍有效，首页已改为单页应用无法识别登录态。
        :param site_info: 站点信息，含有站点Url、站点Cookie、UA等信息
        :return: 模拟登录结果
        """
        site = site_info.get("name")
        if not str(site_info.get("cookie") or "").strip():
            return False, "模拟登录失败，未配置站点Cookie"
        response = self._request(site_info, "/me/summary")
        if response is None:
            logger.error(f"{site} 模拟登录失败，无法访问站点接口")
            return False, "模拟登录失败，无法访问站点接口"
        if response.status_code == 200:
            data = self._payload(response).get("data")
            if isinstance(data, dict) and data.get("id"):
                return True, "模拟登录成功"
            return False, "模拟登录失败，站点接口未返回用户信息"
        if response.status_code == 401 or self._error_code(response) == self._unauthorized:
            return False, "模拟登录失败，Cookie已失效"
        return False, f"模拟登录失败，状态码：{response.status_code}"

    def signin(self, site_info: CommentedMap) -> Tuple[bool, str]:
        """
        执行签到操作：读取签到状态 → 获取题目 → 图片匹配答案 → 提交
        :param site_info: 站点信息，含有站点Url、站点Cookie、UA等信息
        :return: 签到结果信息
        """
        site = site_info.get("name")
        if not str(site_info.get("cookie") or "").strip():
            return False, "签到失败，未配置站点Cookie"

        status_response = self._request(site_info, "/attendance")
        if status_response is None:
            logger.error(f"{site} 签到失败，请检查站点连通性")
            return False, "签到失败，请检查站点连通性"
        if status_response.status_code == 401 or self._error_code(status_response) == self._unauthorized:
            logger.error(f"{site} 签到失败，Cookie已失效")
            return False, "签到失败，Cookie已失效"
        if status_response.status_code != 200:
            message = f"签到失败，签到状态接口状态码：{status_response.status_code}"
            logger.error(f"{site} {message}")
            return False, message
        status = self._payload(status_response).get("data")
        if not isinstance(status, dict):
            return False, "签到失败，签到状态接口返回异常"

        state = str(status.get("state") or "")
        if state == "attended":
            logger.info(f"{site} 今日已签到")
            return True, "今日已签到"
        mode = self._modes.get(state)
        if not mode:
            return False, f"签到失败，未识别的签到状态：{state or '空'}"

        challenge_response = self._request(site_info, "/attendance/challenges", method="post")
        if challenge_response is None:
            logger.error(f"{site} 签到失败，获取签到题目失败")
            return False, "签到失败，获取签到题目失败"
        if challenge_response.status_code == 401 or self._error_code(challenge_response) == self._unauthorized:
            return False, "签到失败，Cookie已失效"
        if challenge_response.status_code == 403:
            return False, "签到失败，站点拒绝访问（HTTP 403）"
        if self._error_code(challenge_response) == "attendance_already_done":
            return True, "今日已签到"
        if challenge_response.status_code not in (200, 201):
            return False, self._failure(challenge_response, "签到失败，获取签到题目失败")
        challenge = self._payload(challenge_response).get("data")
        if not isinstance(challenge, dict):
            return False, "签到失败，签到题目返回异常"
        challenge_id = str(challenge.get("challenge_id") or "")
        image_url = str(challenge.get("image_url") or "")
        choices = challenge.get("choices")
        choices = [str(choice).strip() for choice in choices if str(choice).strip()] \
            if isinstance(choices, list) else []
        if not challenge_id or not image_url or not choices:
            return False, "签到失败，签到题目缺少必要信息"

        challenge_img = self._challenge_image(site_info, image_url)
        if challenge_img is None:
            logger.error(f"{site} 签到失败，未获取到签到图片")
            return False, "签到失败，未获取到签到图片"
        img_hash = self._tohash(challenge_img)

        choice = self._known_choice(img_hash, choices)
        if choice is None:
            choice = self._match_choice(site, img_hash, choices)
        if choice is None:
            logger.error(f"{site} 签到失败，未匹配到答案")
            return False, "签到失败，未获取到匹配答案"
        index, answer = choice

        payload = {"challenge_id": challenge_id, "choice": index, "mode": mode}
        if state == "first":
            rules = status.get("rules") if isinstance(status.get("rules"), dict) else {}
            pledge = str(rules.get("pledge") or "").strip()
            if not pledge:
                return False, "签到失败，未获取到首次签到承诺文本"
            payload["pledge"] = pledge

        submit_response = self._request(site_info, "/attendance", method="post", payload=payload)
        if submit_response is None:
            # 提交超时可能已经受理，回查当日状态再判定
            verify = self._request(site_info, "/attendance")
            if verify is not None and self._is_attended(verify):
                self._write_local_answer(img_hash, answer)
                logger.info(f"{site} 签到成功")
                return True, "签到成功"
            logger.error(f"{site} 签到失败，签到提交失败")
            return False, "签到失败，签到提交失败"
        error_code = self._error_code(submit_response)
        if submit_response.status_code == 401 or error_code == self._unauthorized:
            return False, "签到失败，Cookie已失效"
        if error_code == "attendance_already_done":
            return True, "今日已签到"
        if submit_response.status_code not in (200, 201):
            return False, self._failure(submit_response, "签到失败，签到提交失败")
        result = self._payload(submit_response).get("data")
        if not isinstance(result, dict):
            return False, "签到失败，签到提交返回异常"
        if result.get("correct") is True:
            self._write_local_answer(img_hash, answer)
            record = result.get("record") if isinstance(result.get("record"), dict) else {}
            days = record.get("continuous_days")
            logger.info(f"{site} 签到成功")
            return True, f"签到成功，连续签到 {days} 天" if days else "签到成功"
        logger.error(f"{site} 签到失败，答案有误")
        return False, "签到失败，答案有误"

    def _request(self, site_info: CommentedMap, path: str, method: str = "get",
                 payload: Optional[dict] = None):
        """
        调用站点 v2 接口。
        :param site_info: 站点信息
        :param path: /api/v2 下的接口路径
        :param method: get 或 post
        :param payload: post 请求的 JSON 请求体
        :return: 响应对象，网络失败返回 None
        """
        headers = {"Accept": "application/json", "X-TJUPT-Request": "1"}
        ua = str(site_info.get("ua") or "").strip()
        if ua:
            # 显式传入 headers 时 RequestUtils 不再补 UA
            headers["User-Agent"] = ua
        request = RequestUtils(cookies=site_info.get("cookie"),
                               headers=headers,
                               timeout=site_info.get("timeout") or 30,
                               proxies=settings.PROXY if site_info.get("proxy") else None)
        url = f"{self._api_url}{path}"
        if method == "post":
            return request.post_res(url=url, json=payload if payload is not None else {})
        return request.get_res(url=url)

    def _challenge_image(self, site_info: CommentedMap, image_url: str) -> Optional[Image.Image]:
        """
        下载签到题目图片，相对地址补全为站点地址。
        :param site_info: 站点信息
        :param image_url: 题目图片地址
        :return: 图片对象，失败返回 None
        """
        if image_url.startswith("/"):
            image_url = self._base_url + image_url
        headers = {"Referer": f"{self._base_url}/v2/attendance"}
        ua = str(site_info.get("ua") or "").strip()
        if ua:
            headers["User-Agent"] = ua
        response = RequestUtils(cookies=site_info.get("cookie"),
                                headers=headers,
                                timeout=site_info.get("timeout") or 30,
                                proxies=settings.PROXY if site_info.get("proxy") else None
                                ).get_res(url=image_url)
        if not response or response.status_code != 200:
            return None
        try:
            return Image.open(BytesIO(response.content))
        except Exception:
            return None

    def _known_choice(self, img_hash: str, choices: List[str]) -> Optional[Tuple[int, str]]:
        """
        查询本地缓存答案。
        :param img_hash: 题目图片 hash
        :param choices: 本次题目选项
        :return: (选项下标, 选项文本)，未命中返回 None
        """
        try:
            with open(self._answer_file, "r") as f:
                answers = json.load(f)
            answer = str(answers.get(img_hash) or "")
        except (KeyError, FileNotFoundError, IOError, OSError, ValueError) as e:
            logger.debug(f"查询本地已知答案失败：{str(e)}，继续请求豆瓣查询")
            return None
        if answer in choices:
            return choices.index(answer), answer
        return None

    def _match_choice(self, site: str, img_hash: str,
                      choices: List[str]) -> Optional[Tuple[int, str]]:
        """
        逐个选项查询豆瓣海报并比对图片相似度，取相似度最高的答案。
        :param site: 站点名称
        :param img_hash: 题目图片 hash
        :param choices: 本次题目选项
        :return: (选项下标, 选项文本)，未匹配返回 None
        """
        ua = settings.NORMAL_USER_AGENT
        best = None
        for index, choice in enumerate(choices):
            db_res = RequestUtils(ua=ua, timeout=20).get_res(
                url=f"https://movie.douban.com/j/subject_suggest?q={quote(choice)}")
            if not db_res or db_res.status_code != 200:
                logger.debug(f"{site} 签到选项 {choice} 未查询到豆瓣数据")
                continue
            try:
                db_answers = db_res.json()
            except ValueError:
                continue
            if not isinstance(db_answers, list):
                db_answers = [db_answers]
            for db_answer in db_answers[:2]:
                if not isinstance(db_answer, dict):
                    continue
                answer_img_url = db_answer.get("img")
                if not answer_img_url:
                    continue
                answer_img_res = RequestUtils(ua=ua, referer="https://movie.douban.com",
                                              timeout=20).get_res(url=answer_img_url)
                if not answer_img_res or answer_img_res.status_code != 200:
                    logger.debug(f"{site} 签到答案 {choice} 图片请求失败")
                    continue
                try:
                    answer_img = Image.open(BytesIO(answer_img_res.content))
                except Exception:
                    continue
                answer_hash = self._tohash(answer_img)
                score = self._comparehash(img_hash, answer_hash)
                logger.debug(f"{site} 签到图片与选项 {choice} 豆瓣图片相似度 {score}")
                if score > 0.9 and (best is None or score > best[0]):
                    best = (score, index, choice)
            # 间隔1s，防止请求太频繁被豆瓣屏蔽ip
            if index < len(choices) - 1:
                time.sleep(1)
        if best is not None:
            logger.info(f"{site} 签到答案匹配成功：{best[2]}")
            return best[1], best[2]
        return None

    def _write_local_answer(self, img_hash: str, answer: str) -> None:
        """
        签到成功后写入本地答案缓存。
        :param img_hash: 题目图片 hash
        :param answer: 正确的选项文本
        """
        try:
            answer_dir = os.path.dirname(self._answer_file)
            if not os.path.exists(answer_dir):
                os.makedirs(answer_dir)
            answers = {}
            if os.path.exists(self._answer_file):
                with open(self._answer_file, 'r') as f:
                    answers = json.load(f)
            answers[img_hash] = answer
            with open(self._answer_file, 'w') as f:
                f.write(json.dumps(answers, indent=4))
        except (FileNotFoundError, IOError, OSError, ValueError) as e:
            logger.debug(f"签到成功写入本地文件失败：{str(e)}")

    @staticmethod
    def _payload(response) -> dict:
        """
        解析 JSON 响应体。
        :param response: 响应对象
        :return: 响应字典，解析失败返回空字典
        """
        try:
            payload = response.json()
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _error_code(self, response) -> str:
        """
        读取站点错误码。
        :param response: 响应对象
        :return: error.code，不存在返回空字符串
        """
        error = self._payload(response).get("error")
        if isinstance(error, dict):
            return str(error.get("code") or "")
        return ""

    def _failure(self, response, fallback: str) -> str:
        """
        拼接站点错误消息。
        :param response: 响应对象
        :param fallback: 无错误消息时使用的提示
        :return: 失败提示
        """
        error = self._payload(response).get("error")
        message = str(error.get("message") or "").strip() if isinstance(error, dict) else ""
        return f"签到失败，{message}" if message else fallback

    def _is_attended(self, response) -> bool:
        """
        读取签到状态是否为今日已签到。
        :param response: /attendance 响应对象
        :return: 是否已签到
        """
        data = self._payload(response).get("data")
        return isinstance(data, dict) and data.get("state") == "attended"

    @staticmethod
    def _tohash(img, shape=(10, 10)):
        """
        获取图片hash
        """
        img = img.resize(shape)
        gray = img.convert('L')
        s = 0
        hash_str = ''
        for i in range(shape[1]):
            for j in range(shape[0]):
                s = s + gray.getpixel((j, i))
        avg = s / (shape[0] * shape[1])
        for i in range(shape[1]):
            for j in range(shape[0]):
                if gray.getpixel((j, i)) > avg:
                    hash_str = hash_str + '1'
                else:
                    hash_str = hash_str + '0'
        return hash_str

    @staticmethod
    def _comparehash(hash1, hash2, shape=(10, 10)):
        """
        比较图片hash
        返回相似度
        """
        n = 0
        if len(hash1) != len(hash2):
            return -1
        for i in range(len(hash1)):
            if hash1[i] == hash2[i]:
                n = n + 1
        return n / (shape[0] * shape[1])
