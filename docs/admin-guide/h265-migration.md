---
title: Convert a Plex or Jellyfin library to H.265 (HEVC) to save space
description: Convert H.264 and XviD files to HEVC with a GPU worker. Dry-run savings report, pilot, full run, verification, kept originals and playback awareness.
---

# Convert your library to H.265 (HEVC)

The migration re-encodes H.264 and XviD files to HEVC to reclaim space, using NVIDIA NVENC by default (Intel QSV and VAAPI are supported but not tested on real hardware). It runs as a separate host worker, `media-manager-transcoder.service`, that talks to the portal over HTTP and never opens the database.

## Stages

1. **Dry run.** A savings report shows what a conversion would free. Nothing is encoded.
2. **Pilot.** Pick a few files by hand and convert them.
3. **Full.** Convert the whole library, largest savings first. New downloads are queued after they have settled for an hour.

Nothing converts until an admin picks Pilot or Full and presses Start.

## Safety

- Every file is verified before it replaces the original. The original is kept for a configurable number of days.
- Before and during each encode the portal checks Plex, Emby and Jellyfin for active sessions. By default the worker pauses ffmpeg while a media server is transcoding video, and resumes when the GPU is free.
- A swap never happens to a file someone is watching. It waits and retries every 60 seconds.
- Admins get daily summary and failure emails, and an alert when the GPU becomes unusable.

The page shows total space saved and how much is actually freed once kept originals expire.

## Set up the worker

The full steps are in [Installation](../INSTALL.md#h265-transcode-worker-host-gpu). In short: set the same `TRANSCODE_WORKER_TOKEN` on the web app and the worker, write the worker's env file, and run `sudo bash scripts/install_transcoder.sh "$PWD"`. On NVIDIA hosts the ffmpeg needs `hevc_nvenc`:

```bash
ffmpeg -hide_banner -encoders | grep nvenc
```

`python3 main.py transcode-worker --once` runs one job in the foreground for testing.

A CPU mode exists (`TRANSCODE_ENCODER=software`, x265), but it is very slow and never picked automatically. If an unattended NVIDIA upgrade breaks the driver, see [NVIDIA driver mismatch](../runbooks/nvidia-driver-mismatch.md).
