"""Library/remote search and add-to-Radarr/Sonarr endpoints (split from integrations.py)."""
import re
import json
import asyncio
from datetime import datetime
from typing import Optional, Dict, Any
from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select, or_, delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from media_manager.database import get_async_db
from media_manager.models import IntegrationConfig, User, MediaItem, MetadataCache, AppLogEvent, Request
from media_manager import permissions as perm
from media_manager.web.api.auth import get_current_active_user, require_permission
from media_manager.web.services import request_status, request_policy

import logging
from media_manager.web.api import integrations as _core

logger = logging.getLogger("media_manager.web.api.integrations")

router = _core.router

class AddMediaRequest(BaseModel):
    type: str  # 'movie' or 'tv'
    media_data: Dict[str, Any]
    quality_profile_id: Optional[int] = None
    root_folder_path: Optional[str] = None
    language_profile_id: Optional[int] = None
    monitored: Optional[bool] = True
    search_now: Optional[bool] = True
    season_monitor: Optional[str] = None  # Sonarr: "all" or "firstSeason"

@router.get("/search")
async def search_media_local_and_remote(
    term: str = Query(..., min_length=2),
    type: str = Query("movie", description="'movie' or 'tv'"),
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(get_current_active_user)
):
    """
    Local-First Media Search:
    1. Checks local database for matching media items.
    2. If matching local files exist, returns local items.
    3. Queries Radarr (movies) or Sonarr (tv) ONLY for items NOT already in local library.
    """
    clean_term = term.strip()
    search_type = type.lower() if type in ["movie", "tv"] else "movie"

    # Auto-detect media type if term clearly indicates TV show (e.g., S01E02 or Season 1)
    if "season" in clean_term.lower() or "s0" in clean_term.lower() or "s1" in clean_term.lower() or "episode" in clean_term.lower():
        search_type = "tv"

    # Step 1: Search local inventory database
    role = user.get("role") if isinstance(user, dict) else getattr(user, "role", None)
    is_admin = role == "admin"
    # Host file paths are admin-only: non-admins match on title alone.
    title_match = MediaItem.title.ilike(f"%{clean_term}%")
    local_query = select(MediaItem).where(
        or_(title_match, MediaItem.path.ilike(f"%{clean_term}%")) if is_admin else title_match
    )
    if search_type in ["movie", "tv"]:
        local_query = local_query.where(MediaItem.media_type == search_type)

    local_result = await db.execute(local_query)
    local_items = local_result.scalars().all()

    formatted_local_items = [
        {
            "id": item.id,
            "title": item.title,
            **({"path": item.path} if is_admin else {}),
            "media_type": item.media_type,
            "resolution": item.resolution,
            "quality_score": item.quality_score,
            "size_bytes": item.size_bytes,
            "season": item.season,
            "episode": item.episode
        }
        for item in local_items
    ]

    # Retrieve library items to resolve tmdbId / tvdbId for local items
    library_items = []
    if formatted_local_items:
        try:
            if search_type == "movie":
                radarr_cfg = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == "radarr"))
                r_c = radarr_cfg.scalar_one_or_none()
                if r_c and r_c.enabled:
                    r_client = _core.RadarrClient(r_c.api_url, r_c.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
                    library_items = await asyncio.wait_for(
                        r_client.get_movies(),
                        timeout=_core.SEARCH_LIBRARY_IDS_TIMEOUT_SECONDS,
                    )
            else:
                sonarr_cfg = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == "sonarr"))
                s_c = sonarr_cfg.scalar_one_or_none()
                if s_c and s_c.enabled:
                    s_client = _core.SonarrClient(s_c.api_url, s_c.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
                    library_items = await asyncio.wait_for(
                        s_client.get_series(),
                        timeout=_core.SEARCH_LIBRARY_IDS_TIMEOUT_SECONDS,
                    )
        except Exception as e:
            _core.logger.warning(f"Failed to fetch library items for local search matching: {e}")

    def _norm_title(value):
        return re.sub(r"[\W_]+", "", (value or "").lower())

    # Owned titles: match remote results by id when the local item's id is known,
    # otherwise by exact normalized title. Never by substring (it hides franchises).
    local_owned_ids = set()
    local_titles_no_id = set()
    for lt in {item.title for item in local_items}:
        match = next((i for i in library_items if _norm_title(i.get("title")) == _norm_title(lt)), None)
        owned_id = None
        if match:
            owned_id = match.get("tmdbId") if search_type == "movie" else match.get("tvdbId")
        if owned_id:
            local_owned_ids.add(owned_id)
        else:
            local_titles_no_id.add(_norm_title(lt))
    remote_id_key = "tmdbId" if search_type == "movie" else "tvdbId"

    # Step 2: Query Radarr (for movies) or Sonarr (for TV shows) ONLY for missing items
    remote_results = []
    service_name = "radarr" if search_type == "movie" else "sonarr"

    result = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == service_name))
    config = result.scalar_one_or_none()

    if config and config.enabled:
        raw_remote = []
        try:
            if search_type == "movie":
                client = _core.RadarrClient(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
                raw_remote = await asyncio.wait_for(
                    client.search_movies(clean_term),
                    timeout=_core.SEARCH_REMOTE_TIMEOUT_SECONDS,
                )
            else:
                client = _core.SonarrClient(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
                raw_remote = await asyncio.wait_for(
                    client.search_series(clean_term),
                    timeout=_core.SEARCH_REMOTE_TIMEOUT_SECONDS,
                )
        except asyncio.TimeoutError:
            _core.logger.warning("Remote %s search timed out for %r", service_name, clean_term)
        except Exception as e:
            _core.logger.warning("Remote %s search failed for %r: %s", service_name, clean_term, e)

        # Filter out remote results that already exist in local library
        for remote in raw_remote[:20]:
            remote_id = remote.get(remote_id_key)
            exists_locally = bool(
                (remote_id and remote_id in local_owned_ids)
                or _norm_title(remote.get("title")) in local_titles_no_id
            )

            # ONLY return Radarr or Sonarr results if there ISN'T a local copy already
            if not exists_locally:
                remote_results.append(remote)

    # Step 3: Format final response cards
    processed_results = []

    # If local items exist, return local server results
    if formatted_local_items:
        local_grouped = {}
        for l_item in formatted_local_items:
            t_key = l_item["title"]
            if t_key not in local_grouped:
                local_grouped[t_key] = []
            local_grouped[t_key].append(l_item)

        for g_title, g_items in local_grouped.items():
            # Try to match the local title with Radarr / Sonarr library items
            matching_item = next((item for item in library_items if item.get("title", "").lower() == g_title.lower()), None)
            
            tmdb_id = matching_item.get("tmdbId") if matching_item and search_type == "movie" else None
            tvdb_id = matching_item.get("tvdbId") if matching_item and search_type == "tv" else None
            
            media_data = None
            if matching_item:
                media_data = {
                    "title": g_title,
                    "tmdbId": tmdb_id,
                    "tvdbId": tvdb_id
                }

            processed_results.append({
                "title": g_title,
                "type": search_type,
                "year": "Local",
                "overview": "Available on local server media inventory.",
                "status": "Available Locally",
                "in_local_library": True,
                "local_items": g_items,
                "media_data": media_data
            })

    tmdb_req_map, tvdb_req_map, _ = await _core._get_request_user_mappings(db)

    # Fetch library IDs to check if they are already added
    radarr_tmdb_ids = set()
    sonarr_tvdb_ids = set()
    try:
        radarr_tmdb_ids = await asyncio.wait_for(
            _core._get_radarr_tmdb_ids(db),
            timeout=_core.SEARCH_LIBRARY_IDS_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        _core.logger.warning("Radarr library ID lookup timed out during search")
    try:
        sonarr_tvdb_ids = await asyncio.wait_for(
            _core._get_sonarr_tvdb_ids(db),
            timeout=_core.SEARCH_LIBRARY_IDS_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        _core.logger.warning("Sonarr library ID lookup timed out during search")

    # Add Radarr / Sonarr results for missing items
    for remote in remote_results:
        if search_type == "movie":
            req_by = tmdb_req_map.get(remote.get("tmdbId"))
        else:
            req_by = tvdb_req_map.get(remote.get("tvdbId"))

        in_radarr = False
        in_sonarr = False
        if search_type == "movie":
            tmdb_id = remote.get("tmdbId")
            if tmdb_id and tmdb_id in radarr_tmdb_ids:
                in_radarr = True
        else:
            tvdb_id = remote.get("tvdbId")
            if tvdb_id and tvdb_id in sonarr_tvdb_ids:
                in_sonarr = True

        status = "in_radarr" if in_radarr else ("in_sonarr" if in_sonarr else "not_added")

        processed_results.append({
            "title": remote.get("title"),
            "type": search_type,
            "year": remote.get("year"),
            "overview": remote.get("overview") or "No overview available.",
            "status": status,
            "in_local_library": False,
            "local_items": [],
            "media_data": remote,
            "requested_by": req_by
        })

    if processed_results:
        try:
            await asyncio.wait_for(
                _core._populate_media_details(processed_results, db),
                timeout=_core.SEARCH_ENRICH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            _core.logger.warning(
                "Search enrichment timed out for %r (%s results); returning titles without extra metadata",
                clean_term,
                len(processed_results),
            )

    await _core.redact_requesters(db, user, processed_results)

    return {
        "term": term,
        "type": search_type,
        "service_queried": service_name,
        "has_local_matches": len(formatted_local_items) > 0,
        "local_count": len(formatted_local_items),
        "results": processed_results
    }

async def _resolve_add_defaults(client, service_name: str, quality_profile_id: Optional[int], root_folder_path: Optional[str]):
    """
    Fills in an unset quality profile / root folder using whatever Radarr/Sonarr already
    has configured, so the caller never has to supply a directory or profile manually.
    """
    if quality_profile_id is None:
        profiles = await client.get_profiles()
        if not profiles:
            raise HTTPException(status_code=400, detail=f"No quality profiles configured in {service_name.capitalize()}. Please set one up there first.")
        quality_profile_id = profiles[0].get("id")

    folders = await client.get_root_folders()
    if not folders:
        raise HTTPException(status_code=400, detail=f"No root folder configured in {service_name.capitalize()}. Please set one up there first.")
    if not root_folder_path:
        root_folder_path = folders[0].get("path")
    else:
        # Only accept a root folder the *arr already has; never an arbitrary path.
        allowed = {str(f.get("path") or "").rstrip("/") for f in folders}
        if root_folder_path.rstrip("/") not in allowed:
            raise HTTPException(status_code=400, detail=f"Unknown {service_name.capitalize()} root folder.")

    return quality_profile_id, root_folder_path

async def _resolve_language_profile_id(client: "SonarrClient", language_profile_id: Optional[int]) -> Optional[int]:
    """
    Fills in an unset language profile from whatever Sonarr already has configured.
    Sonarr v3 rejects series without a valid languageProfileId, while v4 dropped
    language profiles entirely (no endpoint), so a lookup failure just means "not
    applicable here" rather than an error worth surfacing.
    """
    if language_profile_id is not None:
        return language_profile_id
    try:
        profiles = await client.get_language_profiles()
    except Exception as e:
        _core.logger.warning(f"Sonarr get_language_profiles failed, omitting languageProfileId: {e}")
        return None
    return profiles[0].get("id") if profiles else None

async def _add_movie_via_radarr(
    client: _core.RadarrClient,
    movie_data: Dict[str, Any],
    monitored: bool,
    search_now: bool,
    quality_profile_id: Optional[int] = None,
    root_folder_path: Optional[str] = None
) -> Dict[str, Any]:
    """
    Adds a movie to Radarr, resolving an unset quality profile / root folder from
    what Radarr already has configured, and retrying as a search if it's already added.
    """
    quality_profile_id, root_folder_path = await _core._resolve_add_defaults(
        client, "radarr", quality_profile_id, root_folder_path
    )
    res = await client.add_movie(
        movie_data=movie_data,
        quality_profile_id=quality_profile_id,
        root_folder_path=root_folder_path,
        monitored=monitored,
        search_now=search_now
    )
    if not res.get("success") and "already been added" in str(res.get("error")):
        # Retrieve existing movie ID from Radarr
        movies = await client.get_movies()
        tmdb_id = movie_data.get("tmdbId")
        existing = next((m for m in movies if m.get("tmdbId") == tmdb_id), None)
        if existing:
            movie_id = existing.get("id")
            # Trigger search/redownload command
            cmd_res = await client.trigger_command("MoviesSearch", movieIds=[movie_id])
            if cmd_res.get("success"):
                return {"success": True, "message": f"Movie '{existing.get('title')}' is already in Radarr. Triggered search to download/redownload it."}
    return res

async def _add_series_via_sonarr(
    client: _core.SonarrClient,
    series_data: Dict[str, Any],
    monitored: bool,
    search_now: bool,
    quality_profile_id: Optional[int] = None,
    root_folder_path: Optional[str] = None,
    language_profile_id: Optional[int] = None,
    season_monitor: Optional[str] = None
) -> Dict[str, Any]:
    """
    Adds a series to Sonarr, resolving an unset quality profile / root folder / language
    profile from what Sonarr already has configured, and retrying as a search if it's
    already added.
    """
    quality_profile_id, root_folder_path = await _core._resolve_add_defaults(
        client, "sonarr", quality_profile_id, root_folder_path
    )
    language_profile_id = await _core._resolve_language_profile_id(client, language_profile_id)
    res = await client.add_series(
        series_data=series_data,
        quality_profile_id=quality_profile_id,
        root_folder_path=root_folder_path,
        language_profile_id=language_profile_id,
        monitored=monitored,
        search_now=search_now,
        season_monitor=season_monitor
    )
    if not res.get("success") and "already been added" in str(res.get("error")):
        # Retrieve existing series ID from Sonarr
        series_list = await client.get_series()
        tvdb_id = series_data.get("tvdbId")
        existing = next((s for s in series_list if s.get("tvdbId") == tvdb_id), None)
        if existing:
            series_id = existing.get("id")
            # Trigger search command for missing episodes
            cmd_res = await client.trigger_command("SeriesSearch", seriesId=series_id)
            if cmd_res.get("success"):
                return {"success": True, "message": f"Series '{existing.get('title')}' is already in Sonarr. Triggered search for missing episodes."}
    return res

def _add_succeeded(res: Dict[str, Any], service: str) -> bool:
    return bool(res.get("success") or f"already in {service}" in str(res.get("message", "")))


def _arr_id(res: Dict[str, Any]) -> Optional[int]:
    data = res.get("data") if isinstance(res, dict) else None
    return data.get("id") if isinstance(data, dict) else None


def _username_of(user) -> str:
    return getattr(user, "username", None) or (user.get("username") if isinstance(user, dict) else "Unknown")


async def _gate_request(db: AsyncSession, user, media_type: str) -> bool:
    """
    Enforce the quota (429) and report whether this user's request is auto-approved.
    False means: queue it as pending, do NOT touch Radarr/Sonarr.
    """
    await request_policy.enforce_quota(db, user, media_type)
    return perm.has_permission(user, perm.AUTO_APPROVE)


async def _validated_options(client, service_name: str, quality_profile_id: Optional[int],
                             root_folder_path: Optional[str]):
    """
    Check the requester's quality profile / root folder against what Radarr/Sonarr actually
    offers (the /add-options source): unknown values are a 400, unset ones take the *arr
    defaults. Returns (quality_profile_id, root_folder_path, quality_profile_name) so the
    approver sees exactly what will be added.
    """
    qp, root = await _core._resolve_add_defaults(client, service_name, quality_profile_id, root_folder_path)
    profiles = await client.get_profiles()
    match = next((p for p in profiles if p.get("id") == qp), None)
    if match is None:
        raise HTTPException(status_code=400, detail=f"Unknown {service_name.capitalize()} quality profile.")
    return qp, root, match.get("name")


def _arr_client(service_name: str, config):
    cls = _core.RadarrClient if service_name == "radarr" else _core.SonarrClient
    return cls(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)


async def _queue_pending(db: AsyncSession, user, media_type: str, title: str, payload: Dict[str, Any],
                         tmdb_id=None, tvdb_id=None, year=None) -> Dict[str, Any]:
    """Store a pending request (with its replay payload), log it, and build the API response."""
    row, outcome = await request_status.queue_pending_request(
        db, user, media_type, title, payload, tmdb_id=tmdb_id, tvdb_id=tvdb_id, year=year)
    if outcome == "pending":
        # Concurrent requests can both pass the pre-check; re-count with this row in the
        # transaction and roll everything back (the dependency rolls back on the 429) if over.
        await request_policy.enforce_quota(db, user, media_type, inserted=True)
    if outcome == "approved":
        await db.commit()
        return {"success": True, "status": "approved", "request_id": row.id,
                "message": f"You have already requested \"{title}\"."}
    username = _username_of(user)
    kind, ident = ("movie", f"TMDb: {tmdb_id}") if media_type == "movie" else ("TV show", f"TVDb: {tvdb_id}")
    msg = f"User '{username}' requested {kind} '{title}' ({ident}) - pending approval"
    _core.logger.info(f"[MEDIA_REQUEST] {msg}")
    ctx = {"username": username, "title": title, "status": "pending"}
    ctx["tmdb_id" if media_type == "movie" else "tvdb_id"] = tmdb_id if media_type == "movie" else tvdb_id
    db.add(AppLogEvent(level="INFO", event_tag="[MEDIA_REQUEST]", message=msg, context_json=json.dumps(ctx)))
    await db.commit()
    return {"success": True, "status": "pending", "request_id": row.id,
            "message": f"Request for \"{title}\" submitted. An admin needs to approve it before it is added."}


async def _reserve_request(db: AsyncSession, user, media_type: str, title: str, tmdb_id=None, tvdb_id=None):
    """
    Commit the requests row before the add, so concurrent adds count each other against
    the quota. Returns (row id, previous column values or None when the row is new), or
    None when another request just inserted this title (it is already counted).
    """
    tmdb_id, tvdb_id = request_status._int_or_none(tmdb_id), request_status._int_or_none(tvdb_id)
    key = request_status.dedupe_key(tmdb_id, tvdb_id, title)
    # A no-op write first: it serializes this user's adds, and it opens the transaction that the
    # savepoint below needs (pysqlite sends no BEGIN for SAVEPOINT, so releasing one would commit).
    await db.execute(update(User).where(User.id == user.id).values(id=User.id))
    row = (await db.execute(select(Request).where(
        Request.user_id == user.id, Request.media_type == media_type, Request.dedupe_key == key))).scalar_one_or_none()
    previous = None
    if row is None:
        row = Request(user_id=user.id, media_type=media_type, tmdb_id=tmdb_id, tvdb_id=tvdb_id,
                      dedupe_key=key, title=title[:255], requested_at=datetime.utcnow(), status="approved")
        try:
            async with db.begin_nested():
                db.add(row)
        except IntegrityError:
            return None
    else:
        previous = {"status": row.status, "requested_at": row.requested_at}
        if row.status != "approving":  # an admin's approval is in flight: leave its claim alone
            row.status, row.requested_at = "approved", datetime.utcnow()
        await db.flush()
    await request_policy.enforce_quota(db, user, media_type, inserted=True)  # 429 rolls back
    await db.commit()
    return row.id, previous


async def _release_request(db: AsyncSession, hold) -> None:
    row_id, previous = hold
    await db.rollback()
    if previous and previous["status"] == "approving":
        return  # nothing was changed, and the approval may have finished since
    if previous is None:
        await db.execute(delete(Request).where(Request.id == row_id))
    else:
        await db.execute(update(Request).where(Request.id == row_id).values(**previous))
    await db.commit()


async def _reserved_add(db: AsyncSession, user, media_type: str, title: str, add,
                        tmdb_id=None, tvdb_id=None, request_row_id: Optional[int] = None) -> Dict[str, Any]:
    """Run `add` under a reservation. Approval replays already own a row."""
    if request_row_id is not None or not getattr(user, "id", None):
        return await add()
    hold = await _reserve_request(db, user, media_type, title, tmdb_id=tmdb_id, tvdb_id=tvdb_id)
    try:
        res = await add()
    except BaseException:
        if hold:
            await _release_request(db, hold)
        raise
    if hold and not _add_succeeded(res, "Radarr" if media_type == "movie" else "Sonarr"):
        await _release_request(db, hold)
    return res


def _drop_staff_only_options(req, user) -> None:
    """Quality profile and search_now are request-staff choices; everyone else gets the defaults."""
    if not perm.has_permission(user, perm.MANAGE_REQUESTS):
        req.quality_profile_id = None
        req.search_now = True


@router.post("/add")
async def add_media_to_arr(
    req: AddMediaRequest,
    user: User = Depends(require_permission(perm.ADD)),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Adds a movie or show directly into Radarr or Sonarr with profile and root folder.
    Users without AUTO_APPROVE get a pending request instead (replayed on approval).
    """
    _drop_staff_only_options(req, user)
    media_type = "movie" if req.type == "movie" else "tv"
    auto_approved = await _gate_request(db, user, media_type)
    service_name = "radarr" if media_type == "movie" else "sonarr"
    result = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == service_name))
    config = result.scalar_one_or_none()
    if not config or not config.enabled:
        raise HTTPException(status_code=400, detail=f"{service_name.capitalize()} is not configured.")
    md = req.media_data or {}
    client = _arr_client(service_name, config)
    # Never trust the client's title/id pairing: re-derive the title from the server-side lookup.
    if media_type == "movie":
        ident = request_status._int_or_none(md.get("tmdbId"))
        data = await client.lookup_movie_by_tmdb_id(ident) if ident else None
    else:
        ident = request_status._int_or_none(md.get("tvdbId"))
        data = await client.lookup_series_by_tvdb_id(ident) if ident else None
    if not ident:
        raise HTTPException(status_code=400, detail="A TMDb (movie) or TVDb (show) id is required.")
    if not data:
        raise HTTPException(status_code=404, detail=f"Could not find this title via {service_name.capitalize()}'s lookup service.")
    title = str(data.get("title") or "Unknown")
    ids = {"tmdb_id": ident} if media_type == "movie" else {"tvdb_id": ident}
    if not auto_approved:
        qp, root, qp_name = await _validated_options(client, service_name, req.quality_profile_id, req.root_folder_path)
        payload = {
            "endpoint": "add", "type": req.type, "media_data": data, "quality_profile_id": qp,
            "root_folder_path": root, "language_profile_id": req.language_profile_id,
            "monitored": req.monitored, "search_now": req.search_now, "season_monitor": req.season_monitor,
            "display": {"root_folder_path": root, "quality_profile_id": qp, "quality_profile_name": qp_name,
                        "monitored": req.monitored, "search_now": req.search_now, "season_monitor": req.season_monitor},
        }
        return await _queue_pending(db, user, media_type, title, payload, year=data.get("year"), **ids)
    req.media_data = {**data, "title": title}
    return await _reserved_add(db, user, media_type, title, lambda: _execute_add_media(req, user, db), **ids)


async def _execute_add_media(req: AddMediaRequest, user, db: AsyncSession, request_row_id: Optional[int] = None):
    """The actual add into Radarr/Sonarr plus request bookkeeping (also the approval replay)."""
    service_name = "radarr" if req.type == "movie" else "sonarr"
    result = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == service_name))
    config = result.scalar_one_or_none()

    if not config or not config.enabled:
        raise HTTPException(status_code=400, detail=f"{service_name.capitalize()} is not configured.")

    if req.type == "movie":
        client = _core.RadarrClient(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
        res = await _core._add_movie_via_radarr(
            client, req.media_data, req.monitored, req.search_now,
            req.quality_profile_id, req.root_folder_path
        )
        if res.get("success") or "already in Radarr" in res.get("message", ""):
            title = req.media_data.get("title", "Unknown Movie")
            tmdb_id = req.media_data.get("tmdbId", "Unknown")
            username = getattr(user, "username", None) or (user.get("username") if isinstance(user, dict) else "Unknown")
            msg = f"User '{username}' requested movie '{title}' (TMDb: {tmdb_id}) via Radarr"
            _core.logger.info(f"[MEDIA_REQUEST] {msg}")
            db.add(AppLogEvent(
                level="INFO",
                event_tag="[MEDIA_REQUEST]",
                message=msg,
                context_json=json.dumps({"username": username, "tmdb_id": tmdb_id, "title": title})
            ))
            await request_status.record_request(db, user, "movie", title, tmdb_id=tmdb_id,
                                                arr_id=_arr_id(res), row_id=request_row_id)
            try:
                cache_key = f"{req.type}:{title.lower().strip()}"
                meta_res = await db.execute(select(MetadataCache).where(MetadataCache.cache_key == cache_key))
                cached = meta_res.scalar_one_or_none()
                if cached:
                    cached.requested_by = username
                else:
                    db.add(MetadataCache(
                        cache_key=cache_key,
                        title=title,
                        media_type=req.type,
                        requested_by=username,
                        source="none"
                    ))
            except Exception as e:
                _core.logger.warning(f"Failed to update MetadataCache requested_by: {e}")
            await db.commit()
            _core.IN_MEMORY_RADARR_LIBRARY_CACHE.clear()
        return res
    else:
        client = _core.SonarrClient(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
        res = await _add_series_via_sonarr(
            client, req.media_data, req.monitored, req.search_now,
            req.quality_profile_id, req.root_folder_path, req.language_profile_id,
            season_monitor=req.season_monitor
        )

        if res.get("success") or "already in Sonarr" in res.get("message", ""):
            title = req.media_data.get("title", "Unknown Show")
            tvdb_id = req.media_data.get("tvdbId", "Unknown")
            username = getattr(user, "username", None) or (user.get("username") if isinstance(user, dict) else "Unknown")
            msg = f"User '{username}' requested TV show '{title}' (TVDb: {tvdb_id}) via Sonarr"
            _core.logger.info(f"[MEDIA_REQUEST] {msg}")
            db.add(AppLogEvent(
                level="INFO",
                event_tag="[MEDIA_REQUEST]",
                message=msg,
                context_json=json.dumps({"username": username, "tvdb_id": tvdb_id, "title": title})
            ))
            await request_status.record_request(db, user, "tv", title, tvdb_id=tvdb_id,
                                                arr_id=_arr_id(res), row_id=request_row_id)
            try:
                cache_key = f"{req.type}:{title.lower().strip()}"
                meta_res = await db.execute(select(MetadataCache).where(MetadataCache.cache_key == cache_key))
                cached = meta_res.scalar_one_or_none()
                if cached:
                    cached.requested_by = username
                else:
                    db.add(MetadataCache(
                        cache_key=cache_key,
                        title=title,
                        media_type=req.type,
                        requested_by=username,
                        source="none"
                    ))
            except Exception as e:
                _core.logger.warning(f"Failed to update MetadataCache requested_by: {e}")
            await db.commit()
            _core.IN_MEMORY_SONARR_LIBRARY_CACHE.clear()
        return res

class SearchTriggerRequest(BaseModel):
    type: str  # "movie" or "show"
    tmdb_id: Optional[int] = None
    tvdb_id: Optional[int] = None

@router.post("/search-trigger")
async def trigger_media_search(
    req: SearchTriggerRequest,
    user: User = Depends(require_permission(perm.MANAGE_REQUESTS)),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Triggers a search command on Radarr or Sonarr for an already added media item.
    """
    service_name = "radarr" if req.type == "movie" else "sonarr"
    result = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == service_name))
    config = result.scalar_one_or_none()

    if not config or not config.enabled:
        raise HTTPException(status_code=400, detail=f"{service_name.capitalize()} is not configured.")

    if req.type == "movie":
        if not req.tmdb_id:
            raise HTTPException(status_code=400, detail="tmdb_id is required for movie search trigger.")
        client = _core.RadarrClient(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
        movies = await client.get_movies()
        existing = next((m for m in movies if m.get("tmdbId") == req.tmdb_id), None)
        if not existing:
            raise HTTPException(status_code=404, detail="Movie not found in Radarr.")
        
        cmd_res = await client.trigger_command("MoviesSearch", movieIds=[existing.get("id")])
        if cmd_res.get("success") or cmd_res.get("id") or cmd_res.get("status") == "started":
            return {"success": True, "message": f"Successfully triggered search for '{existing.get('title')}' in Radarr."}
        return {"success": False, "error": cmd_res.get("error", "Failed to trigger search command.")}
    else:
        if not req.tvdb_id:
            raise HTTPException(status_code=400, detail="tvdb_id is required for show search trigger.")
        client = _core.SonarrClient(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
        series_list = await client.get_series()
        existing = next((s for s in series_list if s.get("tvdbId") == req.tvdb_id), None)
        if not existing:
            raise HTTPException(status_code=404, detail="Series not found in Sonarr.")
        
        cmd_res = await client.trigger_command("SeriesSearch", seriesId=existing.get("id"))
        if cmd_res.get("success") or cmd_res.get("id") or cmd_res.get("status") == "started":
            return {"success": True, "message": f"Successfully triggered search for '{existing.get('title')}' in Sonarr."}
        return {"success": False, "error": cmd_res.get("error", "Failed to trigger search command.")}

class AddByTmdbRequest(BaseModel):
    tmdb_id: int
    monitored: Optional[bool] = True
    search_now: Optional[bool] = True
    quality_profile_id: Optional[int] = None

class AddTvByTmdbRequest(BaseModel):
    tmdb_id: int
    monitored: Optional[bool] = True
    search_now: Optional[bool] = True
    quality_profile_id: Optional[int] = None
    season_monitor: Optional[str] = None

async def _lookup_movie(db: AsyncSession, tmdb_id: int):
    """Radarr client plus Radarr's own (read-only) lookup data for this TMDb id."""
    result = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == "radarr"))
    config = result.scalar_one_or_none()
    if not config or not config.enabled:
        raise HTTPException(status_code=400, detail="Radarr is not configured.")

    client = _core.RadarrClient(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
    movie_data = await client.lookup_movie_by_tmdb_id(tmdb_id)
    if not movie_data:
        raise HTTPException(status_code=404, detail="Could not find this movie via Radarr's lookup service.")
    return client, movie_data


@router.post("/add-by-tmdb")
async def add_movie_by_tmdb_id(
    req: AddByTmdbRequest,
    user: User = Depends(require_permission(perm.ADD)),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Adds a movie to Radarr by TMDb ID (used by the Upcoming Movies view), looking up
    Radarr's own movie data for that TMDb ID so the correct titleSlug/images/etc. are used.
    Users without AUTO_APPROVE get a pending request instead (replayed on approval).
    """
    _drop_staff_only_options(req, user)
    if not await _gate_request(db, user, "movie"):
        client, movie_data = await _lookup_movie(db, req.tmdb_id)
        qp, root, qp_name = await _validated_options(client, "radarr", req.quality_profile_id, None)
        payload = {"endpoint": "add-by-tmdb", **req.model_dump(), "quality_profile_id": qp,
                   "display": {"root_folder_path": root, "quality_profile_id": qp, "quality_profile_name": qp_name,
                               "monitored": req.monitored, "search_now": req.search_now}}
        return await _queue_pending(db, user, "movie", movie_data.get("title", "Unknown Movie"), payload,
                                    tmdb_id=req.tmdb_id, year=movie_data.get("year"))
    return await _execute_add_movie_by_tmdb(req, user, db)


async def _execute_add_movie_by_tmdb(req: AddByTmdbRequest, user, db: AsyncSession,
                                     request_row_id: Optional[int] = None):
    client, movie_data = await _lookup_movie(db, req.tmdb_id)

    res = await _reserved_add(
        db, user, "movie", str(movie_data.get("title") or "Unknown Movie"),
        lambda: _core._add_movie_via_radarr(
            client, movie_data, req.monitored, req.search_now,
            quality_profile_id=req.quality_profile_id),
        tmdb_id=req.tmdb_id, request_row_id=request_row_id)
    if res.get("success") or "already in Radarr" in res.get("message", ""):
        title = movie_data.get("title", "Unknown Movie")
        tmdb_id = req.tmdb_id
        username = getattr(user, "username", None) or (user.get("username") if isinstance(user, dict) else "Unknown")
        msg = f"User '{username}' requested movie '{title}' (TMDb: {tmdb_id}) via Radarr"
        _core.logger.info(f"[MEDIA_REQUEST] {msg}")
        db.add(AppLogEvent(
            level="INFO",
            event_tag="[MEDIA_REQUEST]",
            message=msg,
            context_json=json.dumps({"username": username, "tmdb_id": tmdb_id, "title": title})
        ))
        await request_status.record_request(db, user, "movie", title, tmdb_id=tmdb_id,
                                            arr_id=_arr_id(res), row_id=request_row_id)
        try:
            cache_key = f"movie:{title.lower().strip()}"
            meta_res = await db.execute(select(MetadataCache).where(MetadataCache.cache_key == cache_key))
            cached = meta_res.scalar_one_or_none()
            if cached:
                cached.requested_by = username
            else:
                db.add(MetadataCache(
                    cache_key=cache_key,
                    title=title,
                    media_type="movie",
                    requested_by=username,
                    source="none"
                ))
        except Exception as e:
            _core.logger.warning(f"Failed to update MetadataCache requested_by: {e}")
        await db.commit()
        _core.IN_MEMORY_RADARR_LIBRARY_CACHE.clear()
    return res

async def _lookup_series(db: AsyncSession, tmdb_id: int):
    """Sonarr client, Sonarr's own (read-only) lookup data and the show's tvdb_id."""
    result = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == "sonarr"))
    sonarr_config = result.scalar_one_or_none()
    if not sonarr_config or not sonarr_config.enabled:
        raise HTTPException(status_code=400, detail="Sonarr is not configured.")

    tmdb_result = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == "tmdb"))
    tmdb_config = tmdb_result.scalar_one_or_none()
    if not tmdb_config or not tmdb_config.enabled or not tmdb_config.api_key_encrypted:
        raise HTTPException(status_code=400, detail="TMDb is not configured.")

    tmdb_client = _core.TMDbClient(tmdb_config.api_url, tmdb_config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
    external_ids = await tmdb_client.get_tv_external_ids(tmdb_id)
    tvdb_id = external_ids.get("tvdb_id") if external_ids else None
    if not tvdb_id:
        raise HTTPException(status_code=404, detail="Could not find a TVDB ID for this show via TMDb.")

    sonarr_client = _core.SonarrClient(sonarr_config.api_url, sonarr_config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
    series_data = await sonarr_client.lookup_series_by_tvdb_id(tvdb_id)
    if not series_data:
        raise HTTPException(status_code=404, detail="Could not find this show via Sonarr's lookup service.")
    return sonarr_client, series_data, tvdb_id


@router.post("/add-tv-by-tmdb")
async def add_tv_show_by_tmdb_id(
    req: AddTvByTmdbRequest,
    user: User = Depends(require_permission(perm.ADD)),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Adds a TV series to Sonarr by TMDb ID (used by the Upcoming TV view). Sonarr is
    keyed by TVDB ID, so this looks up the show's tvdb_id via TMDb's external_ids
    first, then Sonarr's own lookup service for that tvdb_id.
    Users without AUTO_APPROVE get a pending request instead (replayed on approval).
    """
    _drop_staff_only_options(req, user)
    if not await _gate_request(db, user, "tv"):
        client, series_data, tvdb_id = await _lookup_series(db, req.tmdb_id)
        qp, root, qp_name = await _validated_options(client, "sonarr", req.quality_profile_id, None)
        payload = {"endpoint": "add-tv-by-tmdb", **req.model_dump(), "quality_profile_id": qp,
                   "display": {"root_folder_path": root, "quality_profile_id": qp, "quality_profile_name": qp_name,
                               "monitored": req.monitored, "search_now": req.search_now,
                               "season_monitor": req.season_monitor}}
        return await _queue_pending(db, user, "tv", series_data.get("title", "Unknown Show"), payload,
                                    tvdb_id=tvdb_id, year=series_data.get("year"))
    return await _execute_add_tv_by_tmdb(req, user, db)


async def _execute_add_tv_by_tmdb(req: AddTvByTmdbRequest, user, db: AsyncSession,
                                  request_row_id: Optional[int] = None):
    sonarr_client, series_data, tvdb_id = await _lookup_series(db, req.tmdb_id)

    res = await _reserved_add(
        db, user, "tv", str(series_data.get("title") or "Unknown Show"),
        lambda: _add_series_via_sonarr(
            sonarr_client, series_data, req.monitored, req.search_now,
            quality_profile_id=req.quality_profile_id,
            season_monitor=req.season_monitor),
        tvdb_id=tvdb_id, request_row_id=request_row_id)
    if res.get("success") or "already in Sonarr" in res.get("message", ""):
        title = series_data.get("title", "Unknown Show")
        username = getattr(user, "username", None) or (user.get("username") if isinstance(user, dict) else "Unknown")
        msg = f"User '{username}' requested TV show '{title}' (TVDb: {tvdb_id}) via Sonarr"
        _core.logger.info(f"[MEDIA_REQUEST] {msg}")
        db.add(AppLogEvent(
            level="INFO",
            event_tag="[MEDIA_REQUEST]",
            message=msg,
            context_json=json.dumps({"username": username, "tvdb_id": tvdb_id, "title": title})
        ))
        await request_status.record_request(db, user, "tv", title, tvdb_id=tvdb_id,
                                            arr_id=_arr_id(res), row_id=request_row_id)
        try:
            cache_key = f"tv:{title.lower().strip()}"
            meta_res = await db.execute(select(MetadataCache).where(MetadataCache.cache_key == cache_key))
            cached = meta_res.scalar_one_or_none()
            if cached:
                cached.requested_by = username
            else:
                db.add(MetadataCache(
                    cache_key=cache_key,
                    title=title,
                    media_type="tv",
                    requested_by=username,
                    source="none"
                ))
        except Exception as e:
            _core.logger.warning(f"Failed to update MetadataCache requested_by: {e}")
        await db.commit()
        _core.IN_MEMORY_SONARR_LIBRARY_CACHE.clear()
    return res


@router.get("/add-options")
async def get_add_options(
    type: str = Query("movie"),
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(require_permission(perm.MANAGE_REQUESTS))
):
    """Quality profiles (and default id) for the add confirmation sheet."""
    service = "radarr" if type == "movie" else "sonarr"
    result = await db.execute(select(IntegrationConfig).where(IntegrationConfig.service_name == service))
    config = result.scalar_one_or_none()
    if not config or not config.enabled:
        return {"profiles": [], "default_profile_id": None}
    client = (
        _core.RadarrClient(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
        if type == "movie"
        else _core.SonarrClient(config.api_url, config.api_key_encrypted, http_client=_core.SHARED_HTTP_CLIENT)
    )
    profiles = await client.get_profiles()
    slim = [{"id": p.get("id"), "name": p.get("name")} for p in profiles if p.get("id")]
    return {
        "profiles": slim,
        "default_profile_id": slim[0]["id"] if slim else None,
    }
