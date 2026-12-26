---
title: Find and remove duplicate movies in Plex, Jellyfin and Radarr
description: Find duplicate movies and TV episodes in a Plex, Jellyfin, Emby, Radarr or Sonarr library, keep the best quality copy, and preview every deletion first.
---

# Find and remove duplicate movies and TV episodes

A library often ends up with two copies of the same movie: an old 1080p file next to a new 4K one, or a loose download beside the organized copy. Cinebarn scans the folders your media server reads, groups the copies and marks the one to keep.

## 1. Scan your library

[Install Cinebarn](../getting-started.md), point `MEDIA_DIRECTORIES` at your movie and TV folders, and run a library scan. The scan reads the files themselves, so it works whether you use Plex, Jellyfin, Emby or only Radarr and Sonarr.

## 2. Review the duplicate groups

Open **Admin → Duplicates**. Each group shows the recommended copy and the others, with resolution, audio, size and quality score. Groups with the most space to recover are listed first.

The score ranks 4K above 1080p and Atmos above TrueHD above DTS, with bitrate breaking ties. See [duplicate ranking](duplicates-and-cleanup.md#duplicates) for the full rules.

## 3. Preview, then delete

Print the keep and delete plan before you remove anything. This deletes nothing:

```bash
python3 main.py dedupe-preview
```

When the plan looks right, delete one group at a time or all the lower-quality copies at once. Each asks you to confirm.

!!! warning
    Deletion removes the files from disk and cannot be undone. Cinebarn does not tell Radarr or Sonarr, so check the title there: a monitored movie or episode that they think is missing can be downloaded again.

## Related

- [Free up disk space on a media server](free-up-disk-space.md)
- [How Cinebarn compares with other tools](../user-guide/comparison.md)
