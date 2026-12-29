"""同步、整季集数和页面接口的用例；宿主的链和网络都用桩代替。"""

from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from app.schemas.types import MediaSource, MediaType
from app.sdk.plugin import _PluginBase

import app.plugins.malsync as plugin_module
from app.plugins.malsync import MalSync, core


class _Host:
    """记录插件添加的订阅，并提供预置的媒体信息。"""

    def __init__(self) -> None:
        """初始化订阅、媒体库和 MAL 列表。"""
        self.added: list[dict] = []
        self.subscriptions: list[SimpleNamespace] = []
        self.library: set[str] = set()
        self.listed = [1, 2]
        self.airing = 3

    def subscribe(
        self,
        media_id: str,
        season: Optional[int] = 1,
        total: int = 12,
        start: Optional[int] = None,
        mtype: MediaType = MediaType.TV,
    ) -> SimpleNamespace:
        """放入一条现有订阅。"""
        row = SimpleNamespace(
            id=len(self.subscriptions) + 1, type=mtype.value, media_source=MediaSource.TMDB.value,
            media_id=media_id, season=season, start_episode=start, total_episode=total, lack_episode=total,
            manual_total_episode=None,
        )  # fmt: skip
        self.subscriptions.append(row)
        return row

    def subscribe_chain(self) -> Any:
        """代替 SubscribeChain。"""

        def add(**kwargs: Any) -> tuple:
            self.added.append(kwargs)
            row = self.subscribe(
                kwargs["media_id"], kwargs["season"], start=kwargs.get("start_episode"), mtype=kwargs["mtype"]
            )
            return row.id, ""

        return SimpleNamespace(add=add, subscription_repository=SimpleNamespace(list=lambda: self.subscriptions))

    def download_chain(self) -> Any:
        """代替 DownloadChain，只回答媒体库里有没有。"""
        return SimpleNamespace(
            get_no_exists_info=lambda meta, mediainfo: (mediainfo.media_id in self.library, {})
        )

    @staticmethod
    def tmdb_chain() -> Any:
        """代替 TmdbChain，每部剧只有一季。"""
        season = SimpleNamespace(season_number=1, air_date="2027-01-08")
        return SimpleNamespace(tmdb_seasons=lambda _: [season], tmdb_episodes=lambda *_: [])

    @staticmethod
    def recognize_media(**kwargs: Any) -> Any:
        """返回 TMDB 媒体信息。"""
        media_id = kwargs.get("media_id")
        if not media_id:
            return None
        return SimpleNamespace(
            title=f"剧{media_id}", overview="中文简介", year="2027", media_source=MediaSource.TMDB,
            media_id=media_id, release_date=None,
        )  # fmt: skip

    def get_list(self, _: str) -> tuple:
        """返回一页 MAL 列表。"""
        return 200, [
            {
                "anime_id": mal_id, "anime_title": f"t{mal_id}", "anime_media_type_string": "TV", "status": 6,
                "anime_airing_status": self.airing,
            }
            for mal_id in self.listed
        ]  # fmt: skip


class _Plugin(MalSync):
    """数据只放在内存和临时目录里的插件。"""

    def __init__(self, path: Any, chain: Any) -> None:
        """替换宿主存储和处理链。"""
        super().__init__()
        self.store: dict = {}
        self.path = path
        self.chain = chain
        self.saved: Optional[dict] = None

    def get_data(self, key: Optional[str] = None, plugin_id: Optional[str] = None) -> Any:
        """读取插件数据。"""
        return deepcopy(self.store.get(key))

    def save_data(self, key: str, value: Any, plugin_id: Optional[str] = None) -> None:
        """保存插件数据。"""
        self.store[key] = deepcopy(value)

    def get_data_path(self, plugin_id: Optional[str] = None) -> Any:
        """返回临时目录。"""
        return self.path

    def update_config(self, config: dict, plugin_id: Optional[str] = None) -> bool:
        """记录保存的配置。"""
        self.saved = config
        return True


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> _Host:
    """替换插件用到的宿主链。"""
    fake = _Host()
    monkeypatch.setattr(_PluginBase, "__init__", lambda self: None)
    monkeypatch.setattr(plugin_module, "SubscribeChain", fake.subscribe_chain)
    monkeypatch.setattr(plugin_module, "DownloadChain", fake.download_chain)
    monkeypatch.setattr(plugin_module, "TmdbChain", fake.tmdb_chain)
    monkeypatch.setattr(plugin_module, "MetaInfo", lambda title: SimpleNamespace(title=title))
    # 插件启动时会在后台更新季度页面，这里换成空页面，避免访问网络
    empty = SimpleNamespace(get=lambda *_: {"busy": False, "time": 0, "message": "", "items": []}, find=lambda _: None)
    monkeypatch.setattr(plugin_module, "SeasonBoard", lambda *_: empty)
    return fake


