"""Regression tests: CSRF, add quota, log forging, artwork cache and paths, step-up, TLS."""
import asyncio
import logging
import os
import ssl
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from media_manager import heartbeat
from media_manager import logger as mm_logger
from media_manager import permissions as perm
from media_manager.database import AsyncSessionLocal
from media_manager.models import ArtworkCache, IntegrationConfig, MetadataCache, User
from media_manager.web.api import integrations as integrations_module
from media_manager.web.api.auth import get_current_active_user
from media_manager.web.app import app
from media_manager.web.services import totp
from media_manager.web.services.auth import create_access_token, decode_access_token
from tests.test_permissions_approval import RADARR, _Base


class TestCsrf(unittest.TestCase):
    URL = "/api/v1/auth/logout"

    def post(self, **headers):
        return TestClient(app).post(self.URL, headers={k.replace("_", "-"): v for k, v in headers.items()})

    def test_cross_site_and_same_site_fetch_metadata_are_refused(self):
        for site in ("cross-site", "same-site"):
            res = self.post(Sec_Fetch_Site=site)
            self.assertEqual(res.status_code, 403, site)
            self.assertIn("content-security-policy", res.headers)

    def test_same_origin_none_and_headerless_pass(self):
        for headers in ({}, {"Sec_Fetch_Site": "same-origin"}, {"Sec_Fetch_Site": "none"}):
            self.assertNotEqual(self.post(**headers).status_code, 403, headers)

    def test_origin_is_compared_with_host_when_fetch_metadata_is_absent(self):
        self.assertEqual(self.post(Origin="https://evil.example").status_code, 403)
        self.assertEqual(self.post(Origin="null").status_code, 403)
        # TLS ends at the ingress: the scheme differs, the host does not.
        self.assertNotEqual(self.post(Origin="https://testserver").status_code, 403)
        self.assertNotEqual(self.post(Origin="https://testserver", Host="testserver:443").status_code, 403)

    def test_safe_methods_are_not_checked(self):
        res = TestClient(app).get("/api/v1/version", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(res.status_code, 200)


class TestAutoApproveAdd(_Base):
    def add(self, client, tmdb_id=123, title="Client Title"):
        return client.post("/api/v1/integrations/add",
                           json={"type": "movie", "media_data": {"title": title, "tmdbId": tmdb_id}})

    @patch(RADARR)
    def test_title_and_data_come_from_the_server_lookup(self, radarr):
        inst = self.mock_radarr(radarr)
        self.assertEqual(self.add(self.login("pa_auto"), title="").status_code, 200)
        self.assertEqual(inst.add_movie.await_args.kwargs["movie_data"]["title"], "Looked Up")
        (r,) = self.requests()
        self.assertEqual((r.title, r.tmdb_id, r.status), ("Looked Up", 123, "approved"))

    @patch(RADARR)
    def test_concurrent_adds_cannot_exceed_quota(self, radarr):
        inst = self.mock_radarr(radarr)
        self.set_policy(quota_movie_limit=1)

        async def slow_add(**kwargs):
            await asyncio.sleep(0.3)
            return {"success": True, "data": {"id": 1}}
        inst.add_movie = AsyncMock(side_effect=slow_add)
        self.login("pa_auto")

        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                return await asyncio.gather(*[
                    c.post("/api/v1/integrations/add",
                           json={"type": "movie", "media_data": {"tmdbId": n}}) for n in (1, 2)])
        codes = sorted(r.status_code for r in asyncio.run(go()))
        self.assertEqual(codes, [200, 429])
        self.assertEqual(inst.add_movie.await_count, 1)
        self.assertEqual(len(self.requests()), 1)

    @patch(RADARR)
    def test_reservation_is_released_when_the_add_fails_or_raises(self, radarr):
        inst = self.mock_radarr(radarr)
        client = self.login("pa_auto")
        inst.add_movie = AsyncMock(return_value={"success": False, "error": "nope"})
        self.assertFalse(self.add(client).json()["success"])
        self.assertEqual(self.requests(), [])
        inst.add_movie = AsyncMock(side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            self.add(client)
        self.assertEqual(self.requests(), [])

    @patch(RADARR)
    def test_failed_add_restores_an_existing_declined_row(self, radarr):
        inst = self.mock_radarr(radarr)
        client = self.login("pa_auto")
        self.add(client)

        async def decline():
            async with AsyncSessionLocal() as db:
                from media_manager.models import Request
                r = (await db.execute(select(Request))).scalar_one()
                r.status = "declined"
                await db.commit()
        asyncio.run(decline())
        inst.add_movie = AsyncMock(return_value={"success": False, "error": "nope"})
        self.add(client)
        self.assertEqual([r.status for r in self.requests()], ["declined"])

    @patch(RADARR)
    def test_add_by_tmdb_is_reserved_too(self, radarr):
        inst = self.mock_radarr(radarr)
        inst.add_movie = AsyncMock(return_value={"success": False, "error": "nope"})
        self.login("pa_auto").post("/api/v1/integrations/add-by-tmdb", json={"tmdb_id": 5})
        self.assertEqual(self.requests(), [])


class TestLogInjection(unittest.TestCase):
    def test_messages_and_tracebacks_cannot_start_a_forged_line(self):
        forged = "2026-01-01 00:00:00,000 - ERROR - forged"
        fmt = mm_logger.SingleLineFormatter("%(asctime)s - %(levelname)s - %(message)s")
        try:
            raise ValueError("x\n" + forged)
        except ValueError:
            import sys
            record = logging.LogRecord("t", logging.ERROR, __file__, 1, "term %s",
                                       ("a\r\n" + forged,), sys.exc_info())
        lines = fmt.format(record).splitlines()
        self.assertIn("forged", lines[0])
        self.assertFalse([line for line in lines[1:] if line.strip().startswith("2026-01-01")])


class TestArtwork(unittest.TestCase):
    TITLES = ("sr poison", "sr local")

    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.poster = os.path.join(os.path.realpath(self.root.name), "poster.jpg")
        from PIL import Image
        Image.new("RGB", (20, 20)).save(self.poster)
        self.roots = patch("media_manager.config.MEDIA_DIRECTORIES", [self.root.name])
        self.roots.start()
        asyncio.run(self.reset())

    def tearDown(self):
        app.dependency_overrides.clear()
        asyncio.run(self.reset())
        self.roots.stop()
        self.root.cleanup()

    async def reset(self):
        for t in self.TITLES:
            integrations_module.IN_MEMORY_ARTWORK_CACHE.pop(f"movie:{t}", None)
        async with AsyncSessionLocal() as db:
            await db.execute(delete(ArtworkCache).where(ArtworkCache.title.in_(self.TITLES)))
            await db.commit()

    def client(self, role):
        app.dependency_overrides[get_current_active_user] = lambda: User(id="sr", username="sr", role=role)
        return TestClient(app)

    def test_caller_supplied_id_is_not_cached_under_the_title(self):
        res = self.client("user").get("/api/v1/integrations/artwork", params={"title": "sr poison", "tmdb_id": 9})
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("movie:sr poison", integrations_module.IN_MEMORY_ARTWORK_CACHE)

        async def rows():
            async with AsyncSessionLocal() as db:
                return (await db.execute(select(ArtworkCache).where(ArtworkCache.title == "sr poison"))).all()
        self.assertEqual(asyncio.run(rows()), [])

    def test_local_paths_are_hidden_from_non_admins_and_still_render(self):
        legacy = f"/api/v1/integrations/serve-local-art?path={quote(self.poster)}"

        async def seed():
            async with AsyncSessionLocal() as db:
                db.add(ArtworkCache(cache_key="movie:sr local", title="sr local", media_type="movie",
                                    poster_url=legacy, source="local disk"))
                await db.commit()
        asyncio.run(seed())
        params = {"title": "sr local"}

        client = self.client("user")
        first = client.get("/api/v1/integrations/artwork", params=params).json()["artwork"]["poster"]
        again = client.get("/api/v1/integrations/artwork", params=params).json()["artwork"]["poster"]
        self.assertIn("serve-local-art?ref=", first)
        self.assertNotIn("poster.jpg", first)
        self.assertEqual(first, again)  # stable, so browser and thumbnail caches still work
        self.assertEqual(client.get(first).status_code, 200)
        self.assertEqual(client.get("/api/v1/integrations/imgproxy", params={"url": first}).status_code, 200)

        admin = self.client("admin")
        with patch("media_manager.web.api.auth.totp.enrol_required", new=AsyncMock(return_value=False)):
            got = admin.get("/api/v1/integrations/artwork", params=params).json()["artwork"]["poster"]
        self.assertEqual(got, legacy)  # the cache itself is untouched
        self.assertEqual(admin.get(legacy).status_code, 200)

    def test_bad_or_outside_references_are_404(self):
        from media_manager.web.api import integrations_artwork as art
        client = self.client("user")
        self.assertEqual(client.get("/api/v1/integrations/serve-local-art", params={"ref": "junk"}).status_code, 404)
        self.assertEqual(client.get("/api/v1/integrations/serve-local-art").status_code, 404)
        outside = art._seal_art_path("/etc/hosts.png")
        self.assertEqual(client.get("/api/v1/integrations/serve-local-art", params={"ref": outside}).status_code, 404)


class TestMetadataCache(unittest.TestCase):
    TITLES = ("sr meta", "Sr. Meta Other")

    def setUp(self):
        asyncio.run(self.reset())
        app.dependency_overrides[get_current_active_user] = lambda: User(id="sr", username="sr", role="user")

    def tearDown(self):
        app.dependency_overrides.clear()
        asyncio.run(self.reset())

    async def reset(self):
        integrations_module.IN_MEMORY_METADATA_CACHE.pop("movie:sr meta", None)
        async with AsyncSessionLocal() as db:
            await db.execute(delete(MetadataCache).where(MetadataCache.cache_key == "movie:sr meta"))
            await db.execute(delete(IntegrationConfig).where(IntegrationConfig.service_name == "tmdb"))
            await db.commit()

    async def rows(self):
        async with AsyncSessionLocal() as db:
            return (await db.execute(select(MetadataCache.title)
                                     .where(MetadataCache.cache_key == "movie:sr meta"))).scalars().all()

    def lookup(self, found, **hints):
        async def seed():
            async with AsyncSessionLocal() as db:
                db.add(IntegrationConfig(service_name="tmdb", api_url="http://tmdb.test",
                                         api_key_encrypted="k", enabled=True))
                await db.commit()
        asyncio.run(seed())
        client = AsyncMock()
        client.search_movie.return_value = [{"id": 9}]
        client.get_movie_details.return_value = {"id": 9, "title": found, "overview": "o"}
        with patch.object(integrations_module, "TMDbClient", return_value=client), \
             patch.object(integrations_module, "_get_cast_and_trailer", new=AsyncMock(return_value={})):
            res = TestClient(app).get("/api/v1/integrations/metadata", params={"title": "sr meta", **hints})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["metadata"]["title"], found)

    def test_hints_that_find_another_title_are_not_cached(self):
        for hints in ({"tmdb_id": 9}, {"path": "/m/Sr. Meta Other (2001)/a.mkv"}, {"year": 2001}):
            asyncio.run(self.reset())
            self.lookup("Sr. Meta Other", **hints)
            self.assertNotIn("movie:sr meta", integrations_module.IN_MEMORY_METADATA_CACHE, hints)
            self.assertEqual(asyncio.run(self.rows()), [], hints)

    def test_hints_that_find_the_same_title_are_cached(self):
        self.lookup("SR: Meta", tmdb_id=9)
        self.assertIn("movie:sr meta", integrations_module.IN_MEMORY_METADATA_CACHE)
        self.assertEqual(asyncio.run(self.rows()), ["SR: Meta"])


class TestStepUpForPasswordlessUsers(unittest.TestCase):
    NAME = "sr_external"

    def setUp(self):
        asyncio.run(self.reset(True))

    def tearDown(self):
        app.dependency_overrides.clear()
        asyncio.run(self.reset(False))

    async def reset(self, seed):
        async with AsyncSessionLocal() as db:
            await db.execute(delete(User).where(User.username == self.NAME))
            if seed:
                db.add(User(username=self.NAME, role="user", email="old@example.test",
                            first_name="A", last_name="B"))
            await db.commit()

    def client(self, **claims):
        async def get():
            async with AsyncSessionLocal() as db:
                return (await db.execute(select(User).where(User.username == self.NAME))).scalar_one()
        self.uid = asyncio.run(get()).id
        client = TestClient(app)
        client.cookies.set("access_token", create_access_token({"sub": self.uid, "tv": 0, **claims}))
        return client

    def update(self, client, **extra):
        body = {"first_name": "A", "last_name": "B", "email": "new@example.test", **extra}
        return client.put(f"/api/v1/admin/users/{self.uid}", json=body)

    def test_stale_or_undated_session_cannot_change_contact_details(self):
        for claims in ({}, {"iat": int(time.time()) - 601}):
            client = self.client(**claims)
            res = self.update(client)
            self.assertEqual(res.status_code, 403, claims)
            self.assertEqual(res.json()["detail"], "sign in again to change this")
            self.assertEqual(self.update(client, email="old@example.test").status_code, 200)

    def test_fresh_session_can(self):
        client = self.client(iat=int(time.time()) - 30)
        self.assertEqual(self.update(client).status_code, 200)

    def test_passwordless_admin_needs_a_fresh_session_to_set_their_own_password(self):
        async def promote():
            async with AsyncSessionLocal() as db:
                user = (await db.execute(select(User).where(User.username == self.NAME))).scalar_one()
                user.role = "admin"
                await db.commit()
        asyncio.run(promote())
        url_body = {"new_password": "a-long-new-password"}
        stale = self.client(iat=int(time.time()) - 601)
        res = stale.put(f"/api/v1/admin/users/{self.uid}/password", json=url_body)
        self.assertEqual(res.status_code, 403, res.text)
        self.assertEqual(res.json()["detail"], "sign in again to change this")
        fresh = self.client(iat=int(time.time()) - 30)
        self.assertEqual(fresh.put(f"/api/v1/admin/users/{self.uid}/password", json=url_body).status_code, 200)

    def test_enrolling_totp_does_not_refresh_an_old_session(self):
        old = int(time.time()) - 3600
        client = self.client(iat=old)
        secret = client.post("/api/v1/auth/totp/setup").json()["secret"]
        with patch.object(totp, "match_step", return_value=int(time.time() // 30)):
            res = client.post("/api/v1/auth/totp/enable", json={"code": "123456"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(secret)
        self.assertEqual(decode_access_token(res.cookies["access_token"])["iat"], old)


class TestHeartbeatTls(unittest.TestCase):
    def context(self, **env):
        clean = {k: v for k, v in os.environ.items() if k != "WATCHER_HEARTBEAT_TLS_VERIFY"}
        clean.update(WATCHER_HEARTBEAT_HTTP="1", WATCHER_HEARTBEAT_TOKEN="t", **env)
        with patch.dict(os.environ, clean, clear=True), \
             patch.object(heartbeat.urllib.request, "urlopen") as opened:
            heartbeat.tick_http()
        return opened.call_args.kwargs["context"]

    def test_verification_is_on_by_default_and_can_be_turned_off(self):
        self.assertEqual(self.context().verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.context(WATCHER_HEARTBEAT_TLS_VERIFY="false").verify_mode, ssl.CERT_NONE)

    def test_installer_leaves_verification_on(self):
        with open("install.sh", encoding="utf-8") as f:
            self.assertIn("WATCHER_HEARTBEAT_TLS_VERIFY=true", f.read())


if __name__ == "__main__":
    unittest.main()
