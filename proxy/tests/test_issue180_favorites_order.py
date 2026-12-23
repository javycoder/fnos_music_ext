"""issue #180：收藏列表里的在线收藏按收藏时间穿插进官方条目。

此前在线收藏一律接在整页官方条目之后，而且每一页都重复一遍：新收藏的在线歌曲
排在整页官方收藏的后面，看起来像「收藏了但不显示」。官方条目本身不带收藏时间，
穿插要靠 root 只读租约内读出的官方收藏时间线。
"""
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import proxy.app as appmod
from proxy.app import CONF, app, fake_official_guid

USER = "user-a"
BASE = datetime(2026, 12, 15, 20, 0, 0, tzinfo=timezone(timedelta(hours=8)))
NOT_FOUND = httpx.MockTransport(lambda request: httpx.Response(404, json={"ok": False}))


def _official_ts(seconds_ago: float) -> str:
    """官方库 favorite_track.created_at 的实际写法（纳秒 + 时区偏移）。"""
    moment = BASE - timedelta(seconds=seconds_ago)
    offset = f"{moment:%z}"
    return f"{moment:%Y-%m-%d %H:%M:%S}.055358798{offset[:3]}:{offset[3:]}"


def _epoch(seconds_ago: float) -> int:
    return int((BASE - timedelta(seconds=seconds_ago)).timestamp())


def _official_db(db_path: str, favorites: "list[tuple[str, float]]", *, legacy_schema: bool = False):
    """按官方 1.1.19 的表结构建库；favorites 为 [(曲目 guid, 多少秒前收藏)]。"""
    created = "" if legacy_schema else "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
    con = sqlite3.connect(db_path)
    con.executescript(f"""
        CREATE TABLE user (id INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT NOT NULL UNIQUE,
                           name TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL);
        CREATE TABLE track (id INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT NOT NULL UNIQUE,
                            title TEXT NOT NULL);
        CREATE TABLE favorite_track (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            track_id INTEGER NOT NULL,
            {created}
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uk_favorite_track_user_track UNIQUE (user_id, track_id));
    """)
    con.execute("INSERT INTO user (id, guid, name, role, status) VALUES (1, ?, '甲', 'member', 'active')",
                (USER,))
    # 另一位用户的收藏：不能混进当前用户的时间线
    con.execute("INSERT INTO user (id, guid, name, role, status) VALUES (2, 'user-b', '乙', 'member', 'active')")
    con.execute("INSERT INTO track (id, guid, title) VALUES (900, 'off-other-user', 'off-other-user')")
    con.execute("INSERT INTO favorite_track (user_id, track_id, updated_at) VALUES (2, 900, 0)")
    for index, (guid, seconds_ago) in enumerate(favorites, start=1):
        con.execute("INSERT INTO track (id, guid, title) VALUES (?, ?, ?)", (index, guid, guid))
        if legacy_schema:
            con.execute("INSERT INTO favorite_track (user_id, track_id, updated_at) VALUES (1, ?, 0)", (index,))
        else:
            con.execute("INSERT INTO favorite_track (user_id, track_id, created_at) VALUES (1, ?, ?)",
                        (index, _official_ts(seconds_ago)))
    con.commit()
    con.close()


def _official_item(guid: str) -> dict:
    return {
        "guid": guid, "title": guid,
        "artists": [{"name": "周杰伦", "guid": f"{guid}:artist"}],
        "album": {"name": "叶惠美", "guid": f"{guid}:album"},
        "duration": 226000, "isFavorite": True,
    }


def _write_online_favorites(fav_dir: str, favorites: "list[tuple[str, float]]") -> None:
    items = [{
        "guid": guid,
        "createdAt": _epoch(seconds_ago),
        "track": {"guid": guid, "title": guid, "artists": [{"name": "周杰伦"}],
                  "album": {"name": "叶惠美"}, "duration": 226000},
    } for guid, seconds_ago in favorites]
    with open(os.path.join(fav_dir, f"{USER}.json"), "w", encoding="utf-8") as handle:
        json.dump({"items": items}, handle, ensure_ascii=False)


