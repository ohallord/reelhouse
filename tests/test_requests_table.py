"""The `requests` table: written by the add endpoints, backfilled from log rows, read by My Requests."""
import asyncio
import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import os
import tempfile

from sqlalchemy import create_engine, delete, func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from media_manager.database import AsyncSessionLocal, init_db_schema_sync, sync_engine
from media_manager.models import AppLogEvent, IntegrationConfig, Request, User
from media_manager.web.api.auth import get_current_active_user
from media_manager.web.app import app
from media_manager.web.services import request_status

TAG = "[MEDIA_REQUEST]"
USERS = ("rt_alice", "rt_bob")


def _ev(username, title, tmdb_id=None, tvdb_id=None, created_at=None):
    ctx = {"username": username, "title": title}
    if tmdb_id is not None:
        ctx["tmdb_id"] = tmdb_id
    if tvdb_id is not None:
        ctx["tvdb_id"] = tvdb_id
    kind = "TV show" if tvdb_id else "movie"
    return AppLogEvent(level="INFO", event_tag=TAG, message=f"User '{username}' requested {kind} '{title}'",
                       context_json=json.dumps(ctx), created_at=created_at or datetime.utcnow())


class _Base(unittest.TestCase):
    def setUp(self):
        asyncio.run(self._reset(seed=True))

    def tearDown(self):
        app.dependency_overrides.clear()
        asyncio.run(self._reset(seed=False))

    async def _reset(self, seed):
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Request))
            await db.execute(delete(AppLogEvent).where(AppLogEvent.event_tag == TAG))
            await db.execute(delete(User).where(User.username.in_(USERS)))
            await db.execute(delete(IntegrationConfig).where(IntegrationConfig.service_name.in_(("radarr", "sonarr", "tmdb"))))
            if seed:
                db.add_all([
                    User(username="rt_alice", role="user"), User(username="rt_bob", role="user"),
                    IntegrationConfig(service_name="radarr", api_url="http://radarr.test", api_key_encrypted="k"),
                    IntegrationConfig(service_name="sonarr", api_url="http://sonarr.test", api_key_encrypted="k"),
                ])
            await db.commit()

    async def _user(self, name="rt_alice"):
        async with AsyncSessionLocal() as db:
            return (await db.execute(select(User).where(User.username == name))).scalar_one()

    async def _requests(self):
        async with AsyncSessionLocal() as db:
            return (await db.execute(select(Request).order_by(Request.id))).scalars().all()

    async def _log_count(self):
        async with AsyncSessionLocal() as db:
            return (await db.execute(select(func.count()).select_from(AppLogEvent).where(AppLogEvent.event_tag == TAG, AppLogEvent.context_json.is_not(None)))).scalar_one()

    def _login(self, name="rt_alice"):
        user = asyncio.run(self._user(name))
        app.dependency_overrides[get_current_active_user] = lambda: user
        return TestClient(app)


