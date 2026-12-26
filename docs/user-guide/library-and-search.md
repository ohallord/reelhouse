---
title: Library and search
description: Browse the Cinebarn library, filter by resolution, sort by quality or size, and search your own files and Radarr/Sonarr from one box.
---

# Library and search

## Library

The Library lists every movie and TV file found by the last scan. Each card shows the poster, the resolution and the title. The scan reads resolution, video and audio codecs, HDR format, channels, bitrate and size with ffprobe.

On a phone the Library is a two-column poster grid. One **Filter** chip opens a bottom sheet with resolution, sort order (title, recently added, largest, best quality) and the scoring guide. The chip names what is active, for example "Filter · 4K". A **Jump to letter** control replaces the A–Z strip.

Tap a card for the detail view. It shows file details, play counts from Plex, Emby or Jellyfin when your admin has connected them, cast, trailers and a "More Like This" row. For movies in a TMDb collection it lists the whole collection and how many you own, for example "you own 4 of 9".

## The quality score

When two files hold the same title, the higher score wins: 4K beats 1080p, Atmos beats TrueHD, TrueHD beats DTS, and bitrate breaks ties. The Scoring Guide in the filter sheet shows the rules.

## Find

**Find** searches your library and Radarr/Sonarr together. A title you already own does not appear again as a remote result, so owning "Dune" still lets you find "Dune: Part Two". Remote lookups are time-boxed, so a broad search returns results instead of a gateway error.

If a title is not in the library, add it from the result. You pick the quality profile at that point. See [requests and discovery](requests-and-discovery.md).
