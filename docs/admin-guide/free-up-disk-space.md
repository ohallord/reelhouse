---
title: Free up disk space on a Plex or Jellyfin server
description: Three ways to reclaim space on a Plex, Jellyfin or Emby media server. Remove duplicate copies, delete unwatched movies and shows, and convert H.264 to H.265.
---

# Free up disk space on a Plex, Jellyfin or Emby server

Start with what costs you the least. Duplicates lose nothing you watch, unwatched titles are your call, and converting keeps every title but takes the longest.

## 1. Remove duplicate copies

Cinebarn groups copies of the same movie or episode and marks the best one. Follow [find and remove duplicate movies](find-duplicate-movies.md), and preview the plan before deleting.

## 2. Delete movies and shows nobody watches

[Connect Plex, Emby or Jellyfin](connecting-services.md#plex-emby-and-jellyfin) so Cinebarn has play counts, then open **Admin → Cleanup**. The wizard suggests titles that were never played, or not played recently, using limits you set. TV shows are suggested as a whole series. Nothing is deleted until you select titles and confirm.

!!! warning
    Deletion removes the files from disk and cannot be undone. Cinebarn does not tell Radarr or Sonarr. Unmonitor the title there if you do not want it downloaded again.

## 3. Convert H.264 to H.265

The [H.265 migration](h265-migration.md) re-encodes H.264 and XviD files to HEVC on a GPU. Run the dry run first: it reports what you would save without encoding anything. Originals are kept for a number of days you choose, so the space is freed only when they expire. It needs a [transcode worker](h265-migration.md#set-up-the-worker), and players that cannot decode HEVC make your media server transcode.

## Related

- [Duplicates and cleanup reference](duplicates-and-cleanup.md)
- [Cinebarn compared with Maintainerr and Seerr](../user-guide/comparison.md)
