import hashlib
import json
import time
from typing import Optional, Tuple, Union

from app.log import logger
from app.utils.http import RequestUtils


class IyuuHelper(object):
    """
    适配新版本 IYUU 开发版，并将上游异常响应转换为可处理的错误信息。
    """
    _version = "8.2.0"
    _api_base = "https://2025.iyuu.cn"
    _sites = {}
    _token = None
    _sid_sha1 = None
    # 接口失败后的冷却窗口（秒），避免一次失败在同一轮的多批请求上连锁重试
    _error_cooldown = 300
    # IYUU 接口显式超时（秒）：整点高峰期落到宿主默认 20 秒会不够用
    _iyuu_timeout = 60
    # 完全无响应时的重试等待（秒），只补打一次
    _iyuu_retry_backoff = 2
    # 站点清单待重拉标记：置位后下次取用才真正请求，失败时沿用上一次成功的清单
    _sites_stale = False
    # 本机站点子集上报查不到数据时置真，后续轮次直接按全量清单上报
    _report_full_only = False
    # 本轮是否已尝试过回退全量，避免多个下载器批次重复撞同一件事
    _fallback_attempted = False
    # 本轮是否已查到过可辅种数据：已有数据时空批次 404 不再触发回退全量
    _reseed_has_data = False
    # 回退全量重报被频控时的退避等待（秒），只作用在每轮一次的站点上报
    _report_backoffs = (20, 40)
    # 单次查询遇到「访问频率过快」时的退避等待（秒），不占用常规重试次数
    _throttle_backoffs = (10, 20, 30)

    def __init__(self, token: str):
        """初始化 IYUU 请求客户端并保存访问令牌。"""
        self._token = token
        self._sites_error = None
        self._sites_failed_at = 0.0
        self._sid_sha1_error = None
        self._sid_sha1_failed_at = 0.0
        self._sid_sha1_code = None
        # None 表示尚未设置，空列表表示本机确实没有可上报的站点
        self._report_sids = None
        # 上次上报的站点集合指纹，用于识别本机站点增删与 IYUU 清单变化
        self._subset_key = None
        self._reseed_has_data = False
        if self._token:
            self.init_config()

    def init_config(self):
        """保留 IYUU 配置初始化钩子，当前无需额外配置。"""
        pass

    def __request_iyuu(self, url: str, method: str = "get", params: dict = None,
                       retry: bool = True) -> Tuple[Optional[dict], str, Optional[Union[int, str]]]:
        """
        向 IYUU API 发送请求，并把无效 JSON 降级为可读的错误信息。
        第三项为 HTTP 状态码或业务 code，供调用方区分凭证失效与临时故障。
        """
        # 只补打一次；站点哈希这类轻量请求可关闭重试，避免拉长本轮最坏耗时
        attempts = 2 if retry else 1
        # 频控退避不占用常规重试次数
        throttle_waits = list(self._throttle_backoffs) if retry else []
        attempt = 0
        while attempt < attempts:
            attempt += 1
            # 每次发送前重取时间戳，超时重发时不会带着上一个窗口的旧值去撞 400
            if isinstance(params, dict) and "timestamp" in params:
                params["timestamp"] = int(time.time())
            if method == "post":
                ret = RequestUtils(
                    accept_type="application/json",
                    headers={'token': self._token},
                    timeout=self._iyuu_timeout
                ).post_res(f'{self._api_base + url}', json=params)
            else:
                ret = RequestUtils(
                    accept_type="application/json",
                    headers={'token': self._token},
                    timeout=self._iyuu_timeout
                ).get_res(f'{self._api_base + url}', params=params)
            if ret is None:
                # 只有完全没拿到响应（超时、连接失败）才补打一次
                if attempt < attempts:
                    time.sleep(self._iyuu_retry_backoff)
                    continue
                return None, "请求IYUU失败，未获取到返回信息", None
            if not ret:
                # HTTP 400/429 正文里带着服务端真实原因（时间戳过期、访问频率过快）
                detail = None
                if ret.status_code in (400, 429):
                    try:
                        payload = ret.json()
                    except ValueError:
                        payload = None
                    detail = payload.get("msg") if isinstance(payload, dict) else None
                if ret.status_code == 400 and "时间戳" in str(detail) and attempt < attempts:
                    logger.warning("IYUU 时间戳已过期（HTTP 400），按新时间戳重试一次")
                    continue
                if "访问频率过快" in str(detail) and throttle_waits:
                    wait = throttle_waits.pop(0)
                    logger.warning(f"IYUU 接口被频控（访问频率过快），等待 {wait} 秒后重试")
                    time.sleep(wait)
                    attempt -= 1
                    continue
                if detail:
                    return None, f"请求IYUU失败，状态码：{ret.status_code}，返回信息：{detail}", ret.status_code
                # 其余非 2xx 响应不解析业务体，直接报状态码
                return None, f"请求IYUU失败，状态码：{ret.status_code}，错误原因：{ret.reason}", ret.status_code
            try:
                result = ret.json()
            except ValueError as err:
                text_preview = (ret.text or "")[:200].replace("\n", "\\n")
                return None, (
                    f"请求IYUU失败，响应解析失败：{type(err).__name__} "
                    f"状态码：{ret.status_code}，响应前缀：{text_preview}"
                ), ret.status_code if ret.status_code >= 400 else -1
            if result.get('code') == 0:
                # 0 表示接口正常，data 为空时由调用方按“确实没有可辅种”处理
                return result.get('data'), "", 0
            code = result.get("code")
            try:
                code = int(code)
            except (TypeError, ValueError):
                # 无法识别的业务码按未知错误处理，避免被当成“没有可辅种”
                code = ret.status_code if ret.status_code >= 400 else -1
            if code == 400 and "时间戳" in str(result.get("msg") or "") and attempt < attempts:
                # 时间戳过期说明请求被服务端判定过期，换新时间戳再打一次
                logger.warning("IYUU 时间戳已过期，按新时间戳重试一次")
                continue
            if "访问频率过快" in str(result.get("msg") or "") and throttle_waits:
                wait = throttle_waits.pop(0)
                logger.warning(f"IYUU 接口被频控（访问频率过快），等待 {wait} 秒后重试")
                time.sleep(wait)
                attempt -= 1
                continue
            return None, f'请求IYUU失败，状态码：{code}，返回信息：{result.get("msg")}', code
        return None, "请求IYUU失败，未获取到返回信息", None

    def __get_site(self, sid) -> Optional[dict]:
        """
        按站点 ID 取 IYUU 站点配置，兼容整数与字符串 ID

        :param sid: IYUU 站点 ID
        :return: 站点配置，未维护时返回 None
        """
        if not sid:
            return None
        self._sites = self.__get_sites()
        return self._sites.get(sid) or self._sites.get(str(sid)) or None

    def get_torrent_url(self, sid: str) -> Tuple[Optional[str], Optional[str]]:
        """根据站点 ID 返回站点基础地址和种子下载页地址。"""
        site = self.__get_site(sid)
        if not site:
            return None, None
        return site.get('base_url'), site.get('download_page')

    def get_site_pages(self, sid) -> dict:
        """
        返回站点基础地址、种子下载页与详情页模板，详情页缺失时由调用方兜底

        :param sid: IYUU 站点 ID
        :return: base_url / download_page / details_page
        """
        site = self.__get_site(sid) or {}
        return {"base_url": site.get("base_url"),
                "download_page": site.get("download_page"),
                "details_page": site.get("details_page")}

    def get_all_sites(self) -> dict:
        """返回 IYUU 站点清单，按站点 ID 索引"""
        self._sites = self.__get_sites()
        return self._sites

    @property
    def fallback_attempted(self) -> bool:
        """本轮是否已回退全量上报，供上层补充候选归属统计"""
        return self._fallback_attempted

    def set_report_sids(self, sids: list):
        """
        限定上报的站点 ID，只包含本机已配置、实际会参与辅种的站点

        上报集合与上次不同时解除“只按全量上报”的粘住：本机增删站点或 IYUU
        清单更新后，重新给子集上报一次机会。
        """
        report_sids = [sid for sid in (sids or []) if sid]
        subset_key = ",".join(sorted(str(sid) for sid in report_sids))
        if self._report_full_only and self._subset_key is not None \
                and subset_key != self._subset_key:
            self._report_full_only = False
        self._subset_key = subset_key
        self._report_sids = report_sids

    def get_site_info(self, sid) -> Optional[dict]:
        """
        返回 IYUU 站点标识、昵称、站点地址与协议声明，用于站点匹配与拼装 API 地址

        :param sid: IYUU 站点 ID
        :return: 站点信息，未维护时返回 None
        """
        site = self.__get_site(sid)
        if not site:
            return None
        return {"site": site.get("site"), "nickname": site.get("nickname"),
                "base_url": site.get("base_url"), "is_https": site.get("is_https")}

    def reset_sites(self):
        """标记站点清单待重拉，保留上一次成功的清单，重拉失败时仍可继续匹配与上报。"""
        self._sites_stale = True
        self._sid_sha1 = None
        self._sites_error = None
        self._sites_failed_at = 0.0
        self._sid_sha1_error = None
        self._sid_sha1_failed_at = 0.0
        self._sid_sha1_code = None
        self._report_sids = None
        self._fallback_attempted = False
        self._reseed_has_data = False

    def __get_sites(self) -> dict:
        """
        返回支持辅种的全部站点

        拉取失败时沿用上一次成功的清单，避免整点拥塞让本轮彻底失去站点匹配能力。

        :return: 站点列表，键为 IYUU 站点 ID
        """
        if self._sites and not self._sites_stale:
            return self._sites
        # 冷却窗口内不再请求，避免清单失败后每个种子重打一次
        if self._sites_error and time.time() - self._sites_failed_at < self._error_cooldown:
            return self._sites
        result, msg, _ = self.__request_iyuu(url='/reseed/sites/index')
        if result:
            self._sites_error = None
            self._sites_failed_at = 0.0
            self._sites_stale = False
            return {site.get('id'): site for site in result.get('sites') or []}
        self._sites_error = msg or "未返回站点清单"
        self._sites_failed_at = time.time()
        logger.warning(f"获取IYUU站点列表失败：{self._sites_error}"
                       + (f"，本轮沿用上次清单（{len(self._sites)} 个站点）" if self._sites else ""))
        return self._sites

    def __report_existing(self) -> Optional[str]:
        """
        汇报辅种的站点
        只上报本机已配置的站点；清单缺失或本机无可上报站点时不发请求。
        :return:
        """
        self._sites = self.__get_sites()
        if not self._sites:
            # 保留站点清单的真实失败原因，排障时才不会被“站点哈希值”盖掉
            self._sid_sha1_error = self._sites_error or "未获取到站点清单"
            self._sid_sha1_code = None
            return None
        if self._report_sids is not None and not self._report_sids:
            # 本机站点一个都没映射上时，子集上报必然查不到数据；改按全量上报，
            # 实际辅种目标仍由本地站点匹配决定
            logger.warning("本机站点未匹配到对应的 IYUU 站点，本轮改按全量站点上报")
            self._report_sids = None
        if self._sid_sha1_error and time.time() - self._sid_sha1_failed_at < self._error_cooldown:
            return None
        sid_list = (list(self._sites.keys())
                    if self._report_full_only or self._report_sids is None else self._report_sids)
        result, msg, code = self.__request_iyuu(url='/reseed/sites/reportExisting',
                                                method='post',
                                                params={'sid_list': sid_list},
                                                retry=False)
        if result:
            self._sid_sha1_error = None
            self._sid_sha1_failed_at = 0.0
            self._sid_sha1_code = None
            return result.get('sid_sha1')
        self._sid_sha1_error = msg or "未返回站点哈希"
        self._sid_sha1_code = code
        self._sid_sha1_failed_at = time.time()
        logger.warning(f"汇报辅种站点失败：{self._sid_sha1_error}")
        return None

    def __report_existing_with_backoff(self) -> Optional[str]:
        """
        上报站点时命中 IYUU 频控按退避重打

        冷却窗口内直接返回，避免失败后每个批次都重新等一轮退避。
        判定只看业务码 400/429，不读站点文案。
        """
        if self._sid_sha1_error and time.time() - self._sid_sha1_failed_at < self._error_cooldown:
            return None
        sid_sha1 = self.__report_existing()
        for wait in self._report_backoffs:
            if sid_sha1 or self._sid_sha1_code not in (400, 429):
                return sid_sha1
            logger.warning(f"IYUU 站点上报被频控，等待 {wait} 秒后重报")
            time.sleep(wait)
            # 失败冷却会把这次重报直接挡回，重报前先放行
            self._sid_sha1_error = None
            self._sid_sha1_failed_at = 0.0
            sid_sha1 = self.__report_existing()
        return sid_sha1

    def __reseed_index(self, json_data: str, sha1: str) -> Tuple[Optional[dict], str, Optional[Union[int, str]]]:
        return self.__request_iyuu(url='/reseed/index/index', method='post', params={
            'hash': json_data,
            'sha1': sha1,
            'sid_sha1': self._sid_sha1,
            'timestamp': int(time.time()),
            'version': self._version
        })

    def get_seed_info(self, info_hashs: list) -> Tuple[Optional[dict], str, Optional[Union[int, str]]]:
        """
        返回info_hash对应的站点id、种子id
        :param info_hashs:
        :return:
        """
        if not self._sid_sha1:
            self._sid_sha1 = self.__report_existing_with_backoff()
        if not self._sid_sha1:
            # 站点哈希拿不到时继续请求只会白打，交由调用方中断本轮
            return None, self._sid_sha1_error or "未获取到站点哈希值", self._sid_sha1_code
        info_hashs.sort()
        json_data = json.dumps(info_hashs, separators=(',', ':'), ensure_ascii=False)
        sha1 = self.get_sha1(json_data)
        result, msg, code = self.__reseed_index(json_data, sha1)
        if msg and "站点哈希值 require" in msg:
            self._sid_sha1 = self.__report_existing_with_backoff()
            if not self._sid_sha1:
                return None, self._sid_sha1_error or "未获取到站点哈希值", self._sid_sha1_code
            result, msg, code = self.__reseed_index(json_data, sha1)
        # 触发条件放宽（业务 404 或文案命中），但回退是否生效以重报结果为准
        # 本轮已经查到过数据后，单批 404 只可能是空批次，不再回退全量
        if result is None and self._report_sids and not self._fallback_attempted \
                and not self._reseed_has_data and (
                code == 404 or "未查询到可辅种数据" in (msg or "")):
            # 只上报本机站点时，账号在其它站点的可辅种数据会让服务端按子集检索不到；
            # 回退全量清单重报一次，实际辅种目标仍由本地匹配决定
            subset_count = len(self._report_sids)
            # 本轮只回退一次：多下载器批次共用同一结论，避免重复放大耗时
            self._fallback_attempted = True
            logger.info(f"按本机站点上报未查询到可辅种数据（子集 {subset_count} → 全量 {len(self._sites)}），"
                        f"回退全量站点清单重试")
            self._report_sids = None
            self._sid_sha1 = None
            self._sid_sha1_error = None
            self._sid_sha1_failed_at = 0.0
            self._sid_sha1 = self.__report_existing_with_backoff()
            if self._sid_sha1:
                result, msg, code = self.__reseed_index(json_data, sha1)
                if result is not None:
                    # 回退确实查到结果才粘住，避免偶发失败把后续轮次都钉在全量上报
                    self._report_full_only = True
            elif self._sid_sha1_error:
                # 透出重报的真实失败原因，避免上层仍按子集那轮的 404 无权限中止
                msg = self._sid_sha1_error
                code = self._sid_sha1_code
                if self._sid_sha1_code in (400, 429):
                    # 背靠背双次上报会再次撞频控，下一轮起直接全量上报
                    self._report_full_only = True
            # 未命中时保持全量会话：子集已失效，恢复子集只会留下与 sid_sha1 不一致的半套状态，
            # 下一轮 auto_seed 会重新设置子集
        if result:
            self._reseed_has_data = True
        return result, msg, code

    @staticmethod
    def get_sha1(json_str: str) -> str:
        """计算 IYUU 请求参数 JSON 字符串的 SHA-1 摘要。"""
        return hashlib.sha1(json_str.encode('utf-8')).hexdigest()
