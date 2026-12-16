import asyncio
import logging
import re
import time
from dataclasses import dataclass

import aiohttp
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

API_URL = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
# Needs a Steam Web API key; returns required items ("children") without reading Workshop pages.
SERVICE_DETAILS_URL = "https://api.steampowered.com/IPublishedFileService/GetDetails/v1/"
CHANGELOG_URL = "https://steamcommunity.com/sharedfiles/filedetails/changelog/{id}"
WORKSHOP_URL = "https://steamcommunity.com/sharedfiles/filedetails/?id={id}"

BATCH_SIZE = 100
# Upper bound on Workshop pages read while following dependencies.
MAX_DEPENDENCY_LOOKUPS = 300
TIMEOUT = aiohttp.ClientTimeout(total=30)
# steamcommunity.com answers a burst of about ten page requests with HTTP 429, then 403,
# and keeps refusing for many minutes. Pages are therefore read one at a time with a gap,
# and after a refusal no page is requested until the cooldown has passed.
PAGE_INTERVAL_SECONDS = 2.0
RATE_LIMIT_COOLDOWN_SECONDS = 15 * 60
RATE_LIMIT_STATUSES = {403, 429}

_URL_ID_RE = re.compile(r"(?:[?&]id=|CommunityFilePage/)(\d+)")


class SteamError(Exception):
    pass


@dataclass(frozen=True)
class ModDetails:
    id: int
    title: str
    time_updated: int
    preview_url: str | None
    found: bool
    file_size: int = 0


@dataclass(frozen=True)
class Changelog:
    headline: str
    text: str


class PageGate:
    """Spaces out requests to steamcommunity.com and holds them back while Steam is refusing them."""

    def __init__(
        self,
        interval: float = PAGE_INTERVAL_SECONDS,
        cooldown: float = RATE_LIMIT_COOLDOWN_SECONDS,
        clock=time.monotonic,
    ):
        self.interval = interval
        self.cooldown = cooldown
        self.clock = clock
        self._next_request = 0.0
        self._blocked_until = 0.0
        self._lock: asyncio.Lock | None = None

    @property
    def blocked(self) -> bool:
        return self.clock() < self._blocked_until

    @property
    def blocked_for(self) -> float:
        """Seconds until requests are allowed again, 0 when not blocked."""
        return max(0.0, self._blocked_until - self.clock())

    async def acquire(self) -> bool:
        """Wait for this request's turn. False means Steam is refusing requests, so don't send one."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self.blocked:
                return False
            delay = self._next_request - self.clock()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next_request = self.clock() + self.interval
            return True

    def block(self) -> None:
        if not self.blocked:
            log.warning("Steam is rate limiting Workshop pages, pausing them for %d min", self.cooldown // 60)
        self._blocked_until = self.clock() + self.cooldown


pages = PageGate()

# Set from STEAM_API_KEY at startup. Without it, required items are read from Workshop pages.
api_key: str | None = None
# A mod with a known dependency (ACE3 requires CBA_A3), used to check the key at startup.
API_CHECK_MOD = 463939057


@dataclass
class DependencyGraph:
    requires: dict[int, list[int]]
    """Required items of every mod whose Workshop page could be read."""
    unreadable: list[int]
    """Mods whose page could not be read (or the lookup limit was hit)."""
    rate_limited: bool = False
    """Steam refused page requests, so some or all of the unreadable mods were never tried."""

    def edges(self) -> list[tuple[int, int]]:
        """(dependency, required_by) pairs."""
        return [(dep, parent) for parent, deps in self.requires.items() for dep in deps]


def workshop_url(mod_id: int) -> str:
    return WORKSHOP_URL.format(id=mod_id)


def parse_workshop_id(text: str) -> int | None:
    """Accepts a bare id, a Workshop URL or a steam://url/CommunityFilePage/ link."""
    text = text.strip()
    if text.isdigit():
        return int(text)
    match = _URL_ID_RE.search(text)
    return int(match.group(1)) if match else None


def parse_preset_ids(html: str) -> list[int]:
    """Workshop ids of an Arma 3 Launcher preset export, in file order. Local mods have no link and are skipped."""
    ids: list[int] = []
    for link in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        mod_id = parse_workshop_id(link["href"])
        if mod_id is not None and mod_id not in ids:
            ids.append(mod_id)
    return ids


