<p align="center">
  <img src="assets/logo.png" alt="Arma Workshop Watcher logo">
</p>

# arma-workshop-watch

[![Build](https://github.com/Andx667/arma-workshop-watch/actions/workflows/build.yml/badge.svg)](https://github.com/Andx667/arma-workshop-watch/actions/workflows/build.yml)
[![Docker image](https://img.shields.io/badge/ghcr.io-andx667%2Farma--workshop--watcher-blue?logo=docker&logoColor=white)](https://github.com/Andx667/arma-workshop-watch/pkgs/container/arma-workshop-watcher)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white)
[![discord.py](https://img.shields.io/badge/discord.py-2.x-5865F2?logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
![Last commit](https://img.shields.io/github/last-commit/Andx667/arma-workshop-watch)

A Discord bot that posts a message when a watched Steam Workshop item is updated. Built for Arma 3 mods, but it works for any game's Workshop.

Each notification has the mod title, thumbnail, update time, a link, the mod's size (and how much it changed since the last update), and the newest changelog entry when Steam's changelog page can be read.

Follow this Link https://discord.com/oauth2/authorize?client_id=1565850384658993203 to install the bot on your server directly.

## Commands

All commands need the *Manage Server* permission by default (adjustable in Server Settings → Integrations).

| Command | What it does |
| --- | --- |
| `/watch channel <#channel>` | Where updates are posted (one channel per server) |
| `/watch import <file>` | Attach an Arma 3 Launcher preset export (`.html`) and watch every Steam Workshop mod in it. Local mods are skipped. Update notifications then name the preset(s) the mod came from. Required items missing from the preset are added too, unless `dependencies:False` |
| `/watch add <link or id>` | Start watching a mod. The current state is the baseline, so no message is sent for the mod's existing version. Its required items (dependencies) are watched too, unless `dependencies:False` |
| `/watch deps` | Re-check the required items of every watched mod and watch any that are missing |
| `/watch remove <mod>` | Stop watching (autocompletes) |
| `/watch list` | Show watched mods |
| `/watch message [text]` | Text posted above every update notification, e.g. `@Modders` to ping a role. Run without text to remove it |
| `/watch status` | Check that the bot is working: last and next check, whether Steam is answering, whether the notification channel still exists and has the needed permissions, and which mods are removed or hidden on Steam |

If a mod is removed or hidden on Steam, the bot posts one warning and keeps watching.

Dependencies are the *Required items* of each mod, followed recursively. With `STEAM_API_KEY` set they come from the Steam API, many mods per request; the bot tests the key at startup and logs whether it works. Without a key, or if Steam rejects it, they are read from each mod's Workshop page. Steam blocks bots that load many pages quickly, so pages are read one at a time, about 2 seconds apart: checking a large preset takes a few minutes. If Steam still refuses, the bot stops loading pages for 15 minutes and `/watch deps` says when to try again; changelogs are left out of notifications during that time. When a watched mod is updated and now requires a mod that isn't watched yet, the bot starts watching it and says so in the channel. Update notifications for a dependency name the mods that require it.

## How it works

Every `POLL_INTERVAL_MINUTES` the bot asks the public Steam `GetPublishedFileDetails` endpoint (no API key) about all watched mods in one request and compares `time_updated`. The changelog text is scraped from the Workshop changelog page. That part is best effort: if Steam changes the page, notifications still go out, just without the note.

If Steam doesn't answer, the bot retries with a growing interval (doubling up to 60 minutes) and goes back to normal as soon as Steam responds. After an hour of failures it posts one notice in each notification channel, and another when Steam is back.

State lives in SQLite at `$DATA_DIR/bot.db`.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `DISCORD_TOKEN` | required | Bot token |
| `POLL_INTERVAL_MINUTES` | `10` | |
| `DATA_DIR` | `/data` | Must be persistent |
| `LOG_LEVEL` | `INFO` | |
| `STEAM_API_KEY` | not set | Optional [Steam Web API key](https://steamcommunity.com/dev/apikey). Required items are then read from the Steam API instead of Workshop pages, many mods per request |

## Discord setup

1. Create an application at the [Developer Portal](https://discord.com/developers/applications), add a bot, copy its token.
2. No privileged intents are needed.
3. Invite with scopes `bot` and `applications.commands`, and the permissions View Channel, Send Messages, Embed Links. If a channel overrides these, `/watch channel` says which ones are missing and where to allow them.
   To ping a role with `/watch message`, either turn on *Allow anyone to @mention this role* for it, or also give the bot *Mention @everyone, @here, and All Roles*. The bot never pings `@everyone` or `@here`.
4. Optional: put a link to this repository in the application's *Description* (General Information); Discord shows it on the bot's profile.

## Deploy on CapRover

CI publishes `ghcr.io/andx667/arma-workshop-watcher:latest` on every push to `main`.

1. After the first CI run, open the package on GitHub (Packages → arma-workshop-watcher → Package settings) and set the visibility to **public**, or add GHCR credentials under CapRover → Cluster → Docker Registry.
2. In CapRover create an app. Don't enable HTTP; the bot has no web interface.
3. App Configs: add the `DISCORD_TOKEN` environment variable. Add a **persistent directory** with path in app `/data`. Keep the instance count at 1.
4. Deployment tab → *Deploy via ImageName*: `ghcr.io/andx667/arma-workshop-watcher:latest`.
5. Optional auto-redeploy: in the app's Deployment tab enable *Method 3: Deploy via webhook*, copy the URL, and store it as the repository secret `CAPROVER_WEBHOOK_URL`. CI then redeploys after each successful image build. For this to pull a new image, deploy once with the image name first.

## Local development

```
pip install -e ".[dev]"
pytest
DISCORD_TOKEN=... DATA_DIR=./data python -m bot
```

Or `cp .env.example .env` and `docker compose up --build`.

## License

[MIT](LICENSE)
