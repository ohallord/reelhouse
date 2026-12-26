---
description: Every Cinebarn feature: library scan, duplicate ranking, requests with approval, verified file mover, cleanup wizard, H.265 migration and sign-in options.
---

# Features

The full feature list. The [home page](index.md) covers the main ones.

## Web portal

Single page app with a text top nav (Library, Find, Requests, Calendar, Help, and Admin for operators). On a phone the bottom bar has five tabs (Library, Find, Requests, Calendar, More); More holds theme, change password, Help, the admin pages, and sign out, and the top bar slides away as you scroll down. On a phone, Library shows a two-column poster grid; resolution, sort (title, recently added, largest, best quality) and the Scoring Guide sit behind one Filter chip that opens a bottom sheet and names what's active (for example "Filter · 4K"), and a "Jump to letter" control replaces the A–Z strip (the strip stays on tablets and desktop). Coming Soon and Search fold their controls into one row and scroll to the results after a search; on Users, Delete is in a ⋯ menu. Touch targets on these views are at least 44px. Library cards on a phone show only poster, resolution and title; the playback line and Plex badge moved to the detail sheet, which also has a Delete File button per file (same typed confirmation). The portal is installable: Add to Home Screen opens it full screen without browser chrome, in the app's colours (the status bar follows the Light/Dark pick), with its content clear of the notch and home indicator. Duplicates lists the biggest recoverable space first and has a sort control (Largest first, Newest, Title). Admin opens Users, Approvals, Duplicates, Cleanup, H.265, Setup, Paths, Playback, Downloads, Modules, and Logs. Light/Dark/System theme modes. Library search, sort and letter live in the URL (`#inventory?q=foo&sort=size&letter=B`), so reload and Back keep your place; an unknown hash falls back to `#inventory`. Keyboard users get a visible accent focus ring, a Skip to content link, and Escape returns focus to the Account or Admin button that opened the menu. Help links show the address of the host you are on. A new admin sees a "Get started" checklist on Library and Setup (connect Radarr and Sonarr, add a library path, create a user, set the request policy); it can be dismissed per browser and collapses to "Setup complete" when done.

