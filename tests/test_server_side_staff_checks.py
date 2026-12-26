"""Server-side enforcement: inventory redaction, search-trigger and add-options permissions."""
import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import delete

from media_manager import permissions as perm
from media_manager.database import AsyncSessionLocal, get_async_db
from media_manager.models import MediaItem
from media_manager.web.app import app
from media_manager.web.api.auth import get_admin_user, get_current_active_user, get_current_user
from tests.test_api_integrations_config_search_add import _fake_config, _make_routing_db

ITEM_PATH = "/media/Movies/_StaffCheck_Movie_ (2021)/_StaffCheck_Movie_ (2021).mkv"


def _user(bits=None, role="user"):
    return SimpleNamespace(username="u", role=role, is_active=True, permissions=bits)


class _Base(unittest.TestCase):
    def login(self, user):
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_current_active_user] = lambda: user
        app.dependency_overrides[get_admin_user] = lambda: user
        self.client = TestClient(app)

    def tearDown(self):
        app.dependency_overrides.clear()


class TestInventoryRedaction(_Base):
    def setUp(self):
        async def seed():
            async with AsyncSessionLocal() as db:
                await db.execute(delete(MediaItem).where(MediaItem.path == ITEM_PATH))
                db.add(MediaItem(
                    path=ITEM_PATH, storage_volume="/media/Movies", title="_StaffCheck_Movie_",
                    media_type="movie", resolution="1080p", height=1080, width=1920,
                    video_codec="h264", audio_codec="AAC", audio_channels=2,
                    bitrate=5_000_000, size_bytes=1_000_000_000, quality_score=50,
                    file_created_at=datetime.utcnow()))
                await db.commit()
        asyncio.run(seed())

    def tearDown(self):
        async def clean():
            async with AsyncSessionLocal() as db:
                await db.execute(delete(MediaItem).where(MediaItem.path == ITEM_PATH))
                await db.commit()
        asyncio.run(clean())
        super().tearDown()

    def _items(self, **params):
        params.setdefault("q", "_StaffCheck_Movie_")
        res = self.client.get("/api/v1/inventory/items", params=params)
        self.assertEqual(res.status_code, 200)
        return res.json()["items"]

    def test_plain_user_gets_no_host_or_codec_fields(self):
        self.login(_user(perm.ADD))
        items = self._items()
        self.assertEqual(len(items), 1)
        for field in ("path", "storage_volume", "video_codec", "audio_codec", "quality_score"):
            self.assertNotIn(field, items[0])
        self.assertEqual(items[0]["title"], "_StaffCheck_Movie_")
        self.assertEqual(items[0]["resolution"], "1080p")
        self.assertIn("id", items[0])

    def test_plain_user_search_cannot_probe_path_or_codec(self):
        self.login(_user(perm.ADD))
        self.assertEqual(self._items(q="_StaffCheck_Movie_ (2021).mkv"), [])
        self.assertEqual(self._items(q="h264", media_type="movie", limit=5000), [])

    def test_admin_keeps_full_shape(self):
        self.login(_user(role="admin"))
        items = self._items(q="_StaffCheck_Movie_ (2021).mkv")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["path"], ITEM_PATH)
        self.assertEqual(items[0]["quality_score"], 50)
        self.assertEqual(items[0]["video_codec"], "h264")

    def test_tv_letter_branch_is_redacted_too(self):
        self.login(_user(perm.ADD))
        res = self.client.get("/api/v1/inventory/items", params={"media_type": "tv", "letter": "A"})
        self.assertEqual(res.status_code, 200)
        for item in res.json()["items"]:
            self.assertNotIn("path", item)
            self.assertNotIn("quality_score", item)


