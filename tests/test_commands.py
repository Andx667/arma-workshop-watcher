import asyncio

import discord

from bot import steam
from bot.commands import build_status_embed, channel_health, permission_hint, ping_hint, unpingable_roles
from bot.poller import Poller
from bot.store import Store, WatchedMod


class FakeChannel:
    def __init__(self, channel_id, perms):
        self.mention = f"<#{channel_id}>"
        self.perms = perms

    def permissions_for(self, member):
        return self.perms


class FakeGuild:
    me = object()

    def __init__(self, channels):
        self.channels = channels

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


ALL_PERMS = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)


def test_channel_health():
    guild = FakeGuild({1: FakeChannel(1, ALL_PERMS), 2: FakeChannel(2, discord.Permissions(view_channel=True))})
    assert channel_health(guild, None)[0] is False
    assert channel_health(guild, 1) == (True, "✅ <#1>")
    assert channel_health(guild, 2) == (False, "⚠️ <#2>: I am missing Send Messages, Embed Links")
    ok, text = channel_health(guild, 3)
    assert not ok and "no longer exists" in text


def test_status_embed_reports_problems(tmp_path, monkeypatch):
    async def scenario():
        state = {"down": True}

        async def fake_details(session, ids):
            if state["down"]:
                raise steam.SteamError("Steam API returned HTTP 503")
            return {i: steam.ModDetails(i, "Cool Mod", 100, None, True) for i in ids}

        monkeypatch.setattr(steam, "fetch_details", fake_details)
        store = await Store.open(tmp_path / "db.sqlite")
        await store.add_mod(10, 1, "Cool Mod", 100)
        poller = Poller(None, store, None, 10, tmp_path / "hb")
        guild = FakeGuild({99: FakeChannel(99, ALL_PERMS)})

        await poller.run_once()
        embed = build_status_embed(poller, guild, 99, 1, [WatchedMod(2, "Gone Mod")])
        fields = {f.name: f.value for f in embed.fields}
        assert embed.colour == discord.Colour.orange()
        assert fields["Last successful check"] == "None since the bot started"
        assert "HTTP 503" in fields["Steam"]
        assert fields["Notification channel"] == "✅ <#99>"
        assert "Gone Mod" in fields["Removed or hidden on Steam (1)"]

        state["down"] = False
        await poller.run_once()
        embed = build_status_embed(poller, guild, 99, 1, [])
        fields = {f.name: f.value for f in embed.fields}
        assert embed.colour == discord.Colour.green()
        assert fields["Last successful check"].startswith("<t:")
        assert fields["Steam"] == "✅ Answering"
        assert fields["Next check"] == "Not scheduled"  # loop is not running in tests
        await store.close()

    asyncio.run(scenario())


def test_missing_mods_lists_only_flagged(tmp_path):
    async def scenario():
        store = await Store.open(tmp_path / "db.sqlite")
        await store.add_mod(10, 1, "Here", 100)
        await store.add_mod(10, 2, "Gone", 100)
        await store.add_mod(20, 2, "Gone", 100)
        await store.set_missing(2, True)
        assert await store.missing_mods(10) == [WatchedMod(2, "Gone")]
        await store.close()

    asyncio.run(scenario())


def test_permission_hint_names_missing_permissions_and_role():
    class Role:
        name = "arma-workshop-watcher"

    class Guild:
        self_role = Role()

    text = permission_hint(FakeChannel(5, ALL_PERMS), Guild(), ["Embed Links"])
    assert "**Embed Links**" in text and "View Channel" not in text
    assert "**arma-workshop-watcher** role" in text and "<#5>" in text


class FakeRole:
    def __init__(self, name, mentionable):
        self.name = name
        self.mentionable = mentionable


class FakeMember:
    def __init__(self, perms):
        self.guild_permissions = perms


class RoleGuild:
    def __init__(self, roles, perms):
        self.roles = roles
        self.me = FakeMember(perms)

    def get_role(self, role_id):
        return self.roles.get(role_id)


def test_unpingable_roles():
    roles = {1: FakeRole("Modders", False), 2: FakeRole("Open", True)}
    guild = RoleGuild(roles, discord.Permissions.none())
    assert unpingable_roles(guild, None) == []
    assert unpingable_roles(guild, "<@&1> <@&2> <@&1> <@&3> hi") == ["Modders"]
    # A channel's overrides decide, not the server-wide permission.
    channel = FakeChannel(5, discord.Permissions(mention_everyone=True))
    assert unpingable_roles(guild, "<@&1>", channel) == []
    assert unpingable_roles(RoleGuild(roles, discord.Permissions(mention_everyone=True)), "<@&1>") == []


def test_message_is_stored_and_migrated(tmp_path):
    async def scenario():
        import aiosqlite

        path = tmp_path / "db.sqlite"
        async with aiosqlite.connect(path) as db:  # database from before the message existed
            await db.executescript(
                "CREATE TABLE guilds (guild_id INTEGER PRIMARY KEY, channel_id INTEGER);"
                "INSERT INTO guilds VALUES (10, 99);"
            )
        store = await Store.open(path)
        assert await store.get_message(10) is None
        await store.set_message(10, "<@&1> new update")
        await store.set_message(11, "only a message")
        assert await store.get_message(10) == "<@&1> new update"
        assert await store.get_channel(10) == 99
        assert await store.get_channel(11) is None
        await store.set_message(10, None)
        assert await store.get_message(10) is None
        await store.close()

    asyncio.run(scenario())


def test_ping_hint_stays_short_with_many_long_role_names():
    roles = [f"{i:02d}" + "x" * 98 for i in range(22)]  # as many as fit in a 500-character message
    hint = ping_hint(roles)
    assert "and 17 more" in hint and roles[4] in hint and roles[5] not in hint
    assert len(hint) + 500 + 60 < 2000  # with the echoed message, the reply fits one Discord message