class FakeOfficial:
    """按 page/size 切页的官方收藏列表。"""

    def __init__(self, favorites: "list[tuple[str, float]]", sort: str = "favoriteAt,desc"):
        self.items = sorted(favorites, key=lambda item: item[1], reverse=sort.endswith("asc"))
        self.sort = sort
        self.extra: list[dict] = []
        self.calls: list[tuple[int, int, str]] = []

    def install(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/user/me"):
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"guid": USER}})
            if request.url.path.endswith("/favorite-track/list"):
                page = int(request.url.params.get("page") or 1)
                size = int(request.url.params.get("size") or 50)
                self.calls.append((page, size, request.url.params.get("sort")))
                items = self.items if size == -1 else self.items[(page - 1) * size: page * size]
                data = {"list": [_official_item(guid) for guid, _ in items] + self.extra,
                        "total": len(self.items), "sort": self.sort}
                return httpx.Response(200, json={"code": 0, "msg": "", "data": data})
            return httpx.Response(500)

        app.state.upstream_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://unix")


@pytest.fixture
def env(tmp_path, monkeypatch):
    appmod._SEARCH_CACHE.clear()
    appmod._FAKE_GUID_REVERSE.clear()
    fav_dir = str(tmp_path / "online_favorites")
    os.makedirs(fav_dir)
    monkeypatch.setitem(CONF, "fav_dir", fav_dir)
    monkeypatch.setitem(CONF, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setitem(CONF, "library_dir", str(tmp_path / "library"))
    monkeypatch.setitem(CONF, "music_db", str(tmp_path / "music.db"))
    monkeypatch.setitem(CONF, "fav_auto_bind", False)
    app.state.musicdl_client = httpx.AsyncClient(transport=NOT_FOUND, base_url="http://127.0.0.1:8768")
    app.state.musicbox_client = httpx.AsyncClient(transport=NOT_FOUND, base_url="http://127.0.0.1:8770")
    app.state.lx_client = httpx.AsyncClient(transport=NOT_FOUND, base_url="http://127.0.0.1:8772")
    yield {"db": str(tmp_path / "music.db"), "fav_dir": fav_dir}
    appmod._SEARCH_CACHE.clear()
    appmod._FAKE_GUID_REVERSE.clear()


def _page(client: TestClient, query: str) -> "tuple[list[str], int]":
    resp = client.get(f"/music/api/v1/favorite-track/list?{query}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    return [item["guid"] for item in body["data"]["list"]], body["data"]["total"]


def _online(suffix: str) -> str:
    return fake_official_guid(f"online:kuwo:{suffix}")


def test_newest_online_favorite_sorts_by_favorite_time(env):
    """在线收藏按收藏时间落位：最新的一首排在最前，较旧的一首选在两首官方收藏之间。"""
    official = [("off-old", 3000), ("off-mid", 2000), ("off-new", 1000)]
    _official_db(env["db"], official)
    _write_online_favorites(env["fav_dir"], [("online:kuwo:2", 2500), ("online:kuwo:1", 500)])
    fake = FakeOfficial(official)
    fake.install()

    with TestClient(app) as client:
        guids, total = _page(client, "page=1&size=50")
        # 在线条目的形状照旧对齐官方
        item = client.get("/music/api/v1/favorite-track/list?page=1&size=50").json()["data"]["list"][0]

    assert guids == [_online("1"), "off-new", "off-mid", _online("2"), "off-old"]
    assert total == 5
    assert item["isFavorite"] is True
    assert item["createdAt"] == _epoch(500)
    # 上游请求原样透传（排序参数不改写）
    assert fake.calls[-1] == (1, 50, None)


def test_online_favorites_appear_once_across_pages(env):
    """跨页不重不漏：每条在线收藏只落在按收藏时间所属的那一页，total 含在线条目。"""
    official = [(f"off-{10 - k}", 980 + 2 * k) for k in range(10)]      # off-10 最新 … off-1 最早
    online = [("online:kuwo:1", 970), ("online:kuwo:2", 985), ("online:kuwo:3", 5000)]
    _official_db(env["db"], official)
    _write_online_favorites(env["fav_dir"], online)
    FakeOfficial(official).install()

    with TestClient(app) as client:
        pages = [_page(client, f"page={number}&size=5") for number in (1, 2, 3)]

    assert pages[0] == ([_online("1"), "off-10", "off-9", "off-8", _online("2"), "off-7", "off-6"], 13)
    assert pages[1] == (["off-5", "off-4", "off-3", "off-2", "off-1"], 13)
    # 官方已无更多条目：比全部官方收藏都旧的在线收藏落在自己的位次上
    assert pages[2] == ([_online("3")], 13)


def test_size_minus_one_returns_whole_list_in_time_order(env):
    official = [("off-old", 3000), ("off-mid", 2000), ("off-new", 1000)]
    online = [("online:kuwo:1", 500), ("online:kuwo:2", 2500), ("online:kuwo:3", 4000)]
    _official_db(env["db"], official)
    _write_online_favorites(env["fav_dir"], online)
    FakeOfficial(official).install()

    with TestClient(app) as client:
        guids, total = _page(client, "page=1&size=-1")

    assert guids == [_online("1"), "off-new", "off-mid", _online("2"), "off-old", _online("3")]
    assert total == 6


def test_ascending_sort_interleaves_oldest_first(env):
    official = [("off-old", 3000), ("off-mid", 2000), ("off-new", 1000)]
    online = [("online:kuwo:1", 500), ("online:kuwo:2", 2500)]
    _official_db(env["db"], official)
    _write_online_favorites(env["fav_dir"], online)
    FakeOfficial(official, sort="favoriteAt,asc").install()

    with TestClient(app) as client:
        guids, _total = _page(client, "page=1&size=50&sort=favoriteAt%2Casc")

    assert guids == ["off-old", _online("2"), "off-mid", "off-new", _online("1")]


@pytest.mark.parametrize("sort", ["desc", "asc"])
def test_equal_favorite_time_keeps_official_first(env, sort):
    """收藏时间相同（只精确到秒）时官方条目排在前，升序降序都一样。"""
    official = [("off-a", 1000)]
    online = [("online:kuwo:1", 1000)]
    _official_db(env["db"], official)
    _write_online_favorites(env["fav_dir"], online)
    FakeOfficial(official, sort=f"favoriteAt,{sort}").install()

    with TestClient(app) as client:
        guids, _total = _page(client, f"page=1&size=50&sort=favoriteAt%2C{sort}")

    assert guids == ["off-a", _online("1")]


def test_without_online_favorites_list_is_unchanged(env):
    official = [("off-old", 3000), ("off-new", 1000)]
    _official_db(env["db"], official)
    FakeOfficial(official).install()

    with TestClient(app) as client:
        guids, total = _page(client, "page=1&size=50")

    assert guids == ["off-new", "off-old"]
    assert total == 2


_OFFICIAL = [("off-old", 3000), ("off-mid", 2000), ("off-new", 1000)]
_ONLINE = [("online:kuwo:2", 2500), ("online:kuwo:1", 500)]
# 条件不具备时的原有顺序：整页官方条目之后接全部在线收藏（按收藏时间倒序）
_APPENDED = ["off-new", "off-mid", "off-old"] + [_online("1"), _online("2")]


def test_falls_back_when_official_db_cannot_be_opened(env, monkeypatch):
    """官方库打不开：读不到收藏时间线，保持原有顺序，不报错。"""
    monkeypatch.setitem(CONF, "music_db", env["db"] + ".missing")
    _write_online_favorites(env["fav_dir"], _ONLINE)
    FakeOfficial(_OFFICIAL).install()

    with TestClient(app) as client:
        guids, total = _page(client, "page=1&size=50")

    assert guids == _APPENDED
    assert total == 5


def test_falls_back_when_official_db_has_unexpected_schema(env):
    _official_db(env["db"], _OFFICIAL, legacy_schema=True)
    _write_online_favorites(env["fav_dir"], _ONLINE)
    FakeOfficial(_OFFICIAL).install()

    with TestClient(app) as client:
        guids, total = _page(client, "page=1&size=50")

    assert guids == _APPENDED
    assert total == 5


def test_falls_back_when_official_item_is_missing_from_timeline(env):
    """官方当前页里有对不上时间线的条目：算不出位次，保持原有顺序。"""
    _official_db(env["db"], _OFFICIAL)
    _write_online_favorites(env["fav_dir"], _ONLINE)
    fake = FakeOfficial(_OFFICIAL)
    fake.extra = [_official_item("off-unknown")]
    fake.install()

    with TestClient(app) as client:
        guids, total = _page(client, "page=1&size=50")

    assert guids == ["off-new", "off-mid", "off-old", "off-unknown"] + [_online("1"), _online("2")]
    assert total == 5


def test_falls_back_without_size_param_or_for_non_time_sort(env):
    """没带 size 算不出该落在哪一页；不是按收藏时间排序时位次无意义：都保持原有顺序。"""
    _official_db(env["db"], _OFFICIAL)
    _write_online_favorites(env["fav_dir"], _ONLINE)
    fake = FakeOfficial(_OFFICIAL, sort="title,asc")
    fake.install()
    # 官方当前页原样保留（假上游按自己的排序返回），在线收藏接在后面
    appended = [guid for guid, _ in fake.items] + [_online("1"), _online("2")]

    with TestClient(app) as client:
        assert _page(client, "page=1") == (appended, 5)
        assert _page(client, "page=1&size=50&sort=title%2Casc") == (appended, 5)


def test_applied_sort_wins_over_request_param(env):
    """以官方实际生效的排序为准：请求带时间排序、官方回的是别的排序时不穿插。"""
    _official_db(env["db"], _OFFICIAL)
    _write_online_favorites(env["fav_dir"], _ONLINE)
    fake = FakeOfficial(_OFFICIAL, sort="title,asc")
    fake.install()

    with TestClient(app) as client:
        guids, _total = _page(client, "page=1&size=50&sort=favoriteAt%2Cdesc")

    assert guids == [guid for guid, _ in fake.items] + [_online("1"), _online("2")]


def test_time_sort_and_window_detection():
    from starlette.requests import Request

    def request(query: str = "") -> Request:
        return Request({"type": "http", "headers": [], "query_string": query.encode()})

    assert appmod._favorite_time_sort(request("sort=favoriteAt%2Cdesc"), None) is False
    assert appmod._favorite_time_sort(request("sort=favoriteAt,asc"), None) is True
    # 官方前端翻页补拉不带排序参数：以响应里的生效排序为准
    assert appmod._favorite_time_sort(request(""), "favoriteAt,asc") is True
    assert appmod._favorite_time_sort(request("sort=title,asc"), "favoriteAt,desc") is False
    assert appmod._favorite_time_sort(request("sort=favoriteAt%2Cdesc"), "title,asc") is None
    assert appmod._favorite_time_sort(request("sort=title%2Casc"), None) is None
    # 都没带：官方默认按收藏时间倒序
    assert appmod._favorite_time_sort(request(""), None) is False

    assert appmod._favorite_list_window(request("page=2&size=100")) == (2, 100)
    assert appmod._favorite_list_window(request("size=-1")) == (1, -1)
    assert appmod._favorite_list_window(request("page=0&size=abc")) == (1, 50)
    assert appmod._favorite_list_window(request("page=3")) is None
