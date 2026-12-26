---
title: Configuration reference
description: Every Cinebarn environment variable, the SOURCE_DIRECTORIES format for the watcher, and which settings live in the admin UI instead.
---

# Configuration

Cinebarn reads environment variables at start-up. `./setup.sh` writes a `.env` file with `JWT_SECRET`, `INITIAL_ADMIN_USER`, `INITIAL_ADMIN_PASSWORD` and `WEB_PORT`. Add other settings from [`.env.example`](https://github.com/ohallord/cinebarn/blob/main/.env.example). The source of truth is `media_manager/config.py`.

Only `INITIAL_ADMIN_PASSWORD` is needed for a working local instance. Everything else has a default.

## Core settings

| Variable | Default | Purpose |
| --- | --- | --- |
| `WEB_HOST` / `WEB_PORT` | `0.0.0.0` / `8088` | Bind address and port |
| `JWT_SECRET` | random, saved next to the database | Signs session tokens. Set it explicitly for several replicas or Helm installs |
| `INITIAL_ADMIN_USER` | `admin` | Bootstrap admin name |
| `INITIAL_ADMIN_PASSWORD` | none | One-time admin password. Unset means no admin is created |
| `MEDIA_DIRECTORIES` | example paths | Comma-separated folders to scan and search |
| `SOURCE_DIRECTORIES` | example paths | JSON array for the watcher, see below |
| `COOKIE_SECURE` | `auto` | `auto` marks the cookie `Secure` over HTTPS; `true` and `false` force it |
| `JWT_EXPIRATION_HOURS` | `720` | Session lifetime |
| `PLAYBACK_SYNC_INTERVAL_HOURS` | `6` | How often play counts sync |

## Database

SQLite is the default (`DB_PATH`). To use Postgres, set `USE_POSTGRES=true` and `POSTGRES_URI` to an async SQLAlchemy URI. SQLite is a single-writer file, so it supports one portal replica; the Helm chart refuses `replicaCount` above 1 unless `env.USE_POSTGRES` is `"true"`.

### Several portal replicas (Postgres only)

With Postgres you can run more than one portal replica. Set `JWT_SECRET` explicitly (every replica must share it: it signs sessions and keys the stored 2FA codes) and point all replicas at the same `POSTGRES_URI`.

- Background jobs (weekly metadata sync, playback sync, H.265 housekeeping, request emails, log retention) run on one replica at a time. Each job takes a Postgres advisory lock; if that replica stops, another takes over within about five minutes (or at the job's next tick).
- 2FA and password-reset codes are stored in the database, so a code issued by one replica verifies on any other.
- Live log streaming (**Admin > Logs**) shows the replica your browser is connected to. Everything is still written to the shared log table.
- The probe backfill runs on one replica at a time. Its progress display belongs to the replica that started it.
- Caches of TMDb, artwork and library lookups are per replica and only affect speed.
- Replicas that start together take turns creating or upgrading the database schema.
- The portal keeps one dedicated session-level connection per background job. Use a **direct** `POSTGRES_URI` or PgBouncer in **session** mode; transaction-mode PgBouncer is not supported (it would hand the lock to a different backend). The lock connection sets TCP keepalives on the server, so a replica that vanishes without closing its socket frees its lock in about a minute.
- Flood limits in front of forgot-password, verify-2fa and reset-password (HTTP 429 with `Retry-After`) are kept per replica, so with N replicas the ceiling is N times higher. The hard limits (5 guesses per code, 5 codes per user per 10 minutes) are in the database and shared.
- `kubectl scale` bypasses the chart's render-time check. Never scale a SQLite install above one replica: nothing detects a second instance at runtime.
- The chart's config PVC is `ReadWriteOnce`, so a second replica scheduled on another node stays `Pending` unless you use a `ReadWriteMany` storage class or set `configPersistence.enabled=false`.
- The config volume is mounted by every replica, so with more than one replica use a `ReadWriteMany` volume or turn off `configPersistence`.

## Watcher folders

```bash
export SOURCE_DIRECTORIES='[
  {"from_dir": "/downloads/movies", "to_dir": "/mnt/Movies", "type": "movie"},
  {"from_dir": "/downloads/tv", "to_dir": "/mnt/TvShows", "type": "tv"}
]'
```

The defaults are examples. Set this for your layout or the watcher logs a warning and does nothing.

The watcher systemd service does not read `.env`. Put `SOURCE_DIRECTORIES` in `/etc/media-manager/watcher.env` instead, on one line: see [watcher settings](INSTALL.md#watcher-settings).

## Switchable modules

Four modules are optional: `transcode` (H.265 migration), `cleanup` (cleanup wizard, duplicates, empty-file redownload), `playback` (Plex/Emby/Jellyfin play-count sync) and `downloads` (download queue, SABnzbd and Syncthing views, and the download-stack alerts). Everything is on by default. Library, search, requests, users, calendar, trending, disk space, SMTP, logs and metadata sync are core and cannot be turned off.

| Variable | Default | Purpose |
| --- | --- | --- |
| `MM_DISABLED_FEATURES` | empty | Comma-separated module keys to force off, for example `transcode,cleanup`. Wins over the admin toggle; the toggle shows as locked. Needs a restart. Unknown names are ignored with a warning |

Admins can also switch modules under **Admin → Modules**. That takes effect at once, with no restart. A switched-off module's API answers 404, its page and menu entries disappear, and its background loop skips its work on the next tick.

Soft dependencies: cleanup suggestions use play counts when `playback` is on and keep working without them. Nothing is turned on automatically.

## Settings that live in the admin UI

Radarr, Sonarr, SABnzbd, Syncthing, TMDb, Fanart.tv, SMTP, and Plex, Emby and Jellyfin are stored in the database under **Admin → Setup**, not in environment variables. API keys, tokens and the SMTP password are stored encrypted with a key derived from `JWT_SECRET`. If `JWT_SECRET` is lost or changed, those integrations stop until you put the old value back or enter the keys again under **Admin → Setup**. Keep it in a safe place, apart from database backups. See [connecting services](admin-guide/connecting-services.md).

The full table, including the watcher heartbeat token and the transcoder variables, is in [Installation](INSTALL.md#configuration-reference).

## H.265 worker encoder

Set in the worker's env file (`transcoder.env`), not the portal.

| Variable | Default | Purpose |
| --- | --- | --- |
| `TRANSCODE_ENCODER` | `auto` | `auto` (NVENC on any host with an NVIDIA GPU, waiting if it is busy or broken and never downgrading; on hosts without NVIDIA, the first working of QSV, VAAPI), `nvenc`, `qsv`, `vaapi` or `software` (x265, very slow, never chosen by `auto`). The old values `hevc_nvenc` and `libx265` still work. A named encoder that fails its test encode makes the worker wait and report why |
| `TRANSCODE_SOFTWARE_THREADS` | half the cores | x265 thread cap, used only when `TRANSCODE_ENCODER=software` |
| `TRANSCODE_VAAPI_DEVICE` | `/dev/dri/renderD128` | Render node used by the VAAPI encoder |

Setup per hardware is in [Installation](INSTALL.md#h265-transcode-worker-host-gpu). QSV and VAAPI have been tested only against a fake ffmpeg.