class TestSearchTriggerPermission(_Base):
    def _post(self):
        cfg = _fake_config("radarr")
        fake_db, _ = _make_routing_db(configs_by_service={"radarr": cfg})
        app.dependency_overrides[get_async_db] = fake_db
        with patch("media_manager.web.api.integrations.RadarrClient") as MockClient:
            inst = MockClient.return_value
            inst.get_movies = AsyncMock(return_value=[{"id": 1, "tmdbId": 99, "title": "M"}])
            inst.trigger_command = AsyncMock(return_value={"success": True})
            return self.client.post("/api/v1/integrations/search-trigger", json={"type": "movie", "tmdb_id": 99})

    def test_add_only_user_gets_403(self):
        self.login(_user(perm.ADD))
        self.assertEqual(self._post().status_code, 403)

    def test_manage_requests_user_gets_through(self):
        self.login(_user(perm.ADD | perm.MANAGE_REQUESTS))
        self.assertEqual(self._post().status_code, 200)

    def test_admin_gets_through(self):
        self.login(_user(role="admin"))
        self.assertEqual(self._post().status_code, 200)


class TestAddOptionsPermission(_Base):
    def _get(self):
        fake_db, _ = _make_routing_db(configs_by_service={"radarr": None})
        app.dependency_overrides[get_async_db] = fake_db
        return self.client.get("/api/v1/integrations/add-options", params={"type": "movie"})

    def test_add_only_user_gets_403(self):
        self.login(_user(perm.ADD))
        self.assertEqual(self._get().status_code, 403)

    def test_manage_requests_user_allowed(self):
        self.login(_user(perm.ADD | perm.MANAGE_REQUESTS))
        self.assertEqual(self._get().status_code, 200)

    def test_admin_allowed(self):
        self.login(_user(role="admin"))
        self.assertEqual(self._get().status_code, 200)


class TestAddIgnoresStaffOptions(_Base):
    BODY = {"type": "movie", "media_data": {"title": "X", "tmdbId": 1},
            "quality_profile_id": 7, "search_now": False}

    def _post(self, user):
        self.login(user)
        fake_db, _ = _make_routing_db(configs_by_service={"radarr": _fake_config("radarr")})
        app.dependency_overrides[get_async_db] = fake_db
        mock = AsyncMock(return_value={"success": True})
        lookup = AsyncMock(return_value={"title": "X", "tmdbId": 1})
        with patch("media_manager.web.api.integrations.RadarrClient.lookup_movie_by_tmdb_id", new=lookup), \
             patch("media_manager.web.api.integrations_search_add._gate_request", new=AsyncMock(return_value=True)), \
             patch("media_manager.web.api.integrations_search_add._execute_add_media", new=mock):
            res = self.client.post("/api/v1/integrations/add", json=self.BODY)
        self.assertEqual(res.status_code, 200)
        return mock.call_args.args[0]

    def test_plain_adder_options_are_dropped(self):
        req = self._post(_user(perm.ADD | perm.AUTO_APPROVE))
        self.assertIsNone(req.quality_profile_id)
        self.assertTrue(req.search_now)

    def test_manage_requests_options_are_kept(self):
        req = self._post(_user(perm.ADD | perm.AUTO_APPROVE | perm.MANAGE_REQUESTS))
        self.assertEqual(req.quality_profile_id, 7)
        self.assertFalse(req.search_now)

    def test_tmdb_endpoints_drop_options_for_plain_adder(self):
        self.login(_user(perm.ADD | perm.AUTO_APPROVE))
        fake_db, _ = _make_routing_db()
        app.dependency_overrides[get_async_db] = fake_db
        m1 = AsyncMock(return_value={"success": True})
        m2 = AsyncMock(return_value={"success": True})
        with patch("media_manager.web.api.integrations_search_add._gate_request", new=AsyncMock(return_value=True)), \
             patch("media_manager.web.api.integrations_search_add._execute_add_movie_by_tmdb", new=m1), \
             patch("media_manager.web.api.integrations_search_add._execute_add_tv_by_tmdb", new=m2):
            body = {"tmdb_id": 5, "quality_profile_id": 7, "search_now": False}
            self.assertEqual(self.client.post("/api/v1/integrations/add-by-tmdb", json=body).status_code, 200)
            self.assertEqual(self.client.post("/api/v1/integrations/add-tv-by-tmdb", json=body).status_code, 200)
        for m in (m1, m2):
            req = m.call_args.args[0]
            self.assertIsNone(req.quality_profile_id)
            self.assertTrue(req.search_now)


if __name__ == "__main__":
    unittest.main()
