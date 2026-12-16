import asyncio

import aiohttp
import pytest

from bot import steam
from bot.config import Config

KEY = "SECRETKEY123"


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    async def __aenter__(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self.payload


class ApiSession:
    """Answers GetDetails from a {mod_id: [children]} table; ids not in it come back as missing."""

    def __init__(self, table, status=200, error=None):
        self.table = table
        self.status = status
        self.error = error
        self.requests = []

    def get(self, url, params=None, **kwargs):
        ids = [int(v) for k, v in (params or {}).items() if k.startswith("publishedfileids[")]
        self.requests.append((url, params, ids))
        if self.error:
            return FakeResponse(0, self.error)
        items = []
        for mod_id in ids:
            if mod_id in self.table:
                children = [{"publishedfileid": str(c), "sortorder": n, "file_type": 0} for n, c in enumerate(self.table[mod_id])]
                items.append({"publishedfileid": str(mod_id), "result": 1, "children": children})
            else:
                items.append({"publishedfileid": str(mod_id), "result": 9})
        return FakeResponse(self.status, {"response": {"publishedfiledetails": items}})


@pytest.fixture
def with_key(monkeypatch):
    monkeypatch.setattr(steam, "api_key", KEY)


def test_config_reads_optional_key(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "t")
    monkeypatch.delenv("STEAM_API_KEY", raising=False)
    assert Config.from_env().steam_api_key is None
    monkeypatch.setenv("STEAM_API_KEY", f"  {KEY} ")
    config = Config.from_env()
    assert config.steam_api_key == KEY
    assert KEY not in repr(config)


def test_fetch_children_parses_and_sends_key(with_key):
    session = ApiSession({1: [2, 3, 1, 2]})
    children = asyncio.run(steam.fetch_children(session, [1, 4]))
    assert children == {1: [2, 3], 4: []}  # self and duplicates dropped, missing item has none
    url, params, ids = session.requests[0]
    assert url == steam.SERVICE_DETAILS_URL
    assert params["key"] == KEY and params["includechildren"] == "true" and ids == [1, 4]


def test_errors_never_contain_the_key(with_key):
    for session in (ApiSession({}, status=403), ApiSession({}, error=aiohttp.ClientConnectionError(f"?key={KEY}"))):
        with pytest.raises(steam.SteamError) as info:
            asyncio.run(steam.fetch_children(session, [1]))
        assert KEY not in str(info.value)
        assert info.value.__cause__ is None


def test_resolve_uses_one_request_per_level(with_key, monkeypatch):
    async def no_pages(*args):
        raise AssertionError("Workshop pages must not be read when the API works")

    monkeypatch.setattr(steam, "fetch_page", no_pages)
    session = ApiSession({1: [2, 3], 2: [3, 4], 3: [], 4: [1]})
    graph = asyncio.run(steam.resolve_dependencies(session, [1]))
    assert graph.requires == {1: [2, 3], 2: [3, 4], 3: [], 4: [1]}
    assert graph.unreadable == [] and not graph.rate_limited
    assert [ids for _, _, ids in session.requests] == [[1], [2, 3], [4]]


def test_resolve_falls_back_to_pages_when_api_fails(with_key, monkeypatch):
    monkeypatch.setattr(steam, "fetch_required_items", REAL_FETCH_REQUIRED_ITEMS)

    async def fake_page(session, url, what):
        return '<div id="RequiredItems"><a href="?id=2">CBA</a></div>' if "id=1" in url else "<html></html>"

    monkeypatch.setattr(steam, "fetch_page", fake_page)
    graph = asyncio.run(steam.resolve_dependencies(ApiSession({}, status=500), [1]))
    assert graph.requires == {1: [2], 2: []}


def test_check_api_key(monkeypatch):
    monkeypatch.setattr(steam, "api_key", KEY)
    assert asyncio.run(steam.check_api_key(ApiSession({steam.API_CHECK_MOD: [450814997]})))
    assert steam.api_key == KEY

    assert not asyncio.run(steam.check_api_key(ApiSession({}, status=403)))
    assert steam.api_key is None  # rejected key: fall back to Workshop pages

    monkeypatch.setattr(steam, "api_key", KEY)
    assert not asyncio.run(steam.check_api_key(ApiSession({})))  # answers, but without children
    assert steam.api_key is None


REAL_FETCH_REQUIRED_ITEMS = steam.fetch_required_items
