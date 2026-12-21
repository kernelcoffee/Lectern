# Lectern

[![CI](https://github.com/kernelcoffee/Lectern/actions/workflows/ci.yml/badge.svg)](https://github.com/kernelcoffee/Lectern/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/tag/kernelcoffee/Lectern?label=release&color=2ea44f)](https://github.com/kernelcoffee/Lectern/tags)
[![GHCR](https://img.shields.io/badge/ghcr.io-kernelcoffee%2Flectern-1f6feb?logo=docker&logoColor=white)](https://github.com/kernelcoffee/Lectern/pkgs/container/lectern)
![Python](https://img.shields.io/badge/python-3.14-3776ab?logo=python&logoColor=white)
![React](https://img.shields.io/badge/react-19-58c4dc?logo=react&logoColor=white)
[![Built with Claude](https://img.shields.io/badge/built%20with-Claude-D97757?logo=claude&logoColor=white)](https://claude.com/claude-code)
[![License: MIT](https://img.shields.io/badge/license-MIT-8b949e)](LICENSE)

Lectern is a simple-to-install, self-hosted **web app for creating and managing modded Minecraft servers**.
Your servers run in the background on your own hardware; everything — process control, live console, mods, backups, schedules, even a Velocity proxy in front of your instances — is managed from the browser. No accounts, no heavy auth: built for a trusted LAN.

Choose a server and Lectern takes care of everything else — it downloads what that version
needs (including the right Java) and runs it for you.

![Dashboard — servers, players, and the recent-events feed](docs/screenshots/dashboard.png)

| Live console | Resource metrics |
|---|---|
| ![Live console](docs/screenshots/console.png) | ![CPU / memory / player history](docs/screenshots/metrics.png) |

| Modrinth mods | Player registry |
|---|---|
| ![Installed mods from Modrinth](docs/screenshots/mods.png) | ![Player cards with self-rendered avatars](docs/screenshots/players.png) |

## Features

- **Servers** — Vanilla, **Fabric**, **Quilt**, **NeoForge** and **Forge**, with a live
  console, status that updates instantly everywhere, stats, an online player roster (live
  through Mojang's Server Management Protocol on 1.21.9+, console parsing otherwise), and easy
  settings editing (on 1.21.9+ the MOTD, difficulty, player limit, view distance, whitelist
  switches and default gamemode apply without a restart).
- **Proxy** — put your servers behind **one address** with a **Velocity** proxy: players
  connect once and hop between servers. Pick the servers to put behind it — Lectern does
  all the wiring for you.
- **Mods & packs** — search and install mods from **Modrinth** (dependencies come along
  automatically, updates are one click), add **Vanilla Tweaks** packs, or import a whole
  modpack (`.mrpack`).
- **Version changes** — move a server to a new Minecraft version. Compatible mods get
  updated, the rest are safely disabled — and you see what will happen before you commit.
- **Worlds** — start a new server from an existing world: upload a zip or paste a link.
- **Backups** — create, restore, download, or upload one back (e.g. after editing it offline);
  old ones are cleaned up automatically.
- **Scheduling** — nightly restarts, daily backups, timed commands — set up in plain
  words, no cron knowledge needed.
- **Event timeline** — what happened while you were away: crashes, restarts, backup results,
  player joins and leaves, changes made in Lectern and console commands, in a Timeline tab per
  server you can filter, so a 3 a.m. incident is still visible in the morning.
- **File manager** — browse, edit, upload and unzip server files right in the browser.
- **Settings** — app-level limits and defaults, editable from the UI.

Modrinth is the only content source, on purpose: see [why no CurseForge](docs/explanation/functional-spec.md#why-no-curseforge).
Paper and Bedrock support may come later.

## Quick start

Requires Docker (or Podman) with the Compose plugin. In a clone of this repository, or a folder holding
its [`docker-compose.yml`](docker-compose.yml):

```bash
docker compose up -d
```

Then open **http://localhost:8000** (or `http://<host-ip>:8000` on your LAN). Minecraft clients
connect on **25565**. All state (database, downloaded JREs, caches, backups, server files) lives in the
`lectern_data` volume.

New to this? [Your first modded server](docs/tutorials/first-modded-server.md) takes you from here to a
running server with a mod.

> **Lectern is built for a trusted LAN: there is no user auth.** Don't expose it directly to the internet;
> put it behind a VPN or a [reverse proxy with access control](docs/how-to/reverse-proxy.md).

## Documentation

| You want to | Read |
|---|---|
| learn Lectern by using it | [Tutorials](docs/tutorials/README.md) |
| get something done: upgrade, back up, use a reverse proxy, develop | [How-to guides](docs/how-to/README.md) |
| look up a setting, an endpoint, a file | [Reference](docs/reference/README.md) |
| understand the scope, the design and the reasons | [Explanation](docs/explanation/README.md) |

## Tech stack

- **Backend:** Python + FastAPI (async, WebSockets), SQLModel/SQLite, APScheduler, httpx.
- **Frontend:** React + TypeScript (Vite), Tailwind.

## License

[MIT](LICENSE)