@pytest.fixture
def plugin(host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> _Plugin:
    """已启用、会真实订阅的插件。"""
    result = _Plugin(tmp_path, SimpleNamespace(recognize_media=host.recognize_media))
    result.init_plugin({"enabled": True, "dry_run": False, "notify": False, "username": "abc", "statuses": [6]})
    monkeypatch.setattr(result, "_get_list", host.get_list)
    monkeypatch.setattr(result, "_mapping", lambda: {str(i): ["tv", 100 + i, 1] for i in range(1, 60)})
    monkeypatch.setattr(
        result, "anilist", lambda ids: {i: core.Info(start=date(2027, 1, 8), native=f"名{i}", airing=3) for i in ids}
    )
    return result


def _states(plugin: _Plugin) -> dict:
    """每个条目的处理状态。"""
    return {key: item["state"] for key, item in plugin.store["items"].items()}


def _total(plugin: _Plugin, media_id: str, listed: int, season: int = 1) -> int:
    """模拟宿主刷新总集数，返回插件处理后的集数。"""
    data = SimpleNamespace(
        media_source=MediaSource.TMDB, media_id=media_id, season=season, mediainfo=None,
        current_total_episode=listed, updated=False, total_episode=None, source="", reason="",
    )  # fmt: skip
    plugin.whole_season(SimpleNamespace(event_data=data))
    return data.total_episode if data.updated else listed


def _vetoed(plugin: _Plugin, media_id: str, season: int = 1) -> bool:
    """模拟宿主准备完成订阅，返回插件是否阻止。"""
    subscribe = SimpleNamespace(media_source=MediaSource.TMDB.value, media_id=media_id, season=season)
    data = SimpleNamespace(subscribe=subscribe, cancel=False, source="", reason="")
    plugin.keep_airing(SimpleNamespace(event_data=data))
    return data.cancel


def _show(plugin: _Plugin, *mal_ids: int) -> None:
    """让新番页面显示这些番；编号 60 以上的 TMDB 还没收录。"""
    rows = [
        {
            "mal_id": i, "title": f"t{i}", "name": f"番{i}", "native": "", "section": "TV 新番", "members": 100 - i,
            "score": 0, "date": "2027-01-08", "episodes": 0, "image": "", "studios": [], "source": "",
            "plot": "english", "plot_from": "MAL", "bgm_tags": ["战斗"], "tags": ["动作", "冒险"], "airing": 3,
            "tmdb": {"state": "ok", "kind": "tv", "id": 100 + i, "season": 1, "start": None, "title": "", "overview": ""}
            if i < 60 else {"state": "wait"},
        }
        for i in mal_ids
    ]  # fmt: skip
    plugin._board = SimpleNamespace(
        get=lambda year, season, force=False: {"busy": False, "time": 1, "message": "", "items": rows},
        find=lambda mal_id: next((row for row in rows if row["mal_id"] == mal_id), None),
    )


def _shown(plugin: _Plugin) -> dict:
    """页面上每部番的状态。"""
    return {item.mal_id: item.state for item in plugin.api_season(2027, "winter").items}


def test_preview_does_not_subscribe(plugin, host):
    """预览只列结果；关闭预览后才订阅，且不带多余的起始集。"""
    plugin.config["dry_run"] = True
    plugin.sync()
    assert host.added == []
    assert set(_states(plugin).values()) == {"preview"}

    plugin.config["dry_run"] = False
    plugin.sync()
    assert set(_states(plugin).values()) == {"subscribed"}
    assert [(row["media_id"], row["season"]) for row in host.added] == [("101", 1), ("102", 1)]
    assert "start_episode" not in host.added[0]


def test_deleted_subscription_is_not_added_again(plugin, host):
    """用户在宿主里删掉的订阅，强制同步也不加回来。"""
    plugin.sync()
    host.subscriptions.clear()
    plugin.sync(force=True)
    assert len(host.added) == 2


def test_existing_subscription_and_library_are_skipped(plugin, host):
    """已订阅或已入库的不重复添加。"""
    host.library.add("101")
    host.subscribe("102")
    plugin.sync()
    assert host.added == []
    assert set(_states(plugin).values()) == {"exists"}


def test_other_season_is_still_subscribed(plugin, host):
    """同一部剧订阅过别的季，不影响这一季。"""
    host.subscribe("101", season=2)
    plugin.sync()
    assert {row["media_id"] for row in host.added} == {"101", "102"}


def test_movie_and_show_with_same_id_are_different(plugin, host):
    """TMDB 的电影和剧集分开编号，编号相同也不是同一部。"""
    host.listed = [1]
    plugin.config["overrides"] = "1=movie:500"
    host.subscribe("500", season=1)
    plugin.sync()
    assert [(row["media_id"], row["mtype"]) for row in host.added] == [("500", MediaType.MOVIE)]


def test_existing_movie_is_skipped(plugin, host):
    """已经订阅的电影不重复添加。"""
    host.listed = [1]
    plugin.config["overrides"] = "1=movie:500"
    host.subscribe("500", season=None, mtype=MediaType.MOVIE)
    plugin.sync()
    assert host.added == []
    assert _states(plugin) == {"1": "exists"}


def test_empty_list_glitch_keeps_records(plugin, host):
    """列表偶尔读成空的不清记录，连续三次为空才清。"""
    plugin.sync()
    host.listed = []
    plugin.sync()
    plugin.sync()
    host.listed = [1, 2]
    plugin.sync()
    assert len(host.added) == 2

    host.listed = []
    for _ in range(3):
        plugin.sync()
    assert plugin.store["items"] == {}


def test_max_new_continues_on_next_run(plugin, host):
    """每次最多新增的数量用完后，下次接着加。"""
    plugin.config["max_new"] = 2
    host.listed = [1, 2, 3, 4, 5]
    plugin.sync()
    assert len(host.added) == 2
    plugin.sync()
    plugin.sync()
    assert len(host.added) == 5


def test_changed_override_is_processed_again(plugin, host):
    """改了手动指定后，只重新处理一次。"""
    plugin.sync()
    plugin.config["overrides"] = "1=500:S3:E13"
    plugin.sync()
    plugin.sync()
    assert len(host.added) == 3
    assert (host.added[-1]["media_id"], host.added[-1]["start_episode"]) == ("500", 13)


def test_sync_reports_why_it_failed(plugin, monkeypatch):
    """列表没公开或没填用户名时，结果里要写明。"""
    monkeypatch.setattr(plugin, "_get_list", lambda _: (400, None))
    plugin.sync()
    assert "公开" in plugin.api_result().message
    plugin.config["username"] = ""
    plugin.sync()
    assert "用户名" in plugin.api_result().message


def test_completion_is_blocked_until_mal_finishes(plugin, host):
    """没完结前不让宿主结束订阅，只管自己记录的那一季。"""
    plugin.sync()
    assert _vetoed(plugin, "101")
    assert not _vetoed(plugin, "101", season=2)
    assert not _vetoed(plugin, "999")
    host.airing = 2
    plugin.sync()
    assert not _vetoed(plugin, "101")


def test_whole_season_total(plugin, host):
    """未公布按 12 集，公布后按公布的算，不会减少宿主已有的集数。"""
    plugin.sync()
    assert _total(plugin, "101", 1) == 12
    assert _total(plugin, "101", 24) == 24
    assert _total(plugin, "999", 1) == 1
    assert _total(plugin, "101", 1, season=2) == 1

    plugin._edit(lambda items: items["1"].update(episodes=13, start=13))
    assert _total(plugin, "101", 13) == 25
    host.airing = 2
    plugin.sync()
    assert _total(plugin, "101", 1) == 1


def test_disabled_plugin_leaves_host_alone(plugin):
    """停用后不再改总集数，也不阻止完成。"""
    plugin.sync()
    plugin.config["enabled"] = False
    assert _total(plugin, "101", 1) == 1
    assert not _vetoed(plugin, "101")


def test_page_subscribe_is_real_even_in_preview(plugin, host):
    """页面上点订阅会真的订阅，英文简介不显示。"""
    plugin.config["dry_run"] = True
    _show(plugin, 5, 6)
    assert _shown(plugin) == {5: "", 6: ""}
    result = plugin.api_subscribe(5)
    assert "整季" in result.message
    assert result.item.state == "on"
    assert _shown(plugin) == {5: "on", 6: ""}
    assert len(host.added) == 1

    row = plugin.api_season(2027, "winter").items[0]
    assert (row.tags, row.plot, row.guess) == (["战斗", "冒险"], "", True)
    assert (row.episodes_total, row.episodes_have) == (12, 0)


def test_page_choice_survives_sync(plugin, monkeypatch):
    """只在页面上订阅的番不在 MAL 列表里，同步时也要保留；收录后自动订阅。"""
    _show(plugin, 5, 70)
    plugin.api_subscribe(5)
    assert plugin.api_subscribe(70).item.state == "wait"
    for _ in range(4):
        plugin.sync()
    assert {"5", "70"} <= set(plugin.store["items"])
    assert _shown(plugin)[70] == "wait"
    assert _total(plugin, "105", 1) == 12

    mapping = {**plugin._mapping(), "70": ["tv", 170, 1]}
    monkeypatch.setattr(plugin, "_mapping", lambda: mapping)
    plugin.sync(force=True)
    assert _shown(plugin)[70] == "on"


def test_page_cancel(plugin, host):
    """取消等待后不留记录；取消的订阅只有再点一次才会加回来。"""
    _show(plugin, 1, 70)
    plugin.api_subscribe(70)
    plugin.api_forget(70)
    assert "70" not in plugin.store["items"]

    plugin.sync()
    host.subscriptions.clear()
    plugin.api_forget(1)
    plugin.sync(force=True)
    assert _shown(plugin)[1] == ""
    assert len(host.added) == 2
    assert plugin.api_subscribe(1).item.state == "on"
    assert len(host.added) == 3


def test_unknown_item_and_season_return_errors(plugin):
    """页面过期或参数错误时返回可读的说明。"""
    _show(plugin, 5)
    assert "刷新" in plugin.api_subscribe(404).error


def test_account_is_validated_and_saved(plugin, monkeypatch):
    """用户名校验通过才保存。"""
    monkeypatch.setattr(plugin, "sync", lambda *_, **__: None)
    assert plugin.api_save_account("a/b").error
    assert plugin.saved is None
    result = plugin.api_save_account("https://myanimelist.net/profile/new")
    assert (result.username, result.error) == ("new", "")
    assert plugin.saved["username"] == "new"
    assert plugin.api_account().username == "new"


def test_obsolete_settings_are_dropped(plugin):
    """旧版本留下的设置不再保存。"""
    plugin.init_plugin({"username": "abc", "mode": "bind", "client_secret": "old"})
    assert set(plugin.config) == set(plugin_module.DEFAULTS)
    assert plugin.config["username"] == "abc"


def test_every_endpoint_requires_admin_and_declares_model(plugin):
    """所有接口都要求管理员，并声明具体的返回模型。"""
    for route in plugin.get_api():
        assert route["auth"] == "bear"
        assert [item.dependency for item in route["dependencies"]] == [plugin_module.get_current_active_superuser]
        assert route["response_model"].model_fields
        assert not route.get("allow_anonymous")


def test_working_network_route_is_remembered(plugin, monkeypatch):
    """直连和代理哪条能用就记住哪条；Bangumi 只走代理；始终校验证书。"""
    used: list[bool] = []
    working = {"proxied": True}

    class _Client:
        """只在指定线路上成功的网络客户端。"""

        def __init__(self, proxies: Any = None, verify: bool = False, headers: Any = None) -> None:
            """记录线路。"""
            assert verify is True
            self.proxied = bool(proxies)

        def request(self, _method: str, _url: str, **_: Any) -> Any:
            """按线路返回结果。"""
            used.append(self.proxied)
            return SimpleNamespace(status_code=200, json=dict) if self.proxied == working["proxied"] else None

    monkeypatch.setattr(plugin_module, "RequestUtils", _Client)
    monkeypatch.setattr(plugin_module, "settings", SimpleNamespace(PROXY={"https": "x"}))
    plugin._request("GET", "https://a.example/1")
    plugin._request("GET", "https://a.example/2")
    assert used == [False, True, True]

    used.clear()
    plugin._request("GET", "https://api.bgm.tv/1")
    working["proxied"] = False
    plugin._request("GET", "https://api.bgm.tv/1")
    assert used == [True, True]

    used.clear()
    plugin._request("GET", "https://a.example/3")
    plugin._request("GET", "https://a.example/4")
    assert used == [True, False, False]


def test_bangumi_paging_stops_by_total(plugin, monkeypatch):
    """Bangumi 一页可能少给几条，要按总数停止，不能多翻一页。"""
    urls = []

    def request(_method: str, url: str, _headers: Any = None, **_: Any) -> tuple:
        urls.append(url)
        offset = int(url.split("offset=")[1])
        if offset >= 100:
            return 400, None
        return 200, {"total": 100, "data": [{"id": offset + i} for i in range(49)]}

    monkeypatch.setattr(plugin, "_request", request)
    rows, complete = plugin.bangumi_month(2026, 12)
    assert (len(rows), complete, len(urls)) == (98, True, 2)

    monkeypatch.setattr(plugin, "_request", lambda *_, **__: (0, None))
    monkeypatch.setattr(plugin, "_stop", SimpleNamespace(wait=lambda _: False))
    assert plugin.bangumi_month(2027, 1) == ([], False)
