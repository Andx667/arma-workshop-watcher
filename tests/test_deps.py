import asyncio

from bot import steam
from bot.deps import describe_result, watch_dependencies
from bot.steam import DependencyGraph, parse_required_items, resolve_dependencies
from bot.store import Store

# conftest replaces fetch_required_items; keep the real one for the HTTP-level tests.
REAL_FETCH_REQUIRED_ITEMS = steam.fetch_required_items

WORKSHOP_HTML = """
<div class="requiredItemsContainer" id="RequiredItems">
  <a href="https://steamcommunity.com/workshop/filedetails/?id=450814997" target="_blank">
    <div class="requiredItem">CBA_A3</div></a>
  <a href="https://steamcommunity.com/workshop/filedetails/?id=450814997"><div class="requiredItem">dup</div></a>
</div>
<div class="panel"><a href="https://www.facebook.com/ACE3Mod">Facebook</a>
  <a href="https://steamcommunity.com/sharedfiles/filedetails/?id=123">not a dependency</a></div>
"""


def test_parse_required_items_only_reads_the_required_block():
    assert parse_required_items(WORKSHOP_HTML) == [450814997]
    assert parse_required_items("<html><body>no deps</body></html>") == []


def fake_pages(monkeypatch, pages, calls=None):
    async def fake_required_items(session, mod_id):
        if calls is not None:
            calls.append(mod_id)
        return pages.get(mod_id, [])

    monkeypatch.setattr(steam, "fetch_required_items", fake_required_items)


def test_resolve_follows_transitive_and_cycles(monkeypatch):
    calls = []
    # 1 -> 2 -> 3 -> 1 (cycle), 1 -> 4, page of 4 unreadable
    fake_pages(monkeypatch, {1: [2, 4], 2: [3], 3: [1], 4: None}, calls)
    graph = asyncio.run(resolve_dependencies(None, [1]))
    assert graph.requires == {1: [2, 4], 2: [3], 3: [1]}
    assert graph.unreadable == [4]
    assert sorted(calls) == [1, 2, 3, 4]  # each page read once


def test_resolve_respects_lookup_limit(monkeypatch):
    fake_pages(monkeypatch, {1: [2, 3], 2: [4]})
    graph = asyncio.run(resolve_dependencies(None, [1], max_lookups=2))
    assert graph.requires == {1: [2, 3], 2: [4]}
    assert graph.unreadable == [3, 4]  # 3 hit the limit, 4 was found but never read


def fake_details(monkeypatch, missing=()):
    async def details(session, ids):
        return {i: steam.ModDetails(i, f"Mod {i}", 100, None, i not in missing) for i in ids}

    monkeypatch.setattr(steam, "fetch_details", details)


def test_watch_dependencies_adds_and_links(tmp_path, monkeypatch):
    async def scenario():
        fake_details(monkeypatch, missing={5})
        store = await Store.open(tmp_path / "db.sqlite")
        await store.add_mod(10, 1, "Mod 1", 100)
        await store.add_mod(10, 3, "Mod 3", 100)  # already watched dependency
        graph = DependencyGraph({1: [2, 3, 5], 2: [3]}, [7])
        result = await watch_dependencies(store, None, 10, [1], graph)

        assert [d.id for d in result.added] == [2]
        assert result.not_found == [5]
        assert result.unreadable == [7]
        assert await store.guild_mod_ids(10) == {1, 2, 3}
        assert await store.required_by(10, 3) == ["Mod 1", "Mod 2"]
        assert await store.guild_mod_ids(20) == set()  # other servers untouched

        text = describe_result(result)
        assert "**Mod 2**" in text and "5" in text and "1 mod(s)" in text

        await store.remove_mod(10, 1)
        assert await store.required_by(10, 2) == []
        assert await store.required_by(10, 3) == ["Mod 2"]
        await store.close()

    asyncio.run(scenario())


def test_nothing_to_add_is_silent(tmp_path, monkeypatch):
    async def scenario():
        fake_details(monkeypatch)
        store = await Store.open(tmp_path / "db.sqlite")
        await store.add_mod(10, 1, "Mod 1", 100)
        result = await watch_dependencies(store, None, 10, [1], DependencyGraph({1: []}, []))
        assert describe_result(result) == ""
        await store.close()

    asyncio.run(scenario())


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeResponse:
    def __init__(self, status, text=""):
        self.status = status
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return self._text


class FakeSession:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.urls = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        return FakeResponse(self.statuses.pop(0), WORKSHOP_HTML)


def test_rate_limit_stops_requests_until_cooldown(monkeypatch):
    clock = FakeClock()
    gate = steam.PageGate(interval=0, cooldown=900, clock=clock)
    monkeypatch.setattr(steam, "pages", gate)
    monkeypatch.setattr(steam, "fetch_required_items", REAL_FETCH_REQUIRED_ITEMS)
    session = FakeSession([200, 429, 200])

    async def scenario():
        assert await steam.fetch_required_items(session, 1) == [450814997]
        assert await steam.fetch_required_items(session, 2) is None  # 429 blocks the gate
        assert gate.blocked and gate.blocked_for == 900
        assert await steam.fetch_changelog(session, 3) is None  # not even requested
        assert len(session.urls) == 2
        clock.now += 901
        assert await steam.fetch_required_items(session, 4) == [450814997]
        assert len(session.urls) == 3

    asyncio.run(scenario())


def test_gate_spaces_requests(monkeypatch):
    clock = FakeClock()
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(steam.asyncio, "sleep", fake_sleep)
    gate = steam.PageGate(interval=2, cooldown=900, clock=clock)

    async def scenario():
        assert await gate.acquire()
        clock.now += 0.5
        assert await gate.acquire()
        assert await gate.acquire()

    asyncio.run(scenario())
    assert slept == [1.5, 2]


def test_resolve_stops_when_rate_limited(monkeypatch):
    calls = []

    async def fake_required_items(session, mod_id):
        calls.append(mod_id)
        if mod_id == 2:
            steam.pages.block()
            return None
        return {1: [2, 3, 4]}.get(mod_id, [])

    monkeypatch.setattr(steam, "fetch_required_items", fake_required_items)
    graph = asyncio.run(resolve_dependencies(None, [1]))
    assert calls == [1, 2]  # 3 and 4 are never requested
    assert graph.rate_limited
    assert graph.unreadable == [2, 3, 4]

    text = describe_result(steam_deps_result(graph))
    assert "Steam is limiting" in text and "3 mod(s)" in text and "15 min" in text


def steam_deps_result(graph):
    from bot.deps import DependencyResult

    return DependencyResult(unreadable=list(graph.unreadable), rate_limited=graph.rate_limited)
