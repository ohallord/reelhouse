"""Image proxy, artwork and metadata endpoints (split from integrations.py)."""
import os
import re
import hashlib
import io
import json
import asyncio
import httpx
import logging
from datetime import datetime
from functools import lru_cache
from typing import Optional, List, Dict, Any, Tuple
from urllib.parse import quote, unquote, urlparse
from cryptography.fernet import InvalidToken
from PIL import Image
from fastapi import Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession
from media_manager.database import get_async_db
from media_manager import secrets_at_rest
from media_manager.web.api.auth import admin_totp_blocked, get_current_active_user
from media_manager.models import User, IntegrationConfig, MediaItem, ArtworkCache, MetadataCache, MovieCastCache

from media_manager.web.api import integrations as _core

logger = logging.getLogger("media_manager.web.api.integrations")

router = _core.router

# Directory for cached resized image thumbnails
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "media_manager", "imgproxy")
os.makedirs(CACHE_DIR, exist_ok=True)
IN_MEMORY_THUMB_CACHE: Dict[str, bytes] = {}

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_THUMB_CACHE_ENTRIES = 500
MAX_DISK_CACHE_FILES = 5000
# Every size the frontend asks for; other requests are rounded up so they cannot
# mint unlimited cache entries.
_THUMB_WIDTHS = (250, 300, 350, 400, 600, 1200)
_THUMB_HEIGHTS = (150, 200, 225, 300, 380, 400, 500, 600)
_PRUNE_EVERY_WRITES = 100
_disk_writes = 0


def _snap_size(w: int, h: int) -> Tuple[int, int]:
    return (next((s for s in _THUMB_WIDTHS if s >= w), _THUMB_WIDTHS[-1]),
            next((s for s in _THUMB_HEIGHTS if s >= h), _THUMB_HEIGHTS[-1]))


def _remember_thumb(key: str, data: bytes) -> None:
    cache = _core.IN_MEMORY_THUMB_CACHE
    cache[key] = data
    while len(cache) > MAX_THUMB_CACHE_ENTRIES:
        cache.pop(next(iter(cache)), None)


def _prune_disk_cache(cache_dir: str, max_files: Optional[int] = None) -> None:
    """Blocking. Drop the oldest thumbnails once the folder holds more than max_files."""
    limit = MAX_DISK_CACHE_FILES if max_files is None else max_files
    try:
        thumbs = [e for e in os.scandir(cache_dir) if e.name.endswith(".jpg") and e.is_file()]
        if len(thumbs) <= limit:
            return
        thumbs.sort(key=lambda e: e.stat().st_mtime)
        for entry in thumbs[:len(thumbs) - limit]:
            os.remove(entry.path)
    except OSError as e:
        logger.warning(f"Could not prune the thumbnail cache: {e}")


def _read_file_bytes(path: str) -> Optional[bytes]:
    """Blocking file read - only ever call via asyncio.to_thread."""
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as f:
            return f.read()
    except Exception:
        return None


