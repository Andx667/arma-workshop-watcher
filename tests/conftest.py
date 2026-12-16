import pytest

from bot import steam


@pytest.fixture(autouse=True)
def no_workshop_pages(monkeypatch):
    """Tests never read real Workshop pages; mods have no required items unless a test says otherwise."""

    async def fake_required_items(session, mod_id):
        return []

    monkeypatch.setattr(steam, "fetch_required_items", fake_required_items)


@pytest.fixture(autouse=True)
def fresh_page_gate(monkeypatch):
    """Each test gets its own unthrottled, unblocked gate for Workshop pages."""
    gate = steam.PageGate(interval=0)
    monkeypatch.setattr(steam, "pages", gate)
    return gate


@pytest.fixture(autouse=True)
def no_api_key(monkeypatch):
    """Tests use Workshop pages unless they set a key."""
    monkeypatch.setattr(steam, "api_key", None)
