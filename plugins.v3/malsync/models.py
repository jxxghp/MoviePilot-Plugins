"""页面接口的返回模型。"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class ItemState(BaseModel):
    """一部番在 MoviePilot 里的状态。"""

    state: str = Field(default="", description="on 已订阅，wait 等待中，have 已入库，空为没订阅")
    reason: str = Field(default="", description="等待的原因")
    sub_id: Optional[int] = Field(default=None, description="MoviePilot 订阅编号")
    season: Optional[int] = Field(default=None, description="MoviePilot 里的季号")
    start: int = Field(default=1, description="从第几集开始")
    episodes_total: int = Field(default=0, description="这一季的总集数")
    episodes_have: int = Field(default=0, description="已有集数")
    guess: bool = Field(default=False, description="总集数还没公布，暂按一季计算")
    movie: bool = Field(default=False, description="是否剧场版")


class SeasonItem(ItemState):
    """新番页面上的一部番。"""

    mal_id: int = Field(description="MAL 编号")
    title: str = Field(description="MAL 标题")
    name: str = Field(description="显示用的名字，优先中文")
    native: str = Field(default="", description="日文原名")
    section: str = Field(default="", description="类型分区")
    members: int = Field(default=0, description="MAL 关注人数")
    score: float = Field(default=0, description="MAL 评分，没有为 0")
    date: str = Field(default="", description="首播日期")
    episodes: int = Field(default=0, description="集数，没公布为 0")
    image: str = Field(default="", description="海报地址")
    studios: list[str] = Field(default_factory=list, description="制作公司")
    source: str = Field(default="", description="改编来源")
    plot: str = Field(default="", description="中文简介，没有为空")
    tags: list[str] = Field(default_factory=list, description="Bangumi 标签在前，MAL 类型在后")


class SeasonData(BaseModel):
    """一个季度的新番。"""

    error: str = Field(default="", description="参数错误时的说明")
    year: int = Field(default=0, description="年份")
    season: str = Field(default="", description="winter / spring / summer / fall")
    busy: bool = Field(default=False, description="后台是否还在更新")
    message: str = Field(default="", description="上次更新失败的原因")
    items: list[SeasonItem] = Field(default_factory=list, description="按 MAL 关注人数排序")


class ActionResult(BaseModel):
    """点订阅、取消等待的结果。"""

    error: str = Field(default="", description="失败原因，成功为空")
    message: str = Field(default="", description="给用户看的结果")
    item: Optional[ItemState] = Field(default=None, description="操作后的状态")


class SyncRow(BaseModel):
    """同步结果里的一行。"""

    title: str = Field(description="MAL 标题")
    url: str = Field(description="MAL 地址")
    state: str = Field(description="处理状态")
    label: str = Field(description="状态的中文说明")
    target: str = Field(default="", description="对应到的 TMDB 条目")
    reason: str = Field(default="", description="说明")


class SyncResult(BaseModel):
    """最近一次同步的结果。"""

    time: str = Field(default="", description="运行时间")
    message: str = Field(default="", description="一句话总结")
    items: list[SyncRow] = Field(default_factory=list, description="逐条结果")


class AccountData(BaseModel):
    """MAL 账号设置。"""

    error: str = Field(default="", description="失败原因，成功为空")
    message: str = Field(default="", description="给用户看的结果")
    username: str = Field(default="", description="MAL 用户名")