class TestAddEndpointsWriteRequestRow(_Base):
    def _mock_radarr(self, cls, tmdb=123):
        inst = cls.return_value
        inst.get_profiles = AsyncMock(return_value=[{"id": 7, "name": "HD"}])
        inst.get_root_folders = AsyncMock(return_value=[{"id": 1, "path": "/m/"}])
        inst.add_movie = AsyncMock(return_value={"success": True, "data": {}})
        inst.lookup_movie_by_tmdb_id = AsyncMock(return_value={"title": "Looked Up", "tmdbId": tmdb, "images": []})
        return inst

    @patch("media_manager.web.api.integrations.RadarrClient")
    def test_add_creates_exactly_one_row_and_still_logs(self, radarr):
        self._mock_radarr(radarr)
        client = self._login()
        body = {"type": "movie", "media_data": {"title": "Example Movie", "tmdbId": 123, "year": 2024}}
        self.assertEqual(client.post("/api/v1/integrations/add", json=body).status_code, 200)
        rows = asyncio.run(self._requests())
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r.media_type, r.tmdb_id, r.title, r.status), ("movie", 123, "Looked Up", "approved"))
        self.assertEqual(r.user_id, asyncio.run(self._user()).id)
        self.assertEqual(asyncio.run(self._log_count()), 1)  # rollback safety: log event still written

    @patch("media_manager.web.api.integrations.RadarrClient")
    def test_re_adding_does_not_duplicate_and_refreshes_requested_at(self, radarr):
        self._mock_radarr(radarr)
        client = self._login()
        body = {"type": "movie", "media_data": {"title": "Example Movie", "tmdbId": 123}}
        client.post("/api/v1/integrations/add", json=body)

        async def age():
            async with AsyncSessionLocal() as db:
                row = (await db.execute(select(Request))).scalar_one()
                row.requested_at = datetime.utcnow() - timedelta(days=10)
                await db.commit()
                return row.requested_at
        first = asyncio.run(age())
        client.post("/api/v1/integrations/add", json=body)
        rows = asyncio.run(self._requests())
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0].requested_at, first + timedelta(days=9))
        # A different user requesting the same title is their own row.
        other = self._login("rt_bob")
        other.post("/api/v1/integrations/add", json=body)
        self.assertEqual(len(asyncio.run(self._requests())), 2)

    @patch("media_manager.web.api.integrations.RadarrClient")
    def test_add_by_tmdb_creates_row(self, radarr):
        self._mock_radarr(radarr, tmdb=555)
        client = self._login()
        self.assertEqual(client.post("/api/v1/integrations/add-by-tmdb", json={"tmdb_id": 555}).status_code, 200)
        (r,) = asyncio.run(self._requests())
        self.assertEqual((r.media_type, r.tmdb_id, r.title), ("movie", 555, "Looked Up"))

    @patch("media_manager.web.api.integrations.SonarrClient")
    def test_add_series_creates_tv_row_keyed_on_tvdb(self, sonarr):
        inst = sonarr.return_value
        inst.lookup_series_by_tvdb_id = AsyncMock(return_value={"title": "Show", "tvdbId": 77})
        inst.get_profiles = AsyncMock(return_value=[{"id": 3, "name": "HD"}])
        inst.get_root_folders = AsyncMock(return_value=[{"id": 1, "path": "/tv/"}])
        inst.get_language_profiles = AsyncMock(return_value=[])
        inst.add_series = AsyncMock(return_value={"success": True, "data": {}})
        client = self._login()
        body = {"type": "tv", "media_data": {"title": "Some Show", "tvdbId": 77}}
        client.post("/api/v1/integrations/add", json=body)
        client.post("/api/v1/integrations/add", json=body)
        (r,) = asyncio.run(self._requests())
        self.assertEqual((r.media_type, r.tvdb_id, r.tmdb_id, r.dedupe_key), ("tv", 77, None, "tvdb:77"))

    @patch("media_manager.web.api.integrations.SonarrClient")
    @patch("media_manager.web.api.integrations.TMDbClient")
    def test_add_tv_by_tmdb_creates_row(self, tmdb, sonarr):
        async def add_tmdb():
            async with AsyncSessionLocal() as db:
                db.add(IntegrationConfig(service_name="tmdb", api_url="http://tmdb.test", api_key_encrypted="k"))
                await db.commit()
        asyncio.run(add_tmdb())
        tmdb.return_value.get_tv_external_ids = AsyncMock(return_value={"tvdb_id": 88})
        inst = sonarr.return_value
        inst.lookup_series_by_tvdb_id = AsyncMock(return_value={"title": "TV By Tmdb", "tvdbId": 88})
        inst.get_profiles = AsyncMock(return_value=[{"id": 3, "name": "HD"}])
        inst.get_root_folders = AsyncMock(return_value=[{"id": 1, "path": "/tv/"}])
        inst.get_language_profiles = AsyncMock(return_value=[])
        inst.add_series = AsyncMock(return_value={"success": True, "data": {}})
        client = self._login()
        self.assertEqual(client.post("/api/v1/integrations/add-tv-by-tmdb", json={"tmdb_id": 9}).status_code, 200)
        (r,) = asyncio.run(self._requests())
        self.assertEqual((r.media_type, r.tvdb_id, r.title), ("tv", 88, "TV By Tmdb"))

    @patch("media_manager.web.api.integrations.RadarrClient")
    def test_row_write_failure_does_not_break_the_add(self, radarr):
        """A real unique-key violation inside the savepoint must not break the add or lose the log event."""
        self._mock_radarr(radarr, tmdb=1)
        client = self._login()
        uid = asyncio.run(self._user()).id

        async def conflict():
            async with AsyncSessionLocal() as db:
                db.add(Request(user_id=uid, media_type="movie", tmdb_id=1, dedupe_key="tmdb:1", title="X"))
                await db.commit()
        asyncio.run(conflict())
        real_execute = request_status.AsyncSession.execute

        async def blind_lookup(self, stmt, *a, **k):
            # Make the existence lookup miss so the insert collides with the pre-inserted row.
            if "FROM requests" in str(stmt) and "dedupe_key" in str(stmt):
                class _None:
                    def scalar_one_or_none(self_inner):
                        return None
                return _None()
            return await real_execute(self, stmt, *a, **k)
        with patch.object(request_status.AsyncSession, "execute", blind_lookup):
            res = client.post("/api/v1/integrations/add", json={"type": "movie", "media_data": {"title": "X", "tmdbId": 1}})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["success"])
        self.assertEqual(len(asyncio.run(self._requests())), 1)   # still only the pre-inserted row
        self.assertEqual(asyncio.run(self._log_count()), 1)       # log event persisted