def parse_preset_name(html: str) -> str | None:
    meta = BeautifulSoup(html, "html.parser").find("meta", attrs={"name": "arma:PresetName"})
    name = meta.get("content", "").strip() if meta else ""
    return name or None


async def fetch_details(session: aiohttp.ClientSession, ids: list[int]) -> dict[int, ModDetails]:
    """Query the public Steam API (no key needed). Ids Steam does not return are reported as not found."""
    result: dict[int, ModDetails] = {}
    for start in range(0, len(ids), BATCH_SIZE):
        chunk = ids[start : start + BATCH_SIZE]
        form = {"itemcount": str(len(chunk))}
        for i, mod_id in enumerate(chunk):
            form[f"publishedfileids[{i}]"] = str(mod_id)
        try:
            async with session.post(API_URL, data=form, timeout=TIMEOUT) as resp:
                if resp.status != 200:
                    raise SteamError(f"Steam API returned HTTP {resp.status}")
                payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise SteamError(f"Steam API request failed: {exc!r}") from exc

        for item in payload.get("response", {}).get("publishedfiledetails", []):
            try:
                mod_id = int(item["publishedfileid"])
            except (KeyError, ValueError):
                continue
            found = item.get("result") == 1
            result[mod_id] = ModDetails(
                id=mod_id,
                title=item.get("title") or str(mod_id),
                time_updated=int(item.get("time_updated") or 0),
                preview_url=item.get("preview_url") or None,
                found=found,
                file_size=int(item.get("file_size") or 0),
            )
    for mod_id in ids:
        result.setdefault(mod_id, ModDetails(mod_id, str(mod_id), 0, None, False))
    return result


