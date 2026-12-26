---
title: "Cinebarn: self-hosted library manager for Radarr, Sonarr, Plex and Jellyfin"
description: Self-hosted web portal for Radarr, Sonarr, Plex, Jellyfin and Emby libraries. Ranks duplicates, moves downloads with a verified copy, takes requests, and migrates to H.265 on the GPU.
---

<p align="center"><img src="assets/logo.svg" width="96" alt="Cinebarn logo: a house on a shelf line, with a film reel in the gable and a play symbol for a door"></p>

# Cinebarn

Cinebarn is a self-hosted web portal that inventories a movie and TV library, ranks duplicate files by quality, moves finished downloads with a verified copy, and gives family and friends one place to search and request titles. It sits on top of Radarr, Sonarr, SABnzbd, and Plex, Emby or Jellyfin. It does not replace them.

It has a FastAPI backend, a plain JavaScript single-page app, and SQLite or Postgres for storage. The code is MIT licensed.

## Why Cinebarn

- One search box covers your own library and Radarr/Sonarr, so you see what you own before you add anything.
- Duplicate copies of a title are ranked by a quality score and the best copy is marked. Delete-Worse has a dry run and never removes a file that holds more than one episode.
- The file mover copies, checks the size, and only then truncates the source. A failed check leaves the download alone and is logged.
- Play counts from Plex, Emby and Jellyfin sit on every library card, and the cleanup wizard uses them to suggest unwatched titles. It never deletes by itself.
- A GPU worker converts H.264 and XviD files to HEVC with a dry-run savings report first, and yields to anyone who is watching.
- It runs from a clone, a Docker image, or the bundled Helm chart, and the phone layout installs as a home-screen app.
- Sign in with a password, or with Plex, Jellyfin, Emby or an OpenID Connect provider if an admin turns them on. An authenticator app can be the second step.

## Start here

| I want to | Go to |
| --- | --- |
| Run it in about five minutes | [Quick start](getting-started.md) |
| Pick Docker, Helm or systemd | [Installation](INSTALL.md) |
| Look up an environment variable | [Configuration](configuration.md) |
| Browse and request titles | [User guide](user-guide/index.md) |
| Connect Radarr, Sonarr and the rest | [Admin guide](admin-guide/index.md) |
| Remove duplicate movies | [Find duplicates](admin-guide/find-duplicate-movies.md) |
| Reclaim disk space | [Free up disk space](admin-guide/free-up-disk-space.md) |
| See how it differs from Seerr, Tautulli or Maintainerr | [Comparison](user-guide/comparison.md) |
| Find an answer fast | [FAQ](faq.md) |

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

The portal and the watcher open the database. The H.265 worker talks to the portal over HTTP only. [System design](SYSTEM_DESIGN.md) has the details.

## Screenshots

These come from a demo library of public-domain films and made-up shows.

![Library view with movie cards](screenshots/library.png)

![Duplicates ranked by quality score](screenshots/duplicates.png)

<img src="screenshots/mobile-library.png" width="280" alt="Library on a phone">

## Legal use

Cinebarn organizes media you have the right to keep, such as discs you own or shows you recorded. It does not host or index content, and it is not meant for piracy.