class TestRecordRequest(_Base):
    def test_dict_user_is_resolved_by_username_and_unknown_is_ignored(self):
        async def run():
            async with AsyncSessionLocal() as db:
                await request_status.record_request(db, {"username": "rt_alice"}, "movie", "Dict Movie", tmdb_id="42")
                await request_status.record_request(db, {"username": "nobody"}, "movie", "Ghost", tmdb_id=1)
                await request_status.record_request(db, {"username": "rt_alice"}, "movie", "Unknown Id", tmdb_id="Unknown")
                await db.commit()
        asyncio.run(run())
        rows = asyncio.run(self._requests())
        self.assertEqual({(r.title, r.tmdb_id, r.dedupe_key) for r in rows},
                         {("Dict Movie", 42, "tmdb:42"), ("Unknown Id", None, "title:unknown id")})


class TestBackfill(_Base):
    def _seed_events(self):
        now = datetime.utcnow()

        async def seed():
            async with AsyncSessionLocal() as db:
                db.add_all([
                    _ev("rt_alice", "Film", tmdb_id=1, created_at=now - timedelta(days=3)),
                    _ev("rt_alice", "Film", tmdb_id=1, created_at=now),               # dup: newest wins
                    _ev("rt_bob", "Film", tmdb_id=1, created_at=now - timedelta(days=1)),
                    _ev("rt_alice", "Show", tvdb_id=9, created_at=now - timedelta(days=2)),
                    _ev("rt_alice", "No Ids", created_at=now - timedelta(days=4)),
                    _ev("ghost_user", "Orphan", tmdb_id=5),                           # no such user
                ])
                await db.commit()
        asyncio.run(seed())
        return now

    def _backfill(self):
        async def run():
            async with AsyncSessionLocal() as db:
                n = await db.run_sync(request_status.backfill_requests)
                await db.commit()
                return n
        return asyncio.run(run())

    def test_backfill_dedupes_per_user_title_and_is_idempotent(self):
        now = self._seed_events()
        self.assertEqual(self._backfill(), 4)
        rows = asyncio.run(self._requests())
        self.assertEqual(sorted((r.title, r.media_type, r.dedupe_key) for r in rows), sorted([
            ("Film", "movie", "tmdb:1"), ("Film", "movie", "tmdb:1"),
            ("Show", "tv", "tvdb:9"), ("No Ids", "movie", "title:no ids")]))
        alice_film = next(r for r in rows if r.title == "Film" and r.user_id == asyncio.run(self._user()).id)
        self.assertLess(abs((alice_film.requested_at - now).total_seconds()), 1)
        self.assertEqual(self._backfill(), 0)          # second run adds nothing
        self.assertEqual(len(asyncio.run(self._requests())), 4)

    def test_backfill_with_no_events_is_a_noop(self):
        self.assertEqual(self._backfill(), 0)

    def test_init_db_schema_sync_runs_backfill(self):
        self._seed_events()
        init_db_schema_sync()
        init_db_schema_sync()
        self.assertEqual(len(asyncio.run(self._requests())), 4)

    def test_init_db_schema_async_runs_backfill(self):
        from media_manager.database import init_db_schema
        self._seed_events()
        asyncio.run(init_db_schema())
        self.assertEqual(len(asyncio.run(self._requests())), 4)

    def test_async_backfill_integrity_error_keeps_schema_work(self):
        """A backfill IntegrityError must not roll back create_all/ALTERs done earlier in init."""
        from media_manager import database
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)

        def boom(session):
            u = "00000000-0000-0000-0000-000000000000"
            for _ in range(2):
                session.add(Request(user_id=u, media_type="movie", dedupe_key="tmdb:1", title="dup"))
            session.flush()  # unique violation
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

        async def run():
            with patch.object(database, "async_engine", engine), \
                    patch.object(request_status, "backfill_requests", boom):
                await database.init_db_schema()
            await engine.dispose()
        try:
            asyncio.run(run())
            check = create_engine(f"sqlite:///{path}")
            tables = set(inspect(check).get_table_names())
            self.assertTrue({"users", "requests", "media_items"} <= tables)
            self.assertIn("video_profile", {c["name"] for c in inspect(check).get_columns("media_items")})
            check.dispose()
        finally:
            os.unlink(path)

    def test_backfill_failure_never_blocks_startup(self):
        from media_manager import database
        with patch.object(request_status, "backfill_requests", side_effect=RuntimeError("nope")):
            with sync_engine.connect() as conn:
                database._backfill_requests_from_logs(conn)  # must not raise