async def fetch_children(session: aiohttp.ClientSession, ids: list[int]) -> dict[int, list[int]]:
    """Required items of each mod from the keyed Steam API. Mods Steam does not return, or
    reports as missing or hidden, map to []. Raises SteamError; messages never contain the key."""
    if not api_key:
        raise SteamError("No Steam API key configured")
    result: dict[int, list[int]] = {}
    for start in range(0, len(ids), BATCH_SIZE):
        chunk = ids[start : start + BATCH_SIZE]
        params = {"key": api_key, "includechildren": "true"}
        for i, mod_id in enumerate(chunk):
            params[f"publishedfileids[{i}]"] = str(mod_id)
        try:
            async with session.get(SERVICE_DETAILS_URL, params=params, timeout=TIMEOUT) as resp:
                if resp.status in (401, 403):
                    raise SteamError(f"Steam API rejected the key (HTTP {resp.status})")
                if resp.status != 200:
                    raise SteamError(f"Steam API returned HTTP {resp.status}")
                payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            # The request URL holds the key, so only the error type is reported.
            raise SteamError(f"Steam API request failed: {type(exc).__name__}") from None
        for item in payload.get("response", {}).get("publishedfiledetails", []):
            try:
                mod_id = int(item["publishedfileid"])
            except (KeyError, TypeError, ValueError):
                continue
            children: list[int] = []
            if item.get("result") == 1:
                for child in item.get("children") or []:
                    try:
                        child_id = int(child["publishedfileid"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if child_id != mod_id and child_id not in children:
                        children.append(child_id)
            result[mod_id] = children
    for mod_id in ids:
        result.setdefault(mod_id, [])
    return result


async def check_api_key(session: aiohttp.ClientSession) -> bool:
    """Try the configured key once. If it does not work, required items are read from Workshop pages."""
    global api_key
    if not api_key:
        log.info("No STEAM_API_KEY set, reading required items from Workshop pages")
        return False
    try:
        children = await fetch_children(session, [API_CHECK_MOD])
    except SteamError as exc:
        log.warning("%s; reading required items from Workshop pages instead", exc)
        api_key = None
        return False
    if not children.get(API_CHECK_MOD):
        log.warning("Steam API returned no required items for a test mod; reading Workshop pages instead")
        api_key = None
        return False
    log.info("Steam API key works, required items are read from the Steam API")
    return True


def parse_changelog(html: str) -> Changelog | None:
    """Newest entry of the Workshop changelog page, or None if the layout is not recognised."""
    entry = BeautifulSoup(html, "html.parser").select_one(".workshopAnnouncement")
    if entry is None:
        return None
    body = entry.find("p")
    text = body.get_text("\n", strip=True) if body else ""
    if not text:
        return None
    headline = entry.select_one(".headline")
    return Changelog(headline.get_text(" ", strip=True) if headline else "", text)


async def fetch_page(session: aiohttp.ClientSession, url: str, what: str) -> str | None:
    """HTML of a steamcommunity.com page, or None if it could not be read or Steam is rate limiting."""
    if not await pages.acquire():
        log.info("Skipping %s, Steam is rate limiting Workshop pages", what)
        return None
    try:
        async with session.get(
            url,
            timeout=TIMEOUT,
            headers={"Accept-Language": "en"},
            cookies={"Steam_Language": "english"},
        ) as resp:
            if resp.status in RATE_LIMIT_STATUSES:
                log.warning("%s returned HTTP %s", what, resp.status)
                pages.block()
                return None
            if resp.status != 200:
                log.warning("%s returned HTTP %s", what, resp.status)
                return None
            return await resp.text()
    except (aiohttp.ClientError, TimeoutError) as exc:
        log.warning("%s failed: %r", what, exc)
        return None


async def fetch_changelog(session: aiohttp.ClientSession, mod_id: int) -> Changelog | None:
    """Best effort: any failure just means the notification goes out without a change note."""
    html = await fetch_page(session, CHANGELOG_URL.format(id=mod_id), f"Changelog for {mod_id}")
    return parse_changelog(html) if html is not None else None


def parse_required_items(html: str) -> list[int]:
    """Workshop ids listed under "Required items" on a Workshop page, in page order."""
    container = BeautifulSoup(html, "html.parser").find(id="RequiredItems")
    if container is None:
        return []
    ids: list[int] = []
    for link in container.find_all("a", href=True):
        mod_id = parse_workshop_id(link["href"])
        if mod_id is not None and mod_id not in ids:
            ids.append(mod_id)
    return ids


async def fetch_required_items(session: aiohttp.ClientSession, mod_id: int) -> list[int] | None:
    """Required items of a mod, from the Steam API if a key is set, else from its Workshop page.
    None if neither could be read."""
    if api_key:
        try:
            return (await fetch_children(session, [mod_id]))[mod_id]
        except SteamError as exc:
            log.warning("Required items of %s: %s, trying the Workshop page", mod_id, exc)
    html = await fetch_page(session, WORKSHOP_URL.format(id=mod_id), f"Workshop page of {mod_id}")
    if html is None:
        return None
    return [i for i in parse_required_items(html) if i != mod_id]


async def _read_level(session: aiohttp.ClientSession, batch: list[int], graph: "DependencyGraph") -> list[int]:
    """Required items of every mod in batch into graph; returns the mods found."""
    if api_key:
        try:
            children = await fetch_children(session, batch)
        except SteamError as exc:
            log.warning("Required items from the Steam API: %s, reading Workshop pages instead", exc)
        else:
            graph.requires.update(children)
            return [d for mod_id in batch for d in children[mod_id]]
    found: list[int] = []
    for index, mod_id in enumerate(batch):
        if pages.blocked:
            graph.rate_limited = True
            graph.unreadable.extend(batch[index:])
            return found
        deps = await fetch_required_items(session, mod_id)
        if deps is None:
            graph.unreadable.append(mod_id)
            continue
        graph.requires[mod_id] = deps
        found.extend(deps)
    return found


async def resolve_dependencies(
    session: aiohttp.ClientSession, roots: list[int], max_lookups: int = MAX_DEPENDENCY_LOOKUPS
) -> DependencyGraph:
    """Follow required items from the roots, level by level, looking each mod up at most once.

    With an API key a whole level is one request. Without one, Workshop pages are read one
    after another (see PageGate); once Steam refuses them, the rest are reported as unreadable."""
    graph = DependencyGraph({}, [])
    seen: set[int] = set()
    level = list(dict.fromkeys(roots))

    while level:
        budget = max_lookups - len(seen)
        batch, skipped = level[:budget], level[budget:]
        graph.unreadable.extend(skipped)
        seen.update(level)
        found = await _read_level(session, batch, graph)
        if graph.rate_limited:
            return graph
        level = list(dict.fromkeys(d for d in found if d not in seen))
    graph.rate_limited = pages.blocked
    return graph