Cinebarn is the product name (it was Reelhouse, and before that Media Manager). The logo (`media_manager/web/static/img/logo.svg`, with a `logo-wordmark.svg` beside it) is a house on a shelf line: a film reel in the gable and a play symbol for a door. `scripts/render_brand.py` rebuilds the SVGs, the PNG icons and the README header images. It is the favicon (SVG, plus a 180px `apple-touch-icon.png` and the 192/512px and maskable install icons in `/manifest.webmanifest`), the header mark (inline, drawn in the theme's accent color), and the sign-in logo.

## Media inventory and search

Scans all mounted media directories into SQLite/PostgreSQL, extracting technical metadata (resolution, audio codecs, channels, bitrate, size, creation date) with instant real-time search. Unified Search (local + Radarr/Sonarr) time-boxes remote lookup and TMDb card enrichment so a broad query like "batman" returns JSON instead of a gateway HTML error. Remote results are hidden only when they are the same title as an owned item (matched by tmdbId/tvdbId, else exact normalized title), so owning "Dune" still shows "Dune: Part Two".

## Duplicate detection

Groups duplicate media files, ranks them by quality score (4K > 1080p, Atmos > TrueHD > DTS, bitrate tie-breaker), and highlights the best version. Delete-Worse keeps an organized season/movie-folder copy over a loose library-root file, never deletes a multi-episode file, and has a dry run (`delete-worse?dry_run=true`).

TV episodes are matched by show (from the show folder or the `Show - 1x02` filename) plus season and episode, so a loose download and the library copy group together, and different shows that share an episode title do not.

## Quality-based file mover

Monitors source directories for new files. Verifies copy file size matching (`[COPY_VERIFIED]`) before safely truncating source files (`[SOURCE_TRUNCATED]`). TV episodes are matched against the library by series + season + episode and copied into the show's season folder (`Show/Season N/`), never loose into the library root.

## Live log viewer and audit trail

Streams live structured log events via Server-Sent Events (SSE) and records complete audit trails of all file moves in database.

## Authentication, roles, and recovery

Password authentication, 2FA (emailed code, or an **authenticator app** with single-use recovery codes, set up under Account > Security; admins can require it for admin accounts and reset a lost one), **Sign in with Plex, Jellyfin, Emby or an OpenID Connect provider** (an admin turns each on, and for OIDC enters the issuer URL, client id and secret; people link their account under Account > Security, or the admin lets new users create requester accounts), forced password reset after an admin-initiated change, and self-service **Forgot Password** recovery (via email verification code). Verification codes expire after 10 minutes and lock after 5 wrong guesses. Changing a password signs out every other session; disabled accounts cannot sign in. Ten wrong passwords in 10 minutes block a username for a while; new passwords need at least 10 characters, and changing your own email, phone or 2FA method asks for your password.

**Permissions, approval and quotas**: each user has a set of permissions (add titles, auto-approve, manage requests, manage library, transcode, manage users, admin). Admins hold all of them. A user without auto-approve gets a pending request instead of an immediate add; a user with "manage requests" approves or declines it, the requester is emailed, and approval adds the title to Radarr or Sonarr with the options chosen at request time. Optional movie and TV request quotas (per rolling window, with per-user overrides) return a clear error once reached; admins and request managers are exempt. Existing users keep adding directly after an upgrade. The UI covers it: an Approvals page (permission-gated, with a pending-count badge, approve, and decline with a reason), a Role preset (Requester, Trusted, Moderator, Admin, or Custom to show the individual permission checkboxes) and quota overrides in the user editor (Save stays pinned at the bottom of the sheet; the list gets a search box above 10 users), a "New-user defaults and quotas" panel, and Pending/Declined badges in My Requests.

## Radarr, Sonarr, and SABnzbd integrations

Live queue and download-history dashboards, and one-click add to Radarr/Sonarr.

## Coming soon (movies and TV)

TMDb-powered discovery of upcoming theatrical/streaming movie releases and new TV series premieres in the next 30/60/90/120 days, with cast, trailers, and one-click add to Radarr/Sonarr.

## Radarr/Sonarr download queue

Live per-movie/episode grab-to-import progress on the Downloads dashboard, alongside the existing SABnzbd and Syncthing views.

## My requests

Per-user view of everything you've requested and its live status (requested → downloading → available), computed against the local library and Radarr/Sonarr.

**Ready emails**: every 15 minutes the web pod re-checks requests and emails the requester once when one becomes available. Only requests made after the first sweep are emailed (no back-catalogue blast). Users turn it off with "Email me when my requests are ready" on My Requests; accounts without an email address are skipped. Needs the Email integration enabled.

## Trending now

TMDb-powered "popular right now" discovery for movies/TV, independent of release date - complements Coming Soon's release-date-driven view. Enrichment is time-boxed so a slow TMDb/DNS stall returns titles (or a clear timeout message) instead of a gateway HTML error.

## Title detail with similar and recommended titles

Click any poster/title (Search, Coming Soon, Trending, Calendar) for a full detail view with a "More Like This" row for further discovery. Movies that belong to a TMDb collection also show the whole collection with how many you own (e.g. "you own 4 of 9"). The sheet closes on the phone back swipe, Escape, the close button, a backdrop tap and any route change, and locks background scroll while open.

## Disk space monitoring

Real-time monitoring of all monitored storage directories with color-coded capacity thresholds.

## SMTP notifications

For 2FA login codes and password recovery.

## Download-stack alerts

Admins get one email when Radarr, Sonarr, or SABnzbd stops responding or Radarr/Sonarr can't reach its download client, and one when it recovers. The status shows on Admin > Setup.

Integration API keys, tokens and the SMTP password are encrypted in the database with a key derived from `JWT_SECRET`.

## Playback tracking (Plex, Emby, Jellyfin)

Background service that pulls per-movie/per-episode play counts and last-played timestamps from any configured combination of Plex, Emby, and Jellyfin, merges them across sources, and shows them on Inventory cards, the TV show total-plays line, and the title detail modal - plus a sortable read-only **Admin → Playback** page (name filter, in-page scroll) listing every movie/series. Configure the servers (URL, token, path mappings, Test, Sync now) on **Admin → Setup → Media servers**. See [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md).

## Library cleanup wizard (admins only)

A 3-step wizard (Settings → Review → Confirm) that suggests - but never automatically deletes - movies and whole TV series nobody's watched, grouped by media type with configurable "unwatched for N days" thresholds (sensible researched defaults included). Every deletion is explicitly reviewed and confirmed by an admin.

## Empty-file re-download

Finds library files that are 0-byte placeholders and, with one admin click on the Cleanup page, asks Radarr/Sonarr to download them again.

## H.265 migration (admins only)

Converts h264/XviD files to HEVC on the host's GPU (NVIDIA NVENC by default; Intel QSV and VAAPI on Intel/AMD, or optional software x265, via `TRANSCODE_ENCODER`) to reclaim space - dry-run savings report, a hand-picked pilot, then the whole library biggest-wins-first. In full mode, new downloads are auto-queued after they have settled for an hour. The page shows total space saved and how much is actually freed once kept originals expire. Every file is verified before it replaces the original (kept for a configurable number of days), the worker yields the GPU to Plex/Jellyfin/Emby and never swaps a file someone is watching, and admins get daily summary and failure emails, plus an alert when the GPU becomes unusable (an optional nightly timer reboots the host at 03:30 to fix an NVIDIA driver mismatch). On NVIDIA hosts the default `auto` always means NVENC (it waits when NVENC is busy or broken and never switches to Intel/AMD or software; set `TRANSCODE_ENCODER` to opt out). The worker probes its encoders at startup (a real 1 second test encode, re-checked periodically) and the H.265 page shows which one it uses; with none working it waits and says why instead of claiming jobs. QSV and VAAPI map the same quality setting to their closest constant-quality control, which is approximate: expect different file sizes and picture quality than NVENC at the same value. QSV and VAAPI have been exercised only against a fake ffmpeg in CI, not on real Intel or AMD hardware.

## Switchable modules

Run the portal alone (library, search, requests, users) and turn off what you do not use: H.265 migration, cleanup and duplicates, playback sync, and the download queue with its alerts. Admins toggle them under Admin, Modules with no restart; `MM_DISABLED_FEATURES` forces modules off at deploy time. Everything is on by default. See [configuration](configuration.md#switchable-modules).

## Codec metadata

Every scan records each file's real video codec, HDR format (SDR/HDR10/HLG/Dolby Vision + profile), bit depth, video bitrate, container, duration and stream counts. The H.265 migration uses these columns to pick candidates. Admins can backfill existing rows via `POST /api/v1/transcode/probe-backfill`.

## Docker and Kubernetes

Dockerfile plus a complete Helm chart (`k8s/helm/`); see [INSTALL.md](INSTALL.md).

## CLI commands

```bash
python3 main.py serve            # Start the web portal
python3 main.py watch             # Start the automated file-move watcher
python3 main.py scan              # Scan all MEDIA_DIRECTORIES into the inventory
python3 main.py sync-metadata     # Refresh cached TMDb metadata/cast/trailers
python3 main.py sync-playback     # Pull play counts/last-played from Plex/Emby/Jellyfin
python3 main.py redownload-empty  # Preview re-downloading 0-byte library files (--yes to trigger)
python3 main.py dedupe-preview    # Print the Delete-Worse keep/delete plan per duplicate group (deletes nothing)
python3 main.py fix-storage-volumes    # Re-resolve each row's storage volume from its path (dry run; --apply writes)
python3 main.py transcode-worker  # Host H.265 worker (normally runs as media-manager-transcoder.service)
bash scripts/fix_permissions.sh    # Report root-owned library files (sudo ... --apply to give them back to the media user)
bash scripts/run_tests.sh         # Run the automated test suite (isolated DB)
python3 main.py reset-password    # Reset (or create) an admin user's password
python3 main.py totp-reset <user> # Turn off a user's authenticator app (dry run; --yes applies)
```