class TestMyRequestsFromTable(_Base):
    def test_my_requests_payload_from_seeded_table(self):
        self._seed = TestBackfill._seed_events(self)
        TestBackfill._backfill(self)
        client = self._login()
        res = client.get("/api/v1/integrations/my-requests")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["count"], 3)
        by_title = {r["title"]: r for r in data["requests"]}
        self.assertEqual(set(by_title), {"Film", "Show", "No Ids"})
        film = by_title["Film"]
        self.assertEqual((film["media_type"], film["tmdb_id"], film["tvdb_id"], film["status"]), ("movie", 1, None, "requested"))
        self.assertEqual((by_title["Show"]["media_type"], by_title["Show"]["tvdb_id"]), ("tv", 9))
        self.assertNotIn("username", film)
        self.assertNotIn("dedupe_key", film)
        self.assertEqual([r["title"] for r in data["requests"]], ["Film", "Show", "No Ids"])  # newest first
        self.assertTrue(film["requested_at"].startswith(str(datetime.utcnow().year)))

    def test_orders_newest_first_and_joins_only_the_current_user(self):
        """Real DB (not the routing fake): ORDER BY requested_at DESC and the users join/filter."""
        now = datetime.utcnow()

        async def seed():
            async with AsyncSessionLocal() as db:
                alice = (await db.execute(select(User).where(User.username == "rt_alice"))).scalar_one()
                bob = (await db.execute(select(User).where(User.username == "rt_bob"))).scalar_one()
                for uid, title, tmdb, age in [(alice.id, "Oldest", 1, 9), (alice.id, "Newest", 2, 1),
                                              (alice.id, "Middle", 3, 5), (bob.id, "Bobs", 4, 0)]:
                    db.add(Request(user_id=uid, media_type="movie", tmdb_id=tmdb, dedupe_key=f"tmdb:{tmdb}",
                                   title=title, requested_at=now - timedelta(days=age)))
                await db.commit()
        asyncio.run(seed())
        data = self._login("rt_alice").get("/api/v1/integrations/my-requests").json()
        self.assertEqual([r["title"] for r in data["requests"]], ["Newest", "Middle", "Oldest"])
        self.assertEqual(data["count"], 3)
        bob = self._login("rt_bob").get("/api/v1/integrations/my-requests").json()
        self.assertEqual([r["title"] for r in bob["requests"]], ["Bobs"])
