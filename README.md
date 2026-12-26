<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/header-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/brand/header-light.png">
  <img src="docs/brand/header-light.png" alt="Cinebarn: requests, library and cleanup in one place" width="960">
</picture>

# Cinebarn: self-hosted library manager for Radarr, Sonarr, Plex, Jellyfin, Emby

[![CI](https://github.com/ohallord/cinebarn/actions/workflows/ci.yml/badge.svg)](https://github.com/ohallord/cinebarn/actions/workflows/ci.yml)
[![Docs](https://github.com/ohallord/cinebarn/actions/workflows/docs.yml/badge.svg)](https://ohallord.github.io/cinebarn/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Cinebarn is a self-hosted web portal that inventories a movie and TV library, ranks duplicate files by quality, moves finished downloads with a verified copy, and lets family and friends search and request titles through Radarr and Sonarr. It has a FastAPI backend, a plain JavaScript single-page app, and SQLite or Postgres for storage.

AI agents and LLMs can read the docs as plain Markdown: start at [llms.txt](https://ohallord.github.io/cinebarn/llms.txt).

Cinebarn (formerly Reelhouse, and before that Media Manager) keeps the same code, settings and API. Only the name, logo and look changed.

Documentation: **[ohallord.github.io/cinebarn](https://ohallord.github.io/cinebarn/)**. Start with the [quick start](https://ohallord.github.io/cinebarn/getting-started/), or see how it [compares with Seerr, Tautulli and Maintainerr](https://ohallord.github.io/cinebarn/user-guide/comparison/).

## Why use it

- One search box covers your own library and Radarr/Sonarr, so you see what you own before you add anything.
- Duplicates are ranked by quality score and the best copy is marked. Delete-Worse has a dry run.
- The mover copies, checks the size, and only then truncates the source.
- Play counts from Plex, Emby and Jellyfin appear on every card, and the cleanup wizard never deletes by itself.
- A GPU worker converts H.264 and XviD to HEVC with a dry-run savings report first, and yields to anyone watching.
- It runs from a clone, Docker, or a Helm chart, and installs on a phone's home screen.
- It sits on top of Radarr, Sonarr and your media server. It does not replace them.

Library, requests and cleanup in one portal; the mover and the transcoder are optional.

I wanted one place to see and manage my media, and a way for friends and
family to see what's on my servers or available to request. I also needed to
keep an eye on my files and folders and find where I could save space.

It started as a simple search-and-request page. Each time I asked what else it
could handle, it grew: duplicate checks, a verified file mover, H.265
conversion, and a feed of upcoming movies and TV shows.

## Key features

### Library inventory

A scan walks every directory in `MEDIA_DIRECTORIES` with ffprobe and stores
resolution, codecs, HDR format, audio channels, bitrate, and size for each
file. Search covers the local library and Radarr/Sonarr in one box. Remote
lookups are time-boxed, so a broad query returns JSON before a reverse proxy
gives up on it.

On a phone the library is a two-column poster grid. Resolution, sort order
and the scoring guide sit behind one Filter chip that opens a bottom sheet, and
a Jump to letter control replaces the A–Z index. Add to Home Screen installs the portal
as a full-screen app in its own colours.

### Duplicate ranking

Files for the same title are grouped and ranked by a quality score: 4K beats
1080p, Atmos beats TrueHD, TrueHD beats DTS, and bitrate breaks ties. The best
copy is marked in the UI. Delete-Worse keeps a copy in a show/season or movie
folder over a loose file in the library root, never deletes a file that holds
more than one episode, and `python3 main.py dedupe-preview` prints its plan
without deleting anything.

### The verified file mover

The watcher process monitors the download folders in `SOURCE_DIRECTORIES`.
When a new file scores higher than every copy already in the library (or
there is no copy yet), the watcher copies it into place, checks that the copy exists and has the same
non-zero size as the source, and only then truncates the source. Every move,
failed or not, gets a row in the audit log. TV episodes are matched by series,
season and episode and land in the show's `Season N/` folder.

### Radarr/Sonarr integration

You can add a title to Radarr or Sonarr from search results, Coming Soon,
Trending, or the title detail view, and pick the quality profile when you do.
For a movie that is part of a TMDb collection, the detail view shows every
film in the collection and how many of them you own.
The Downloads page merges the Radarr/Sonarr queue with SABnzbd and Syncthing,
and you can remove, retry, or re-search a stuck grab from there.
My Requests shows each user what they asked for and whether it is requested,
downloading, or available. When a request becomes available, the requester
gets one email (if SMTP is set up), and can turn that off on the same page.

### GPU H.265 migration

A host worker re-encodes H.264 and XviD files to HEVC on the GPU: NVIDIA NVENC,
or Intel QSV and VAAPI (not yet tested on real hardware). It starts with a dry-run savings report, then a hand-picked
pilot, then the whole library largest-savings-first. The original is kept for
a configurable number of days after each swap.

## Screenshots

These come from a demo library of public-domain films and made-up shows.

The library, with quality, codec, and play counts on each card:

![Library view with movie cards](docs/screenshots/library.png)

Duplicates ranked by quality score, with the copy to keep marked:

![Duplicates page](docs/screenshots/duplicates.png)

The mover's log trail for a verified copy, a skipped lower-quality file, and a failed check:

![Logs page with mover events](docs/screenshots/logs.png)

The H.265 dry-run report before anything is encoded:

![H.265 migration dry-run report](docs/screenshots/h265.png)

The cleanup wizard's thresholds, and the library on a phone:

![Cleanup wizard settings](docs/screenshots/cleanup.png)

<img src="docs/screenshots/mobile-library.png" width="320" alt="Library on a phone">

## How it fits together

```mermaid
flowchart TD
    Browser[Browser SPA] <-->|REST and SSE| Portal[FastAPI portal]
    Portal <-->|SQLAlchemy| DB[(SQLite or Postgres)]
    Portal <-->|scan| Library[Library volumes]
    Portal <-->|HTTPS| Arr[Radarr, Sonarr, SABnzbd]
    Portal <-->|HTTPS| Meta[TMDb, Fanart.tv]
    Portal <-->|HTTPS| Players[Plex, Emby, Jellyfin]
    Watcher[Host watcher] -->|verified move| Library
    Watcher -->|heartbeat| Portal
    Worker[Host H.265 worker] -->|job API| Portal
    Worker -->|HEVC encode| Library
```

Both the portal and the watcher open the database, and the watcher also sends
the portal a heartbeat over HTTP. The H.265 worker talks to the portal over HTTP
only.

## Quick start

You need Python 3.11 or newer, ffmpeg, and git. Run the setup script from a clone:

```bash
git clone https://github.com/ohallord/cinebarn.git
cd cinebarn
./setup.sh
```

`setup.sh` creates a virtualenv, installs dependencies, and writes `.env` with
a random `JWT_SECRET` and an admin password. The password is printed once, so
save it. Start the portal and open `http://localhost:8088`:

```bash
source .venv/bin/activate
set -a && source .env && set +a
python3 main.py serve
```

On first login the app asks you to change the generated password. There is no
default password: if `INITIAL_ADMIN_PASSWORD` is unset, no admin account is
created.
There is no default `JWT_SECRET` either: if it is unset, the app generates a
random one and stores it next to the database. Changing a password signs out
every other session. New passwords need at least 10 characters, and ten wrong
ones in 10 minutes block further tries for that username for a while.

Besides passwords, an admin can turn on sign-in with Plex, Jellyfin, Emby or an
OpenID Connect provider, and users can add an authenticator app as a second
step. See
[users and security](https://ohallord.github.io/cinebarn/admin-guide/users-and-security/).

Connect your services under **Admin → Setup**: Radarr, Sonarr, and the rest
under Connections, and Plex, Emby, and Jellyfin under Media servers.

To run it with Docker instead:

```bash
docker build -t media-manager .
docker run -d --name media-manager -p 8088:8088 \
  -e JWT_SECRET="$(openssl rand -hex 32)" \
  -e INITIAL_ADMIN_PASSWORD="$(openssl rand -base64 18)" \
  -e DB_PATH=/config/media.db -v media-manager-config:/config \
  -e MEDIA_DIRECTORIES=/media/Movies,/media/TvShows \
  -v /path/to/movies:/media/Movies -v /path/to/tv:/media/TvShows \
  media-manager
```

Read the password back with `docker inspect` if you didn't note it. The Helm
chart in `k8s/helm/`, the systemd units, and the full configuration reference
are in [docs/INSTALL.md](docs/INSTALL.md).

## Design notes

### Copy, verify, then truncate

The mover never deletes a download. It copies the file, compares sizes, and
truncates the source to zero bytes only after the check passes. A failed check
leaves the source untouched and logs `[COPY_FAILED]`.

Truncating instead of deleting is deliberate. The zero-byte file frees the
space on the remote side but keeps the filename, so the remote client still
sees the file as present and doesn't download it again. If the file were
deleted, the client would fetch it a second time.

### The cleanup wizard never deletes on its own

The cleanup wizard lists movies and series that nobody has watched in a
configurable number of days, using play counts from Plex, Emby, and Jellyfin.
It deletes nothing by itself. An admin reviews each suggestion and confirms
the deletion.

### The transcoder yields to playback

Before and during each encode, the portal checks Plex, Emby, and Jellyfin for
active sessions. By default the worker pauses ffmpeg while a media server is
transcoding video, and it resumes when the GPU is free. It won't swap a file
that someone is watching. The swap waits and retries every 60 seconds.

## Known limits

- The H.265 worker uses NVIDIA NVENC by default. Intel QSV and VAAPI
  (Intel/AMD on Linux) are supported (`TRANSCODE_ENCODER=auto|nvenc|qsv|vaapi`)
  but have only been tested against a fake ffmpeg, not real hardware. Software
  x265 exists (`TRANSCODE_ENCODER=software`) but is very slow and never picked
  automatically.
- The watcher and the H.265 worker run as systemd services on a Linux host.
  The Docker image runs only the portal by default.
- SQLite is the default database. It is a single-writer file, so you can't run
  more than one portal replica against SQLite. With Postgres you can: background
  jobs elect one leader replica and 2FA codes are kept in the database.
- After an H.265 swap, Plex, Emby, and Jellyfin are told to rescan. Radarr and
  Sonarr aren't.
- You set up integrations (Radarr, Sonarr, SABnzbd, TMDb, Fanart.tv, SMTP) in
  the Admin UI after login. There are no environment variables for them.

The full feature list is in [docs/FEATURES.md](docs/FEATURES.md), and the
architecture is in [docs/SYSTEM_DESIGN.md](docs/SYSTEM_DESIGN.md). The site
builds from `docs/` with `mkdocs serve` after `pip install -r requirements-docs.txt`.

## Development

Run the tests through the wrapper script. It points `DB_PATH` at a throwaway
SQLite file, so tests never touch a real database:

```bash
pip install -r requirements.txt coverage
bash scripts/run_tests.sh              # tests only
bash scripts/run_tests.sh --coverage   # tests and a coverage report
coverage report --fail-under=90
```

CI runs the same commands on every push and fails below 90% line coverage.

## Getting help

- Questions and ideas: ask in [Discussions](https://github.com/ohallord/cinebarn/discussions).
- Bug reports and feature requests: open an issue and pick a template.
- Code changes: read [CONTRIBUTING.md](CONTRIBUTING.md) first.
- Security problems: don't open a public issue. Follow the [security policy](https://github.com/ohallord/cinebarn/security/policy).
- Conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) applies everywhere in the project.
- Who decides, and how: [GOVERNANCE.md](GOVERNANCE.md). What's next: [ROADMAP.md](ROADMAP.md).
- What the security model covers: [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md).

## What I'd change

I added features one at a time as I thought of them, so the portal does more
than I planned: a mover, duplicate ranking, requests, cleanup and H.265
migration. I'm not sure all of it needs to be in one app. If I started over,
I'd decide which parts earn their place. One limit that bothers me: it supports
only one portal replica on SQLite (several need Postgres). By
default every signed-in user can still add a title directly. Seerr's permission
system is richer than mine today.

## Legal use

Cinebarn is for organizing media you have the right to keep, such as discs
you own or shows you recorded. It doesn't host or index content, and it isn't
meant for piracy. Follow the copyright law where you live.

## License

MIT. See [LICENSE](LICENSE).
