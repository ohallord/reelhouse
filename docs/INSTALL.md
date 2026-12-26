---
description: Install Cinebarn with Docker, Helm on Kubernetes, or systemd, including the file watcher and the GPU H.265 transcode worker.
---

# Installation Guide

This covers every way to run Cinebarn: a quick local/bare-metal setup,
Docker, and Kubernetes (via the bundled Helm chart), plus how the CLI, config,
and integrations fit together.

## Portal only (the minimum)

The portal is the only required piece: library inventory, search, requests and approvals, users, calendar and trending. It needs Python (or Docker, or the Helm chart), ffmpeg for `ffprobe`, and a database file. Install it with [Quick install](#quick-install-bare-metal), set `INITIAL_ADMIN_PASSWORD` and `MEDIA_DIRECTORIES`, and sign in.

To run lean, switch off the optional modules you do not need with `MM_DISABLED_FEATURES=transcode,cleanup,playback,downloads` or under Admin, Modules (see [configuration](configuration.md#switchable-modules)). Their routes, pages and background loops stop.

Optional components, each added only if you want it:

- **Watcher, mover and FileBot**: moves finished downloads into the library with a verified copy and renames with FileBot. See [Running as background services](#running-as-background-services-systemd).
- **H.265 worker** (GPU host: NVIDIA, Intel or AMD): converts H.264 to HEVC. See [H.265 transcode worker](#h265-transcode-worker-host-gpu). The portal's `transcode` module must stay on to use it.

The Helm chart deploys the portal only. The watcher and worker are host services.

## Contents
- [Portal only](#portal-only-the-minimum)
- [Prerequisites](#prerequisites)
- [Quick install (bare metal)](#quick-install-bare-metal)
- [Configuration reference](#configuration-reference)
- [Running as background services (systemd)](#running-as-background-services-systemd)
- [Docker](#docker)
- [Kubernetes (Helm)](#kubernetes-helm)
- [First login & configuring integrations](#first-login--configuring-integrations)
- [Configuring Plex/Emby/Jellyfin playback tracking](#configuring-plexembyjellyfin-playback-tracking)
- [Updating](#updating)
- [Uninstalling](#uninstalling)
- [Troubleshooting](#troubleshooting)
- [H.265 transcode worker](#h265-transcode-worker-host-gpu)
- [Fixing library ownership](#fixing-library-ownership-root-owned-files)

## Prerequisites

- **Python 3.11+** (the container image uses 3.15)
- **ffmpeg** (provides `ffprobe`, used to read media file technical metadata)
- **git**
- Optional: **[FileBot](https://www.filebot.net/)** if you want the watcher to
  auto-rename/organize files after moving them (`FILEBOT_SCRIPTS_PATH`); the
  watcher still works without it, it just won't run the FileBot AMC step.
  AMC files each arrival under its library root as `Show/Season 1/1x05 - Title.ext`
  and `Movie/Movie (Year).ext` (`series_format()` / `MOVIE_FORMAT` in
  `media_manager/filebot.py`), so no separate scheduled `filebot -rename` pass is
  needed to tidy new downloads. For Sonarr-named episodes (`Show - 1x05 - Title`)
  AMC is given `--q "<Show>"` and files under that exact folder, so ambiguous
  names (two "Tracker" series) still resolve in strict mode; other names fall
  back to FileBot's own name, reusing an existing `Show (Year)` folder. If AMC
  can't identify a Sonarr-named episode, the watcher files it from the name
  (`file_sonarr_episode`) unless that episode number is already in the season
  folder. Anything else unidentified stays loose in the library root, invisible
  to Plex.
- For the Kubernetes path: a working cluster, `kubectl`, and `helm`.
- For Docker: `docker`.

Debian/Ubuntu system packages:
```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv ffmpeg git
```

## Quick install (bare metal)

```bash
git clone <this-repo-url> cinebarn
cd cinebarn
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Or just run `./setup.sh`, which does the above (plus the systemd service
install below) interactively - see
[Running as background services](#running-as-background-services-systemd).

Start the web portal:
```bash
python3 main.py serve --host 0.0.0.0 --port 8088
```

Open `http://localhost:8088`. If no users exist yet, the first login as
`INITIAL_ADMIN_USER` with the password in `INITIAL_ADMIN_PASSWORD` creates the
admin account, and the app then asks you to change that password.
`INITIAL_ADMIN_PASSWORD` has no default: if it is unset, no admin is created
and every login fails. `./setup.sh` generates one and writes it to `.env`.

## Configuration reference

Everything is configured via environment variables (see
`media_manager/config.py` for the source of truth). None are required to get
a working local instance except `INITIAL_ADMIN_PASSWORD` (see above). The
rest runs on defaults: SQLite database, no external integrations configured.

| Variable | Default | Purpose |
|---|---|---|
| `WEB_HOST` | `0.0.0.0` | Web server bind address |
| `WEB_PORT` | `8088` | Web server port |
| `DB_PATH` | `media_manager/media.db` | SQLite file path (used unless `USE_POSTGRES=true`) |
| `USE_POSTGRES` | `false` | Set `true` to use Postgres instead of SQLite |
| `POSTGRES_URI` | none | Async SQLAlchemy URI. Required when `USE_POSTGRES=true` (startup fails without it), no default |
| `SYNC_POSTGRES_URI` | derived from `POSTGRES_URI` | Sync driver URI (for CLI commands); auto-derived, rarely needs setting directly |
| `JWT_SECRET` | random, persisted to `JWT_SECRET_FILE` | Signs session tokens. Set it explicitly for multi-replica or Helm deploys. If unset (or set to the old public default `dev-secret-key-change-in-production`), a random key is generated and saved with mode 0600; if that file can't be written, an in-memory key is used and every restart logs everyone out. **Keep it constant**: authenticator-app (TOTP) secrets and recovery codes are encrypted/hashed under it, so authenticator apps cannot be enabled while the in-memory fallback is in use, and rotating or losing `JWT_SECRET` locks every authenticator user out until you run `python3 main.py totp-reset <username> --yes` for each of them (omit `--yes` for a dry run). Integration API keys, tokens and the SMTP password are encrypted under it too: after rotating or losing it, enter them again under Admin → Setup |
| `JWT_SECRET_FILE` | `.jwt_secret` next to `DB_PATH` | Where the generated `JWT_SECRET` is kept |
| `COOKIE_SECURE` | `auto` | `auto` marks the session cookie `Secure` when the request came over HTTPS (or `X-Forwarded-Proto: https` from the ingress); `true` / `false` force it |
| `WATCHER_HEARTBEAT_TOKEN` | none | Shared secret for the host watcher's HTTP heartbeat. Set the same value on the web app and the watcher; unset, the web app rejects heartbeats (503) and the watcher skips them |
| `JWT_EXPIRATION_HOURS` | `720` | Session token lifetime |
| `LOG_RETENTION_DAYS` | `90` | Daily sweep deletes `app_log_events` older than this (`0` = off). `[MEDIA_REQUEST]` rows are never deleted |
| `LOG_RETENTION_DRY_RUN` | `true` | While `true` the sweep only logs how many rows it would delete. Set `false` to delete |
| `WATCHER_HEARTBEAT_URL` | `http://127.0.0.1:18088/api/v1/watcher/heartbeat` | Watcher only: where the heartbeat is sent (comma-separated for several). 18088 is a Kubernetes NodePort; for a portal on the default port use 8088 |
| `WATCHER_HEARTBEAT_HTTP` | `1` | Watcher only: `0` turns the HTTP heartbeat off |
| `WATCHER_HEARTBEAT_TLS_VERIFY` | `true` | Watcher only: verifies the portal's certificate when the URL is https; `false` turns it off (self-signed) |
| `UID` / `GID` | `1000` / `1000` | Watcher only: owner given to files the mover places in the library |
| `MM_DISABLED_FEATURES` | empty | Comma-separated optional modules to force off (`transcode,cleanup,playback,downloads`) |
| `INITIAL_ADMIN_USER` | `admin` | Bootstrap admin username (created on first login attempt if no users exist) |
| `INITIAL_ADMIN_PASSWORD` | none (required) | One-time bootstrap admin password; unset means no admin is created. Changed on first login |
| `MEDIA_DIRECTORIES` | example paths in `config.py` | Comma-separated list of directories to scan/search (e.g. `/media/Movies,/media/TvShows`) |
| `SOURCE_DIRECTORIES` | example paths in `config.py` | JSON array of `{"from_dir","to_dir","type"}` objects for the watcher - see below |
| `FILEBOT_SCRIPTS_PATH` | `~/filebot_scripts` | Path to FileBot AMC scripts, if installed |
| `PLAYBACK_SYNC_INTERVAL_HOURS` | `6` | How often the Plex/Emby/Jellyfin playback sync runs in the background |

**`SOURCE_DIRECTORIES` example** (what the automated watcher monitors and
where it moves completed downloads to):
```bash
export SOURCE_DIRECTORIES='[
  {"from_dir": "/downloads/movies", "to_dir": "/mnt/Movies", "type": "movie"},
  {"from_dir": "/downloads/tv", "to_dir": "/mnt/TvShows", "type": "tv"}
]'
```
The defaults in `config.py` are examples - **set this for your setup**,
or the watcher will log
warnings that those directories don't exist and do nothing.

The watcher service does not read `.env` or your shell; see [watcher settings](#watcher-settings).

Radarr, Sonarr, SABnzbd, TMDb, Fanart.tv, and SMTP are **not** configured via
environment variables - see
[First login & configuring integrations](#first-login--configuring-integrations).

## Running as background services (systemd)

There are three long-running pieces:
- **Web portal** (`main.py serve`) - the UI/API.
- **Watcher** (`main.py watch`) - monitors `SOURCE_DIRECTORIES` and moves
  completed downloads into your library. Only relevant if you use it for
  that; skip it if you just want the web portal (inventory browsing,
  duplicate detection, Radarr/Sonarr/SABnzbd dashboards, etc.).
- **H.265 transcoder** (`main.py transcode-worker`) - host GPU encode
  worker (NVIDIA; Intel/AMD untested on real hardware). It talks to the portal
  over HTTP and does not open the database.
  See [H.265 transcode worker](#h265-transcode-worker-host-gpu).

Install the watcher as a systemd service:
```bash
./install.sh
```
This detects the current user/directory and creates
`media-manager-watcher.service`, enabled and started. The unit POSTs a
heartbeat to `http://127.0.0.1:18088/api/v1/watcher/heartbeat` (a NodePort
to the portal running in Kubernetes) so Admin/Logs can show liveness. Override with
`WATCHER_HEARTBEAT_URL` if the portal is elsewhere. The heartbeat token lives in
`/etc/media-manager/watcher.env` (mode 0600): the script reuses an existing file,
otherwise takes `WATCHER_HEARTBEAT_TOKEN` from your shell or generates one. Give the
web app the same value (Helm: `secrets.WATCHER_HEARTBEAT_TOKEN`). Manage it with the
usual `sudo systemctl {start,stop,status} media-manager-watcher` /
`tail -f media_manager.log`. Remove it with `./uninstall.sh`.

### Watcher settings

The watcher opens the database itself, and the service loads settings only from
`/etc/media-manager/watcher.env`. It does not read the checkout's `.env`. Add
what you set for the portal to that file (`sudo` to edit), one `NAME=value` per
line, then `sudo systemctl restart media-manager-watcher`:

```
SOURCE_DIRECTORIES='[{"from_dir":"/downloads/movies","to_dir":"/mnt/Movies","type":"movie"}]'
MEDIA_DIRECTORIES=/mnt/Movies,/mnt/TvShows
WATCHER_HEARTBEAT_URL=http://127.0.0.1:8088/api/v1/watcher/heartbeat
```

Keep the single quotes and keep the JSON on one line. A clone install serving on
8088 **must** set `WATCHER_HEARTBEAT_URL` as above, because the unit defaults to
18088 (values in `watcher.env` override the unit). Also copy `DB_PATH`,
`USE_POSTGRES`, `POSTGRES_URI` or `FILEBOT_SCRIPTS_PATH` if you changed them.

By default the watcher uses the checkout's `media_manager/media.db`. If the web app
runs elsewhere (container, cluster) and should share the watcher's data, run
`MM_DB_PATH=/absolute/path/to/media.db ./install.sh` with the same file the web app
uses (its `DB_PATH`); the script writes `Environment=DB_PATH=...` into the unit. The
file must be on local storage (SQLite WAL does not work over NFS) and writable by the
service user. Re-running `install.sh` without `MM_DB_PATH` goes back to the default.

There's no bundled systemd unit for the web portal since most people run it
via Docker/Kubernetes (below) - but the pattern is identical if you want one:
```ini
[Unit]
Description=Cinebarn Web Portal
After=network.target

[Service]
Type=simple
User=youruser
WorkingDirectory=/path/to/media-manager
ExecStart=/path/to/media-manager/.venv/bin/python3 main.py serve --host 0.0.0.0 --port 8088
Restart=always
RestartSec=10
EnvironmentFile=-/path/to/media-manager/.env

[Install]
WantedBy=multi-user.target
```

## Docker

```bash
docker build -t media-manager:latest .
docker run -d --name media-manager \
  -p 8088:8088 \
  -e JWT_SECRET="$(openssl rand -hex 32)" \
  -e INITIAL_ADMIN_PASSWORD="a-real-password" \
  -v media-manager-config:/config \
  -e DB_PATH=/config/media.db \
  -v /path/to/your/movies:/mnt/Movies \
  -v /path/to/your/tv:/mnt/TvShows \
  -e MEDIA_DIRECTORIES="/mnt/Movies,/mnt/TvShows" \
  media-manager:latest
```

The container runs as UID 1000, so the mounted library folders must be readable,
and writable if the portal should change files, by that user. If you created the
`media-manager-config` volume with an image built before `/config` was part of
it, the volume is owned by root; fix it once:

```bash
docker run --rm -u 0 -v media-manager-config:/config media-manager:latest chown -R 1000:1000 /config
```

The watcher (`main.py watch`) isn't started by the container's default
command (only `serve` is) - run a second container with the same image and
`command: ["python3", "main.py", "watch"]` (and the same volumes/env) if you
want automated file moving too.

## Kubernetes (Helm)

This repo's `k8s/helm/` chart is a **standalone/generic** install path.


For a generic install from this repo:

```bash
helm install media-manager k8s/helm \
  --set-string secrets.JWT_SECRET="$(openssl rand -hex 32)" \
  --set-string secrets.INITIAL_ADMIN_PASSWORD="$(openssl rand -base64 18)"
```

Key values to review in `k8s/helm/values.yaml` before installing (or override
with `--set`):
- `image.repository` / `image.tag` - where your built image lives (a local
  tag, or a registry path)
- `env.USE_POSTGRES` / `secrets.POSTGRES_URI` - only needed if you want
  Postgres instead of the default SQLite-on-a-PVC
- `replicaCount` - keep `1` (default). More than one is only allowed with
  `env.USE_POSTGRES: "true"`; the chart fails to render otherwise. Set
  `secrets.JWT_SECRET` explicitly, and use a `ReadWriteMany` config volume or set
  `configPersistence.enabled: false` (see docs/configuration.md)
- `mediaPersistence.mounts` - your actual media library PVCs; disabled by
  default (empty), since these are specific to your storage setup
- `ingress.enabled` - off by default; turn on and set `ingress.host` (and
  `ingress.tls.enabled` + a cert-manager annotation, or your own TLS secret)
  if you want external HTTPS access

The chart always provisions and mounts a `configPersistence` PVC at
`/config` for the SQLite database - disable it (`configPersistence.enabled:
false`) only if you're using Postgres and don't need any other persistent
app state.

Verify:
```bash
kubectl get pods -l app=media-manager
kubectl port-forward svc/media-manager 8088:8088
```

## First login & configuring integrations

1. Log in with the bootstrap admin credentials (`INITIAL_ADMIN_USER` /
   `INITIAL_ADMIN_PASSWORD`). The app then asks you to change the password.
   Later changes are under **Account** (in the menu next to your name, or under
   More on a phone).
2. Go to **Admin → Setup** and open a service row to connect external
   services. They are stored in the database, not via environment
   variables:
   - **Radarr** / **Sonarr**: API URL + API key (found in each app's
     Settings → General)
   - **SABnzbd**: API URL + API key (Settings → General in SABnzbd)
   - **TMDb**: a free API key from
     [themoviedb.org/settings/api](https://www.themoviedb.org/settings/api)
     - powers posters, metadata, Coming Soon, Trending, Calendar enrichment, and title detail
   - **Syncthing**: API URL + API key — folder sync status on Downloads
   - **Fanart.tv**: a free API key from
     [fanart.tv](https://fanart.tv/get-an-api-key/) - supplemental artwork
   - **Email (SMTP)**: for 2FA codes, password-recovery emails, and H.265 migration summaries
3. Go to **Admin → Paths** to add the directories the scanner should walk.
4. Go to **Admin → Users** to create real accounts for anyone else who needs
   access, and to see last-login times / force password resets.

Every integration is optional - the app degrades gracefully (e.g. no
Radarr/Sonarr configured just means those dashboard sections show a "not
configured" message instead of data).

## Configuring Plex/Emby/Jellyfin playback tracking

A background service pulls per-movie/per-episode play counts and
last-played timestamps from any combination of Plex, Emby, and Jellyfin,
matches them to your inventory, and shows them on Inventory cards, the
title detail modal, and **Admin → Playback**. The Library Cleanup wizard
uses the same data to suggest unwatched titles. Like Radarr/Sonarr, these
sources are stored in the database rather than environment variables.

Open **Admin → Setup → Media servers**, expand Plex, Emby, or Jellyfin, enter
the server URL and token, and click **Test**, then **Save**. **Sync now** runs
a sync immediately.

To script it instead, use the API as an already logged-in admin (reusing
your session cookie or bearer token):

```bash
# Plex: api_key is a Plex token (Settings > Account, or see
# https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/)
curl -X PUT http://localhost:8088/api/v1/playback/config/plex \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"api_url": "http://plex:32400", "api_key": "YOUR_PLEX_TOKEN"}'

# Emby / Jellyfin: api_key is an API key generated under
# Dashboard > Advanced > API Keys
curl -X PUT http://localhost:8088/api/v1/playback/config/jellyfin \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"api_url": "http://jellyfin:8096", "api_key": "YOUR_API_KEY"}'
```

If the media server sees your library under a different mount path than
this app does (e.g. a container sees `/data/Movies` while this app scanned
`/mnt/Movies`), add a path mapping so the sync can still match files by path: one
`/data => /mnt` line in the form's **Path mappings** box, or
`"path_mappings": [{"source_prefix": "/data", "local_prefix": "/mnt"}]` in the
API request body.

Trigger a sync immediately with `POST /api/v1/playback/sync` (admin) or
`python3 main.py sync-playback`, instead of waiting for the scheduled
interval (`PLAYBACK_SYNC_INTERVAL_HOURS`, default 6). A command run
outside the web app (`sync-playback`, `sync-metadata`, `redownload-empty`) needs
the web app's `JWT_SECRET` and database to read the saved keys. Read the data back via
`GET /api/v1/playback/items` (per movie/episode) and `GET
/api/v1/playback/series` (per TV series rollup).

## Updating

**Bare metal:**
```bash
git pull
pip install -r requirements.txt
sudo systemctl restart media-manager-watcher      # if installed
sudo systemctl restart media-manager-transcoder   # if installed
# restart your `serve` process
```

**Docker:** rebuild the image and recreate the container.

**Kubernetes:** `helm upgrade media-manager k8s/helm` after pushing/pulling a
new image tag.

Schema changes are applied automatically on startup (`init_db_schema` /
`init_db_schema_sync` in `media_manager/database.py`) - no separate migration
step needed.

## Uninstalling

```bash
./uninstall.sh   # removes the watcher and H.265 worker services, if installed
# The web portal unit from setup.sh is removed by hand:
sudo systemctl disable --now media-manager-web
sudo rm /etc/systemd/system/media-manager-web.service
```
Then just delete the directory / stop and remove the container / `helm
uninstall media-manager` as appropriate. Your database (`media.db` or your
Postgres instance) isn't touched by any of these - delete it separately if
you want a clean slate.

## Troubleshooting

For watcher issues (files not moving, permission errors), check
`media_manager.log` and the in-app Logs view first.

For anything else, check the logs:
- Bare metal watcher: `media_manager.log` in the project root, or
  `tail -f media_manager.log` if installed as a service
- Web portal: stdout, or wherever your process manager/container captures it
- The in-app **Logs** view (admin only) streams live structured log events

## H.265 transcode worker (host GPU)

The H.265 migration encodes on the host's GPU with a small stdlib-only worker,
`media-manager-transcoder.service`. It never opens a database: it claims jobs
from, and reports back to, the web app over `/api/v1/transcode/worker/*`.

1. **Shared token.** The web pod reads `TRANSCODE_WORKER_TOKEN` from the
   environment (in Kubernetes, from a Secret). The worker endpoints return
   503 until it is set - there is no default.
2. **Env file** (mode 600), default `~/.config/media-manager/transcoder.env`:

   ```
   TRANSCODE_API_URL=https://media.example.com
   TRANSCODE_WORKER_TOKEN=<same value as the Secret>
   TRANSCODE_SCRATCH_DIR=/var/tmp/mm-transcode-scratch   # local disk, NOT inside a library/download dir
   FFMPEG_BIN=/usr/bin/ffmpeg
   FFPROBE_BIN=/usr/bin/ffprobe
   TRANSCODE_GPU_INDEX=0
   TRANSCODE_TLS_VERIFY=1
   # optional: TRANSCODE_ENCODER=auto|nvenc|qsv|vaapi|software (default auto), TRANSCODE_VAAPI_DEVICE=/dev/dri/renderD128, TRANSCODE_SOFTWARE_THREADS=<n>,
   #           TRANSCODE_SAMPLE_CHECK=0, TRANSCODE_WORKER_ID=<name>
   ```
3. **Install the unit:** `sudo bash scripts/install_transcoder.sh "$PWD"`. It runs the
   worker from your clone, so `git pull` and a service restart update it. Without
   the argument it copies the code once to `~/media-manager-worker`, which
   `git pull` does not update.
4. **Check it:** `journalctl -u media-manager-transcoder -f` should show it
   heartbeating; the H.265 Migration page shows the worker as online. Nothing
   converts until an admin picks a mode (Pilot / Full) and presses Start.

**Encoder and hardware.** `TRANSCODE_ENCODER=auto` (the default) means NVENC on any host with an
NVIDIA GPU (`nvidia-smi` installed or `/dev/nvidia*` present): if NVENC is busy (for example Plex
holding the consumer session limit) or broken (driver mismatch), the worker waits and reports why. It
never leaves NVENC on its own. Only a host with no NVIDIA GPU tries QSV, then VAAPI, using the first
that passes a real 1 second test encode. To use Intel/AMD on an NVIDIA host, opt out explicitly with
`TRANSCODE_ENCODER=qsv` or `vaapi`. Software x265 is never picked by `auto` (it is very slow); set
`TRANSCODE_ENCODER=software` to use it (threads capped by `TRANSCODE_SOFTWARE_THREADS`, default half the
cores). Once chosen, the worker keeps its encoder until 3 probes of it fail in a row, then
re-evaluates (non-NVIDIA) or waits (NVIDIA); every change is logged at WARNING. The probe does not run
while the queue is paused. Naming one encoder that does not work makes the worker wait and report why,
rather than falling back. The Admin H.265
page shows the encoder in use. Check by hand with `ffmpeg -hide_banner -encoders | grep -E 'nvenc|qsv|vaapi|x265'`.

| Hardware | What the host needs |
|---|---|
| NVIDIA | Driver, and an ffmpeg with `hevc_nvenc`. In a container: the NVIDIA container toolkit (`--gpus all`) |
| Intel (QSV) | An ffmpeg built with QSV (libvpl/oneVPL), the `intel-media-driver` package (or `intel-media-va-driver-non-free` on Debian/Ubuntu), `/dev/dri` passed through, and the service user in the `render` group |
| Intel/AMD (VAAPI) | An ffmpeg with `hevc_vaapi`, `mesa-va-drivers` (AMD) or `intel-media-driver` (Intel), `/dev/dri` passed through (`--device /dev/dri`), the service user in the `render` group. Set `TRANSCODE_VAAPI_DEVICE` if the card is not `renderD128` |

The quality setting is passed to each encoder's nearest constant-quality control (NVENC `-cq`, QSV
`-global_quality`, VAAPI `-qp`, x265 `-crf`). That mapping is approximate: the same number gives
different sizes and quality on different encoders, so re-run the dry run and a pilot after changing
encoders. QSV and VAAPI support was written against a fake ffmpeg in CI; it has not been validated on
real Intel or AMD hardware. NVENC behaviour (and its ffmpeg command) is unchanged.
`python3 main.py transcode-worker --once` runs a single job in the foreground for testing.

5. **Optional - nightly GPU self-heal:** `sudo bash scripts/install_gpu_reboot_timer.sh`
   installs `media-manager-gpu-reboot.timer`. At 03:30 local time it reboots the
   host only if `nvidia-smi` reports a driver/library version mismatch (an
   unattended NVIDIA upgrade). `--uninstall` removes it. See
   `docs/runbooks/nvidia-driver-mismatch.md`.


## Fixing library ownership (root-owned files)

The container image runs as UID 1000. Library folders and files owned by another
user (for example created by a container or script running as root) can't be
written by processes that run as the media user, including the transcode worker
and the watcher; the H.265 migration skips those files as `permission_denied`.

`scripts/fix_permissions.sh` puts everything back to the media user (UID/GID 1000)
with group-writable folders (775) and files (664). It only *adds* permission
bits, skips CIFS/NFS shares (their ownership comes from the mount options) and
empty/unmounted folders, and is a dry run unless you pass `--apply`:

```
bash scripts/fix_permissions.sh                 # report only
sudo bash scripts/fix_permissions.sh --apply    # fix every library folder
sudo bash scripts/fix_permissions.sh --apply "/media/TvShows/Some Show"   # just one folder
```

Re-run it after anything creates root-owned files; skipped transcode jobs
can then be requeued from the H.265 Migration page.