def _resize_and_cache_thumbnail(image_bytes: bytes, w: int, h: int, cache_path: str) -> bytes:
    """Blocking Pillow decode/resize/encode + disk-cache write - only ever call via asyncio.to_thread."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        img.thumbnail((w, h))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=82, optimize=True)
        thumb_bytes = buf.getvalue()

    try:
        with open(cache_path, "wb") as f:
            f.write(thumb_bytes)
        global _disk_writes
        if _disk_writes % _PRUNE_EVERY_WRITES == 0:
            _prune_disk_cache(os.path.dirname(cache_path))
        _disk_writes += 1
    except Exception:
        pass

    return thumb_bytes


_ART_URL = "/api/v1/integrations/serve-local-art"
_ART_PREFIX = "art:"  # so no other value sealed with the same key passes as an image reference


@lru_cache(maxsize=4096)  # Fernet is randomised: reuse the reference so browser caches still hit
def _seal_art_path(path: str) -> str:
    return secrets_at_rest._fernet().encrypt((_ART_PREFIX + path).encode()).decode()


def _open_art_ref(ref: str) -> Optional[str]:
    try:
        value = secrets_at_rest._fernet().decrypt(ref.encode()).decode()
    except (InvalidToken, ValueError):
        return None
    return value[len(_ART_PREFIX):] if value.startswith(_ART_PREFIX) else None


async def _hide_local_paths(db, user, artwork: Dict[str, Any]) -> Dict[str, Any]:
    """Host paths are admin only: give everyone else an opaque reference (a copy, not the cache)."""
    local = {k: v for k, v in artwork.items() if isinstance(v, str) and v.startswith(f"{_ART_URL}?path=")}
    if not local or (getattr(user, "role", None) == "admin" and not await admin_totp_blocked(db, user)):
        return artwork
    return {**artwork, **{k: f"{_ART_URL}?ref={_seal_art_path(unquote(v.split('path=', 1)[1]))}"
                          for k, v in local.items()}}


ALLOWED_IMGPROXY_HOSTS = frozenset({
    "image.tmdb.org",
    "www.themoviedb.org",
    "assets.fanart.tv",
    "fanart.tv",
    "webservice.fanart.tv",
    "artworks.thetvdb.com",
})


def _allowed_media_roots():
    from media_manager.config import MEDIA_DIRECTORIES, SOURCE_DIRECTORIES
    roots = list(MEDIA_DIRECTORIES)
    for entry in SOURCE_DIRECTORIES or []:
        for key in ("from_dir", "to_dir"):
            if entry.get(key):
                roots.append(entry[key])
    return roots


def _resolved_allowed_image_path(path: str) -> Optional[str]:
    """Real path of a file that sits inside a configured media or source directory.

    The query string is normalized with realpath before any file is opened, and
    the opened path is that result. A sibling directory such as ``media-other``
    does not match a root of ``media``, and a symlink that resolves outside the
    root is rejected.
    """
    if not path or "\x00" in path:
        return None
    try:
        resolved = os.path.realpath(path)
    except (OSError, ValueError):
        return None
    for root in _allowed_media_roots():
        if not root:
            continue
        try:
            root_real = os.path.realpath(root)
        except (OSError, ValueError):
            continue
        if not root_real:
            continue
        prefix = root_real if root_real.endswith(os.sep) else root_real + os.sep
        if resolved.startswith(prefix):
            if os.path.isfile(resolved):
                return resolved
    return None


def _is_allowed_remote_image_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in ALLOWED_IMGPROXY_HOSTS


async def _fetch_capped(client: httpx.AsyncClient, url: str) -> Optional[bytes]:
    """GET an image, giving up as soon as the body passes MAX_IMAGE_BYTES."""
    async with client.stream("GET", url) as resp:
        if resp.status_code != 200:
            return None
        body = bytearray()
        async for chunk in resp.aiter_bytes():
            body += chunk
            if len(body) > MAX_IMAGE_BYTES:
                return None
        return bytes(body)


@router.get("/imgproxy")
@router.head("/imgproxy")
async def image_proxy_cache(
    url: str = Query(..., description="Local path or remote URL of image"),
    w: int = Query(350, ge=50, le=2000),
    h: int = Query(500, ge=50, le=2000)
):
    """
    Lightweight, open-source Image Proxy & Thumbnail Caching Layer.
    Fetches remote URLs or reads local image paths, resizes them via Pillow,
    and caches compressed 18KB thumbnails in Memory & Disk for 0ms instant loading.
    """
    if not url:
        raise HTTPException(status_code=400, detail="URL parameter required")

    local_image = None
    if url.startswith("http://") or url.startswith("https://"):
        if not _is_allowed_remote_image_url(url):
            raise HTTPException(status_code=400, detail="Image host is not allowed")
    else:
        target_file = url
        if url.startswith(f"{_ART_URL}?path="):
            target_file = unquote(url.split("path=", 1)[1])
        elif url.startswith(f"{_ART_URL}?ref="):
            target_file = _open_art_ref(url.split("ref=", 1)[1])
        local_image = _core._resolved_allowed_image_path(target_file)
        # Checked on the resolved path, so a "poster.png" link to another file is refused.
        if (not local_image or not local_image.lower().endswith(IMAGE_EXTENSIONS)
                or os.path.getsize(local_image) > MAX_IMAGE_BYTES):
            raise HTTPException(status_code=404, detail="Image not found or failed to load")

    w, h = _snap_size(w, h)
    cache_key = hashlib.md5(f"{url}:{w}:{h}".encode("utf-8")).hexdigest()
    cache_path = os.path.join(_core.CACHE_DIR, f"{cache_key}.jpg")

    # Tier 1: In-Memory Cache Check (0ms)
    if cache_key in _core.IN_MEMORY_THUMB_CACHE:
        return Response(
            content=_core.IN_MEMORY_THUMB_CACHE[cache_key],
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=31536000, immutable"}
        )

    # Tier 2: Persistent Disk Cache Check. File I/O is run in a worker thread so it
    # can't stall the single event loop the rest of the app's requests share.
    data = await asyncio.to_thread(_read_file_bytes, cache_path)
    if data is not None:
        _remember_thumb(cache_key, data)
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=31536000, immutable"}
        )

    # Tier 3: Uncached Image Fetch & Processing
    image_bytes = None
    if url.startswith("http://") or url.startswith("https://"):
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                image_bytes = await _fetch_capped(client, url)
        except Exception as e:
            logging.warning(f"imgproxy remote fetch failed for {url}: {e}")
    else:
        image_bytes = await asyncio.to_thread(_read_file_bytes, local_image)

    if not image_bytes:
        raise HTTPException(status_code=404, detail="Image not found or failed to load")

    try:
        # Pillow's decode/resize/encode is CPU-bound and was previously running
        # directly on the event loop - a single large image (e.g. a 4K backdrop)
        # could block every other in-flight request for its whole duration. Run
        # it (and the resulting disk-cache write) in a worker thread instead.
        thumb_bytes = await asyncio.to_thread(_resize_and_cache_thumbnail, image_bytes, w, h, cache_path)

        _remember_thumb(cache_key, thumb_bytes)

        return Response(
            content=thumb_bytes,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=31536000, immutable"}
        )
    except Exception as e:
        logging.error(f"imgproxy processing failed for {url}: {e}")
        raise HTTPException(status_code=500, detail="Failed to process image")

@router.get("/serve-local-art")
@router.head("/serve-local-art")
async def serve_local_art(path: Optional[str] = None, ref: Optional[str] = None):
    """
    Serves a local image file safely from the filesystem with browser Cache-Control headers.
    """
    if ref:
        path = _open_art_ref(ref)
    if not path:
        raise HTTPException(status_code=404, detail="Image file not found")

    ext = os.path.splitext(path)[1].lower()
    if ext not in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
        raise HTTPException(status_code=400, detail="Invalid image extension")

    safe = _core._resolved_allowed_image_path(path)
    if not safe:
        raise HTTPException(status_code=404, detail="Image file not found")

    return _core.FileResponse(safe, headers={"Cache-Control": "public, max-age=31536000, immutable"})

def _build_title_candidates(title: str, path: Optional[str] = None) -> Tuple[List[str], Optional[int]]:
    """
    Builds a list of title candidates and extracts potential release year from file path or title.
    Handles dot variations (e.g. 'G I Jane' -> 'G.I. Jane'), folder names, and file stems.
    """
    import re
    from pathlib import Path

    candidates = []
    extracted_year = None

    # 1. Extract year
    year_match = re.search(r'\b(19\d{2}|20\d{2})\b', f"{title} {path or ''}")
    if year_match:
        extracted_year = int(year_match.group(1))

    # 2. Path folder & stem extraction
    if path:
        try:
            p = Path(path)
            folder_name = p.parent.name
            if folder_name and folder_name.lower() not in ["movies", "tvshows", "media", "mnt", "downloads", "download", "volume1"]:
                clean_folder = re.sub(r'\(?((?:19|20)\d{2})\)?', '', folder_name).strip(" -._()")
                if clean_folder and clean_folder not in candidates:
                    candidates.append(clean_folder)

            stem = p.stem
            clean_stem = re.sub(r'\(?((?:19|20)\d{2})\)?', '', stem).strip(" -._()")
            clean_stem = re.sub(r'\b(4K|2160p|1080p|720p|480p|HDTV|WEB-?DL|WEBRip|BluRay|REMUX|x264|x265|HEVC|AAC|DTS|AC3)\b', '', clean_stem, flags=re.I).strip(" -._()")
            if clean_stem and clean_stem not in candidates:
                candidates.append(clean_stem)
        except Exception:
            pass

    clean_title = title.strip() if title else ""
    if clean_title and clean_title not in candidates:
        candidates.append(clean_title)

    # 3. Dot insertion variations: "G I Jane" -> "G.I. Jane"
    dot_var1 = re.sub(r'\b([A-Za-z])\s+([A-Za-z])\b', r'\1.\2.', clean_title)
    if dot_var1 and dot_var1 not in candidates:
        candidates.append(dot_var1)

    dot_var2 = re.sub(r'\b([A-Za-z])\s+([A-Za-z])\b', r'\1\2', clean_title)
    if dot_var2 and dot_var2 not in candidates:
        candidates.append(dot_var2)

    # 4. Dot removal variation: "G.I. Jane" -> "G I Jane"
    space_var = re.sub(r'\.', ' ', clean_title)
    space_var = re.sub(r'\s+', ' ', space_var).strip()
    if space_var and space_var not in candidates:
        candidates.append(space_var)

    return candidates, extracted_year

@router.get("/artwork")
async def get_media_artwork(
    title: str = Query(..., min_length=1),
    type: str = Query("movie", description="'movie' or 'tv'"),
    tmdb_id: Optional[int] = None,
    tvdb_id: Optional[int] = None,
    path: Optional[str] = None,
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(get_current_active_user)
):
    """
    Fetches rich movie/TV artwork (posters, backdrops, clearlogos, banners) with strict cache-first pipeline:
    - Tier 1: Fast In-Memory cache (0ms instant response)
    - Tier 2: Persistent ArtworkCache database table
    - Tier 3: Local filesystem directory artwork scan (poster.jpg, backdrop.jpg, logo.png, etc.)
    - Tier 4: External API lookup (Fanart.tv / Arr fallback) -> Saves result to cache
    """
    clean_title = title.strip()
    media_type = type.lower() if type in ["movie", "tv"] else "movie"
    cache_key = f"{media_type}:{clean_title.lower()}"

    # Tier 1: Fast In-Memory Cache Check (0ms instant response)
    if cache_key in _core.IN_MEMORY_ARTWORK_CACHE:
        return {
            "title": clean_title,
            "type": media_type,
            "artwork": await _hide_local_paths(db, user, _core.IN_MEMORY_ARTWORK_CACHE[cache_key]),
            "cached": True,
            "cache_tier": "memory"
        }

    # Tier 2: Persistent Database Cache Check
    db_cache_res = await db.execute(select(ArtworkCache).where(ArtworkCache.cache_key == cache_key))
    cached_db_item = db_cache_res.scalar_one_or_none()

    if cached_db_item:
        artwork_dict = {
            "poster": cached_db_item.poster_url,
            "background": cached_db_item.background_url,
            "logo": cached_db_item.logo_url,
            "banner": cached_db_item.banner_url,
            "source": cached_db_item.source
        }
        _core.IN_MEMORY_ARTWORK_CACHE[cache_key] = artwork_dict
        return {
            "title": clean_title,
            "type": media_type,
            "artwork": await _hide_local_paths(db, user, artwork_dict),
            "cached": True,
            "cache_tier": "database"
        }

    # Tier 3: Local Filesystem Artwork Scan (Check local disk for poster.jpg, fanart.jpg, logo.png)
    local_query = select(MediaItem).where(
        or_(
            MediaItem.title.ilike(clean_title),
            MediaItem.path.ilike(f"%/{clean_title}/%")
        )
    ).limit(1)
    local_match = (await db.execute(local_query)).scalar_one_or_none()

    if local_match:
        local_art = _core.find_local_artwork(local_match.path)
        if local_art["poster"] or local_art["background"] or local_art["logo"]:
            local_dict = {
                "poster": f"/api/v1/integrations/serve-local-art?path={quote(local_art['poster'])}" if local_art["poster"] else None,
                "background": f"/api/v1/integrations/serve-local-art?path={quote(local_art['background'])}" if local_art["background"] else None,
                "logo": f"/api/v1/integrations/serve-local-art?path={quote(local_art['logo'])}" if local_art["logo"] else None,
                "banner": f"/api/v1/integrations/serve-local-art?path={quote(local_art['banner'])}" if local_art["banner"] else None,
                "source": "local disk"
            }
            _core.IN_MEMORY_ARTWORK_CACHE[cache_key] = local_dict
            try:
                new_cache_entry = ArtworkCache(
                    cache_key=cache_key,
                    title=clean_title,
                    media_type=media_type,
                    poster_url=local_dict["poster"],
                    background_url=local_dict["background"],
                    logo_url=local_dict["logo"],
                    banner_url=local_dict["banner"],
                    source="local disk"
                )
                db.add(new_cache_entry)
                await db.commit()
            except Exception as e:
                _core.logger.warning(f"Failed to persist local-disk artwork cache entry for '{cache_key}': {e}")
                await db.rollback()
            return {
                "title": clean_title,
                "type": media_type,
                "artwork": await _hide_local_paths(db, user, local_dict),
                "cached": True,
                "cache_tier": "local_disk"
            }

    # Tier 4: External API Lookup (Fanart.tv / Arr fallback)
    fanart_res = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == "fanart"))
    fanart_cfg = fanart_res.scalar_one_or_none()

    artwork = {"poster": None, "background": None, "logo": None, "banner": None, "source": None}

    if fanart_cfg and fanart_cfg.enabled and fanart_cfg.api_key_encrypted:
        client = _core.FanartClient(fanart_cfg.api_url, fanart_cfg.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
        target_id = tmdb_id if media_type == "movie" else tvdb_id

        if not target_id:
            arr_service = "radarr" if media_type == "movie" else "sonarr"
            arr_res = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == arr_service))
            arr_cfg = arr_res.scalar_one_or_none()

            if arr_cfg and arr_cfg.enabled:
                if media_type == "movie":
                    rc = _core.RadarrClient(arr_cfg.api_url, arr_cfg.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
                    matches = await rc.search_movies(clean_title)
                    if matches:
                        target_id = str(matches[0].get("tmdbId", ""))
                        for img in matches[0].get("images", []):
                            if img.get("coverType") == "poster" and img.get("remoteUrl"):
                                artwork["poster"] = img.get("remoteUrl")
                            elif img.get("coverType") == "fanart" and img.get("remoteUrl"):
                                artwork["background"] = img.get("remoteUrl")
                else:
                    sc = _core.SonarrClient(arr_cfg.api_url, arr_cfg.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
                    matches = await sc.search_series(clean_title)
                    if matches:
                        target_id = str(matches[0].get("tvdbId", ""))
                        for img in matches[0].get("images", []):
                            if img.get("coverType") == "poster" and img.get("remoteUrl"):
                                artwork["poster"] = img.get("remoteUrl")
                            elif img.get("coverType") == "fanart" and img.get("remoteUrl"):
                                artwork["background"] = img.get("remoteUrl")

        if target_id:
            if media_type == "movie":
                raw_fanart = await client.get_movie_images(target_id)
            else:
                raw_fanart = await client.get_tv_images(target_id)

            extracted = client.extract_best_artwork(raw_fanart, media_type=media_type)
            if any(extracted.values()):
                if extracted.get("poster"): artwork["poster"] = extracted["poster"]
                if extracted.get("background"): artwork["background"] = extracted["background"]
                if extracted.get("logo"): artwork["logo"] = extracted["logo"]
                if extracted.get("banner"): artwork["banner"] = extracted["banner"]
                artwork["source"] = "fanart.tv"

    if not artwork["poster"] or not artwork["background"]:
        arr_service = "radarr" if media_type == "movie" else "sonarr"
        arr_res = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == arr_service))
        arr_cfg = arr_res.scalar_one_or_none()

        if arr_cfg and arr_cfg.enabled:
            if media_type == "movie":
                rc = _core.RadarrClient(arr_cfg.api_url, arr_cfg.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
                matches = await rc.search_movies(clean_title)
                if matches and matches[0].get("images"):
                    for img in matches[0]["images"]:
                        if not artwork["poster"] and img.get("coverType") == "poster" and img.get("remoteUrl"):
                            artwork["poster"] = img["remoteUrl"]
                        if not artwork["background"] and img.get("coverType") == "fanart" and img.get("remoteUrl"):
                            artwork["background"] = img["remoteUrl"]
                    artwork["source"] = artwork["source"] or "radarr"
            else:
                sc = _core.SonarrClient(arr_cfg.api_url, arr_cfg.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
                matches = await sc.search_series(clean_title)
                if matches and matches[0].get("images"):
                    for img in matches[0]["images"]:
                        if not artwork["poster"] and img.get("coverType") == "poster" and img.get("remoteUrl"):
                            artwork["poster"] = img["remoteUrl"]
                        if not artwork["background"] and img.get("coverType") == "fanart" and img.get("remoteUrl"):
                            artwork["background"] = img["remoteUrl"]
                    artwork["source"] = artwork["source"] or "sonarr"

    # A caller-supplied id may not belong to this title, so never cache it under the title.
    if tmdb_id is None and tvdb_id is None:
        _core.IN_MEMORY_ARTWORK_CACHE[cache_key] = artwork

        # Persist in ArtworkCache database table
        try:
            new_cache_entry = ArtworkCache(
                cache_key=cache_key,
                title=clean_title,
                media_type=media_type,
                poster_url=artwork["poster"],
                background_url=artwork["background"],
                logo_url=artwork["logo"],
                banner_url=artwork["banner"],
                source=artwork["source"]
            )
            db.add(new_cache_entry)
            await db.commit()
        except Exception as e:
            _core.logger.warning(f"Failed to persist artwork cache entry for '{cache_key}': {e}")
            await db.rollback()

    return {
        "title": clean_title,
        "type": media_type,
        "artwork": artwork,
        "cached": False,
        "cache_tier": "api"
    }

def _same_title(first: str, second: str) -> bool:
    """Equal apart from case, spacing and punctuation."""
    return re.sub(r"\W+", "", first.casefold()) == re.sub(r"\W+", "", second.casefold())


@router.get("/metadata")
async def get_media_metadata(
    title: str = Query(..., min_length=1),
    type: str = Query("movie", description="'movie' or 'tv'"),
    # Plain (non-Query) defaults here so this route function's real default value is
    # `None`, not a FastAPI Query sentinel object - _populate_media_details and tests
    # call this (and _get_media_metadata_impl) directly in Python, bypassing FastAPI's
    # dependency injection, and used to need an isinstance/hasattr hack to cope with that.
    year: Optional[int] = None,
    tmdb_id: Optional[int] = None,
    path: Optional[str] = None,
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(get_current_active_user)
):
    result = await _get_media_metadata_impl(
        title, type, year, tmdb_id, path, db,
        caller_hints=any(hint is not None for hint in (year, tmdb_id, path)))
    result = {**result, "metadata": dict(result["metadata"])}  # the original is cached
    await _core.redact_requesters(db, user, [result["metadata"]])
    return result

async def _get_media_metadata_impl(
    title: str,
    type: str,
    year: Optional[int],
    tmdb_id: Optional[int],
    path: Optional[str],
    db: AsyncSession,
    caller_hints: bool = False
) -> Dict[str, Any]:
    """
    Metadata lookup pipeline adhering to:
    1. Check requests mappings
    2. Tier 1: Check In-Memory Cache (0ms response)
    3. Tier 2: Check Database Table (MetadataCache)
    4. Tier 3: Fetch via TMDb API -> Save to DB & Cache -> Return

    Plain internal function (not a FastAPI route) so it can be called directly from
    _populate_media_details with real Python values, not just from the /metadata route.
    """
    tmdb_req_map, tvdb_req_map, title_req_map = await _core._get_request_user_mappings(db)

    clean_title = title.strip()
    media_type = type.lower() if type in ["movie", "tv"] else "movie"
    cache_key = f"{media_type}:{clean_title.lower()}"

    # Tier 1: Check In-Memory Cache (skip if cached entry is empty/failed)
    if cache_key in _core.IN_MEMORY_METADATA_CACHE:
        cached_mem = _core.IN_MEMORY_METADATA_CACHE[cache_key]
        if cached_mem.get("tmdb_id") or cached_mem.get("rating") or cached_mem.get("overview"):
            tid = cached_mem.get("tmdb_id")
            cached_mem["requested_by"] = tmdb_req_map.get(tid) if tid else title_req_map.get(clean_title.lower())
            return {
                "title": clean_title,
                "type": media_type,
                "metadata": cached_mem,
                "cached": True,
                "cache_tier": "memory"
            }

    # Tier 2: Check Database Table (MetadataCache)
    db_res = await db.execute(select(MetadataCache).where(MetadataCache.cache_key == cache_key))
    cached_db_item = db_res.scalar_one_or_none()

    if cached_db_item and (cached_db_item.tmdb_id or cached_db_item.rating or cached_db_item.overview):
        meta_dict = {
            "tmdb_id": cached_db_item.tmdb_id,
            "title": cached_db_item.title,
            "overview": cached_db_item.overview,
            "release_date": cached_db_item.release_date,
            "rating": cached_db_item.rating,
            "vote_count": cached_db_item.vote_count,
            "genres": json.loads(cached_db_item.genres_json) if cached_db_item.genres_json else [],
            "cast": json.loads(cached_db_item.cast_json) if cached_db_item.cast_json else [],
            "trailer_url": None,
            "runtime": cached_db_item.runtime_minutes,
            "poster_path": cached_db_item.poster_path,
            "backdrop_path": cached_db_item.backdrop_path,
            "status": cached_db_item.status,
            "source": cached_db_item.source,
            "requested_by": cached_db_item.requested_by
        }
        # Check MovieCastCache for detailed cast and trailer URL
        if cached_db_item.tmdb_id:
            cast_res = await db.execute(select(MovieCastCache).where(MovieCastCache.tmdb_id == cached_db_item.tmdb_id))
            cast_row = cast_res.scalar_one_or_none()
            if cast_row:
                meta_dict["cast"] = json.loads(cast_row.cast_json) if cast_row.cast_json else []
                meta_dict["trailer_url"] = cast_row.trailer_url

        tid = cached_db_item.tmdb_id
        meta_dict["requested_by"] = tmdb_req_map.get(tid) if tid else title_req_map.get(clean_title.lower())
        _core.IN_MEMORY_METADATA_CACHE[cache_key] = meta_dict
        return {
            "title": clean_title,
            "type": media_type,
            "metadata": meta_dict,
            "cached": True,
            "cache_tier": "database"
        }

    # Tier 3: Fetch via TMDb API using title candidates and year extraction
    candidates, extracted_year = _core._build_title_candidates(clean_title, path)
    query_year = year or extracted_year

    tmdb_res = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == "tmdb"))
    tmdb_cfg = tmdb_res.scalar_one_or_none()

    meta_dict = {
        "tmdb_id": None,
        "title": clean_title,
        "overview": None,
        "release_date": None,
        "rating": None,
        "vote_count": None,
        "genres": [],
        "cast": [],
        "runtime": None,
        "poster_path": None,
        "backdrop_path": None,
        "status": None,
        "source": "none"
    }

    if tmdb_cfg and tmdb_cfg.enabled and tmdb_cfg.api_key_encrypted:
        client = _core.TMDbClient(tmdb_cfg.api_url, tmdb_cfg.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
        
        target_tmdb_id = tmdb_id
        if not target_tmdb_id:
            for cand in candidates:
                if media_type == "movie":
                    search_results = await client.search_movie(cand, year=query_year)
                    if not search_results and query_year:
                        search_results = await client.search_movie(cand, year=None)
                else:
                    search_results = await client.search_tv(cand, year=query_year)
                    if not search_results and query_year:
                        search_results = await client.search_tv(cand, year=None)
                
                if search_results:
                    target_tmdb_id = search_results[0].get("id")
                    break

        if target_tmdb_id:
            if media_type == "movie":
                details = await client.get_movie_details(target_tmdb_id)
            else:
                details = await client.get_tv_details(target_tmdb_id)

            if details:
                genres = [g.get("name") for g in details.get("genres", []) if g.get("name")]
                cast_trailer_res = await _core._get_cast_and_trailer(client, [target_tmdb_id], db, media_type=media_type)
                cast_trail = cast_trailer_res.get(target_tmdb_id)
                cast_details = cast_trail.get("cast") if cast_trail else []
                trailer_url = cast_trail.get("trailer_url") if cast_trail else None
                
                poster = f"https://image.tmdb.org/t/p/w500{details.get('poster_path')}" if details.get('poster_path') else None
                backdrop = f"https://image.tmdb.org/t/p/original{details.get('backdrop_path')}" if details.get('backdrop_path') else None

                meta_dict = {
                    "tmdb_id": details.get("id"),
                    "title": details.get("title") or details.get("name") or clean_title,
                    "overview": details.get("overview"),
                    "release_date": details.get("release_date") or details.get("first_air_date"),
                    "rating": round(details.get("vote_average", 0.0), 1) if details.get("vote_average") else None,
                    "vote_count": details.get("vote_count"),
                    "genres": genres,
                    "cast": cast_details,
                    "trailer_url": trailer_url,
                    "runtime": details.get("runtime") or (details.get("episode_run_time")[0] if details.get("episode_run_time") else None),
                    "poster_path": poster,
                    "backdrop_path": backdrop,
                    "status": details.get("status"),
                    "source": "tmdb"
                }

    tid = meta_dict.get("tmdb_id")
    meta_dict["requested_by"] = tmdb_req_map.get(tid) if tid else title_req_map.get(clean_title.lower())

    # A caller's id, year or path can point at another title: never cache that under this one.
    if caller_hints and not _same_title(meta_dict["title"], clean_title):
        return {"title": clean_title, "type": media_type, "metadata": meta_dict,
                "cached": False, "cache_tier": "tmdb_api"}

    # Save to In-Memory Cache
    _core.IN_MEMORY_METADATA_CACHE[cache_key] = meta_dict

    # Upsert to Database Table (overwrite previous empty entry if exists)
    try:
        cast_names = [c["name"] for c in meta_dict["cast"]] if isinstance(meta_dict["cast"], list) and meta_dict["cast"] and isinstance(meta_dict["cast"][0], dict) else meta_dict["cast"]
        if cached_db_item:
            cached_db_item.title = meta_dict["title"]
            cached_db_item.tmdb_id = meta_dict["tmdb_id"]
            cached_db_item.overview = meta_dict["overview"]
            cached_db_item.release_date = meta_dict["release_date"]
            cached_db_item.rating = meta_dict["rating"]
            cached_db_item.vote_count = meta_dict["vote_count"]
            cached_db_item.genres_json = json.dumps(meta_dict["genres"])
            cached_db_item.cast_json = json.dumps(cast_names)
            cached_db_item.runtime_minutes = meta_dict["runtime"]
            cached_db_item.poster_path = meta_dict["poster_path"]
            cached_db_item.backdrop_path = meta_dict["backdrop_path"]
            cached_db_item.status = meta_dict["status"]
            cached_db_item.source = meta_dict["source"]
            cached_db_item.requested_by = meta_dict.get("requested_by")
            cached_db_item.updated_at = datetime.utcnow()
        else:
            new_entry = MetadataCache(
                cache_key=cache_key,
                title=meta_dict["title"],
                media_type=media_type,
                tmdb_id=meta_dict["tmdb_id"],
                overview=meta_dict["overview"],
                release_date=meta_dict["release_date"],
                rating=meta_dict["rating"],
                vote_count=meta_dict["vote_count"],
                genres_json=json.dumps(meta_dict["genres"]),
                cast_json=json.dumps(cast_names),
                runtime_minutes=meta_dict["runtime"],
                poster_path=meta_dict["poster_path"],
                backdrop_path=meta_dict["backdrop_path"],
                status=meta_dict["status"],
                source=meta_dict["source"],
                requested_by=meta_dict.get("requested_by")
            )
            db.add(new_entry)
        await db.commit()
    except Exception as e:
        _core.logger.warning(f"Failed to persist metadata cache entry for '{cache_key}': {e}")
        await db.rollback()

    return {
        "title": clean_title,
        "type": media_type,
        "metadata": meta_dict,
        "cached": False,
        "cache_tier": "tmdb_api"
    }

@router.get("/episode-metadata")
async def get_tv_episode_metadata(
    show_title: str = Query(..., min_length=1),
    season: int = Query(..., ge=0),
    episode: int = Query(..., ge=0),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Fetches TV Episode metadata (episode title, overview, air_date, rating, still thumbnail) with multi-tier caching.
    """
    clean_show = show_title.strip()
    cache_key = f"episode:{clean_show.lower()}:s{season}:e{episode}"

    # Tier 1: Fast In-Memory Cache
    if cache_key in _core.IN_MEMORY_METADATA_CACHE:
        return {
            "show_title": clean_show,
            "season": season,
            "episode": episode,
            "metadata": _core.IN_MEMORY_METADATA_CACHE[cache_key],
            "cached": True,
            "cache_tier": "memory"
        }

    # Tier 2: Persistent DB Cache
    db_res = await db.execute(select(MetadataCache).where(MetadataCache.cache_key == cache_key))
    cached_db_item = db_res.scalar_one_or_none()
    if cached_db_item:
        meta_dict = {
            "title": cached_db_item.title,
            "overview": cached_db_item.overview,
            "release_date": cached_db_item.release_date,
            "rating": cached_db_item.rating,
            "poster_path": cached_db_item.poster_path,
            "source": cached_db_item.source
        }
        _core.IN_MEMORY_METADATA_CACHE[cache_key] = meta_dict
        return {
            "show_title": clean_show,
            "season": season,
            "episode": episode,
            "metadata": meta_dict,
            "cached": True,
            "cache_tier": "database"
        }

    # Tier 3: Fetch via TMDb API
    tmdb_res = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == "tmdb"))
    tmdb_cfg = tmdb_res.scalar_one_or_none()

    meta_dict = {"title": None, "overview": None, "release_date": None, "rating": None, "poster_path": None, "source": "none"}

    if tmdb_cfg and tmdb_cfg.enabled and tmdb_cfg.api_key_encrypted:
        client = _core.TMDbClient(tmdb_cfg.api_url, tmdb_cfg.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
        shows = await client.search_tv(clean_show)
        if shows:
            show_id = shows[0].get("id")
            ep_details = await client.get_tv_episode_details(show_id, season, episode)
            if ep_details:
                still_path = f"https://image.tmdb.org/t/p/w500{ep_details.get('still_path')}" if ep_details.get("still_path") else None
                meta_dict = {
                    "title": ep_details.get("name"),
                    "overview": ep_details.get("overview"),
                    "release_date": ep_details.get("air_date"),
                    "rating": round(ep_details.get("vote_average", 0.0), 1) if ep_details.get("vote_average") else None,
                    "poster_path": still_path,
                    "source": "tmdb"
                }

    _core.IN_MEMORY_METADATA_CACHE[cache_key] = meta_dict
    try:
        new_entry = MetadataCache(
            cache_key=cache_key,
            title=meta_dict["title"] or clean_show,
            media_type="tv_episode",
            overview=meta_dict["overview"],
            release_date=meta_dict["release_date"],
            rating=meta_dict["rating"],
            poster_path=meta_dict["poster_path"],
            source=meta_dict["source"]
        )
        db.add(new_entry)
        await db.commit()
    except Exception as e:
        _core.logger.warning(f"Failed to persist episode metadata cache entry for '{cache_key}': {e}")
        await db.rollback()

    return {
        "show_title": clean_show,
        "season": season,
        "episode": episode,
        "metadata": meta_dict,
        "cached": False,
        "cache_tier": "tmdb_api"
    }
