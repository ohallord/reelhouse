import os
import logging
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, FileResponse

from media_manager.config import VERSION
from media_manager.database import init_db_schema
from media_manager.integrations.base import CredentialSafeAsyncClient
from media_manager.logger import setup_logging
from media_manager.web.api.inventory import router as inventory_router
from media_manager.web.api.auth import router as auth_router
from media_manager.web.api.totp import router as totp_router
from media_manager.web.api.plex_signin import router as plex_signin_router
from media_manager.web.api.media_signin import router as media_signin_router
from media_manager.web.api.oidc_signin import router as oidc_signin_router, admin_router as oidc_admin_router
from media_manager.web.api.admin_users import router as admin_users_router
from media_manager.web.api.features import router as features_router
from media_manager.web.api.setup_status import router as setup_status_router
from media_manager.web.api import integrations as integrations_module
from media_manager.web.api.integrations import router as integrations_router
from media_manager.web.api.requests import router as requests_router
from media_manager.web.api.logs import router as logs_router
from media_manager.web.api.watcher_heartbeat import router as watcher_heartbeat_router
from media_manager.web.api.playback import router as playback_router
from media_manager.web.api.cleanup import router as cleanup_router
from media_manager.secrets_at_rest import encrypt_stored_secrets
from media_manager.web.api.redownload import router as redownload_router
from media_manager.web.api.transcode import router as transcode_router
from media_manager.web.api.transcode_worker import router as transcode_worker_router

logger = setup_logging()

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing Cinebarn Web Portal backend...")
    try:
        await init_db_schema()
    except Exception as e:
        logger.warning(f"Could not auto-create DB schema on startup: {e}")
    # Web app only, never init_db_schema: the watcher may hold a different JWT_SECRET.
    try:
        await encrypt_stored_secrets()
    except Exception as e:
        logger.warning(f"Could not encrypt stored integration secrets: {e}")

    # One pooled httpx.AsyncClient shared by every Radarr/Sonarr/SABnzbd/TMDb/Fanart/
    # Syncthing client built in integrations.py, instead of each of their ~55 methods
    # opening a fresh client (and TCP/TLS handshake) per call.
    import httpx
    integrations_module.SHARED_HTTP_CLIENT = CredentialSafeAsyncClient(
        timeout=httpx.Timeout(10.0, connect=5.0),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        follow_redirects=True,
    )

    # Start the weekly metadata sync background scheduler
    import asyncio
    from media_manager.web.services.metadata_sync import weekly_metadata_sync_scheduler
    from media_manager.web.services.playback_sync import playback_sync_scheduler
    from media_manager.web.services.transcode_scheduler import transcode_scheduler
    from media_manager.web.services.request_notify import request_notify_scheduler
    from media_manager.web.services.log_retention import log_retention_scheduler
    # Modules forced off by MM_DISABLED_FEATURES never start their loops (the env cannot
    # change without a restart). Modules only switched off in the admin setting keep a
    # loop that re-checks the flag on every tick, so toggling needs no restart.
    from media_manager import features
    forced_off = features.env_disabled()
    if forced_off:
        logger.info(f"Modules disabled by {features.ENV_VAR}: {', '.join(sorted(forced_off))}")
    tasks = [
        asyncio.create_task(weekly_metadata_sync_scheduler()),
        asyncio.create_task(request_notify_scheduler()),
        asyncio.create_task(log_retention_scheduler()),
    ]
    if "playback" not in forced_off:
        tasks.append(asyncio.create_task(playback_sync_scheduler()))
    # The housekeeping loop serves two modules: H.265 queue upkeep and download-stack alerts.
    if not {"transcode", "downloads"} <= forced_off:
        tasks.append(asyncio.create_task(transcode_scheduler()))

    yield

    # Cancel background sync on shutdown
    for task in tasks:
        task.cancel()
    from media_manager.web.services import leader
    await leader.release_all()
    await integrations_module.SHARED_HTTP_CLIENT.aclose()
    logger.info("Shutting down Cinebarn Web Portal backend.")

app = FastAPI(
    title="Cinebarn Web Portal API",
    description="Unified API for Media Inventory, Duplicates, Move Auditing, SSE Logs, and Arr Integrations",
    version=VERSION,
    lifespan=lifespan,
    # No public API explorer or schema: it maps every route for an anonymous visitor.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "frame-ancestors 'none'; object-src 'none'; base-uri 'self'",
}


_SAFE_METHODS = ("GET", "HEAD", "OPTIONS", "TRACE")


def _without_default_port(host: str) -> str:
    host = host.lower()
    return host.rsplit(":", 1)[0] if host.endswith((":80", ":443")) else host


def _is_cross_site_write(request: Request) -> bool:
    """CSRF check. Clients that send neither header (worker, watcher, curl) are not browsers."""
    if request.method in _SAFE_METHODS:
        return False
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin is None:
        return False
    # Hosts only: a TLS-terminating ingress changes the scheme, not the Host header.
    return (_without_default_port(urlsplit(origin).netloc)
            != _without_default_port(request.headers.get("host", "")))


@app.middleware("http")
async def security_headers(request: Request, call_next):
    if _is_cross_site_write(request):
        response = JSONResponse(status_code=403, content={"detail": "Cross-site request refused."})
    else:
        response = await call_next(request)
    response.headers.update(_SECURITY_HEADERS)
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if request.url.scheme == "https" or proto == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response

# Same-origin SPA does not need CORS. Wildcard origins plus credentials is unsafe.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

# Compresses large JSON responses (inventory/upcoming/trending payloads) and static assets.
app.add_middleware(GZipMiddleware, minimum_size=1000)

# Attach API Routers
app.include_router(inventory_router)
app.include_router(auth_router)
app.include_router(totp_router)
app.include_router(plex_signin_router)
app.include_router(media_signin_router)
app.include_router(oidc_signin_router)
app.include_router(oidc_admin_router)
app.include_router(admin_users_router)
app.include_router(features_router)
app.include_router(setup_status_router)
app.include_router(integrations_router)
app.include_router(requests_router)
app.include_router(logs_router)
app.include_router(watcher_heartbeat_router)
app.include_router(playback_router)
app.include_router(cleanup_router)
app.include_router(redownload_router)
app.include_router(transcode_router)
app.include_router(transcode_worker_router)

# Global Exception Handler
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled Exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error occurred."}
    )

# Static Files Directory Path
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/api/v1/version")
async def get_version():
    return {"version": VERSION}

@app.get("/manifest.webmanifest")
async def serve_manifest():
    # Served from the root (not /static) with the registered media type, so
    # browsers accept it and its scope covers the whole app.
    return FileResponse(
        os.path.join(STATIC_DIR, "manifest.webmanifest"),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )

@app.get("/")
@app.head("/")
async def serve_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        # no-cache = revalidate every time (cheap 304 via etag), so a deploy
        # reaches phones that would otherwise reuse the old shell and CSS link.
        return FileResponse(index_file, headers={"Cache-Control": "no-cache"})
    return {"message": "Cinebarn API running. Frontend index.html not found."}
