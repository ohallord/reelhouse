---
title: Duplicate ranking and cleanup wizard reference
description: Rank duplicate media files by quality score, preview Delete-Worse, run the playback-based cleanup wizard, and re-download empty files with Cinebarn.
---

# Duplicates and cleanup

Nothing here deletes without an admin action. For step-by-step instructions, see [find and remove duplicate movies](find-duplicate-movies.md) and [free up disk space](free-up-disk-space.md).

## Duplicates

**Admin → Duplicates** groups files for the same title and ranks them by quality score: 4K beats 1080p, Atmos beats TrueHD, TrueHD beats DTS, and bitrate breaks ties. The best copy is marked.

TV episodes are grouped by show, season and episode, so a loose download and the library copy land together. Different shows that share an episode title do not.

**Delete-Worse** keeps a copy inside a show, season or movie folder over a loose file in the library root, and never deletes a file that holds more than one episode. Preview its plan first:

```bash
python3 main.py dedupe-preview
```

The same preview is available over the API with `delete-worse?dry_run=true`. Both delete nothing.

## Cleanup wizard

**Admin → Cleanup** is a three-step wizard: Settings, Review, Confirm. It lists movies and whole series that nobody has watched in a number of days you set, using play counts from Plex, Emby and Jellyfin. It groups by media type and ships with defaults. It deletes nothing until you review each suggestion and confirm.

It needs [a connected media server](connecting-services.md#plex-emby-and-jellyfin) so there are play counts to read.

## Empty files

Some library files are 0-byte placeholders. The Cleanup page finds them, and one admin click asks Radarr or Sonarr to download them again. From the shell, `python3 main.py redownload-empty` previews it, and `--yes` triggers it.
