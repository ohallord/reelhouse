"""Integration keys, tokens and the SMTP password are encrypted in integration_configs."""
import asyncio
import inspect
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text

from media_manager import config, database, secrets_at_rest
from media_manager.database import AsyncSessionLocal
from media_manager.models import IntegrationConfig
from media_manager.web.app import app, lifespan
from media_manager.web.services import integration_health
from media_manager.web.api.auth import get_admin_user, get_current_active_user
from media_manager.web.services.email import send_email_notification

SERVICES = ("radarr", "sonarr", "email", "oidc", "syncthing")
ROTATED = "r" * 64


def run(coro_fn):
    async def inner():
        async with AsyncSessionLocal() as db:
            return await coro_fn(db)
    return asyncio.run(inner())


def add(service, key, api_url="http://svc.invalid"):
    async def fn(db):
        db.add(IntegrationConfig(service_name=service, api_url=api_url, api_key_encrypted=key, enabled=True))
        await db.commit()
    run(fn)


def add_raw(service, key):
    """A row as an older release wrote it: the column holds exactly `key`."""
    add(service, "")

    async def fn(db):
        await db.execute(text("UPDATE integration_configs SET api_key_encrypted = :k WHERE service_name = :s"),
                         {"k": key, "s": service})
        await db.commit()
    run(fn)


def raw(service):
    async def fn(db):
        return (await db.execute(text("SELECT api_key_encrypted FROM integration_configs WHERE service_name = :s"),
                                 {"s": service})).scalar_one()
    return run(fn)


def load(service):
    async def fn(db):
        return (await db.execute(select(IntegrationConfig).where(
            IntegrationConfig.service_name == service))).scalar_one()
    return run(fn)


class Base(unittest.TestCase):
    def setUp(self):
        self._clean()

    def tearDown(self):
        app.dependency_overrides.clear()
        self._clean()

    def _clean(self):
        async def fn(db):
            await db.execute(delete(IntegrationConfig).where(IntegrationConfig.service_name.in_(SERVICES)))
            await db.commit()
        run(fn)


class TestAtRest(Base):
    def test_stored_value_is_ciphertext_and_reads_back(self):
        add("radarr", "plain-api-key")
        self.assertNotIn("plain-api-key", raw("radarr"))
        self.assertTrue(raw("radarr").startswith(secrets_at_rest.PREFIX))
        self.assertEqual(load("radarr").api_key_encrypted, "plain-api-key")

    def test_empty_stays_empty(self):
        add("radarr", "")
        self.assertEqual(raw("radarr"), "")

    def test_legacy_plaintext_row_still_reads(self):
        add_raw("radarr", "old-key")
        self.assertEqual(load("radarr").api_key_encrypted, "old-key")

    def test_no_persistent_key_keeps_plaintext(self):
        with patch.object(config, "JWT_SECRET_PERSISTENT", False):
            add("radarr", "k1")
        self.assertEqual(raw("radarr"), "k1")


class TestMigration(Base):
    def test_encrypts_plaintext_rows_once(self):
        add_raw("radarr", "old-key")
        add_raw("oidc", "inner-oidc-token")
        add_raw("sonarr", "")
        self.assertEqual(asyncio.run(secrets_at_rest.encrypt_stored_secrets()), 2)
        first = raw("radarr")
        self.assertNotIn("old-key", first)
        self.assertEqual(load("radarr").api_key_encrypted, "old-key")
        self.assertEqual(load("oidc").api_key_encrypted, "inner-oidc-token")
        self.assertEqual(raw("sonarr"), "")
        self.assertEqual(asyncio.run(secrets_at_rest.encrypt_stored_secrets()), 0)
        self.assertEqual(raw("radarr"), first)

    def test_skipped_without_a_persistent_key(self):
        add_raw("radarr", "old-key")
        with patch.object(config, "JWT_SECRET_PERSISTENT", False):
            self.assertEqual(asyncio.run(secrets_at_rest.encrypt_stored_secrets()), 0)
        self.assertEqual(raw("radarr"), "old-key")

    def test_web_startup_migrates(self):
        add_raw("radarr", "old-key")

        async def start():
            async with lifespan(app):
                pass
        asyncio.run(start())
        self.assertTrue(raw("radarr").startswith(secrets_at_rest.PREFIX))

    def test_schema_init_never_migrates(self):
        # The host watcher runs init_db_schema_sync with its own JWT_SECRET.
        add_raw("radarr", "old-key")
        database.init_db_schema_sync()
        self.assertEqual(raw("radarr"), "old-key")
        self.assertNotIn("encrypt_stored_secrets", inspect.getsource(database))


class TestLostKey(Base):
    def test_unreadable_is_empty_and_ciphertext_survives(self):
        add("radarr", "k1")
        stored = raw("radarr")
        with patch.object(config, "JWT_SECRET", ROTATED):
            value = load("radarr").api_key_encrypted
            self.assertEqual(value, "")
            self.assertIsInstance(value, secrets_at_rest.UnreadableSecret)

            async def touch(db):
                row = (await db.execute(select(IntegrationConfig).where(
                    IntegrationConfig.service_name == "radarr"))).scalar_one()
                row.status = "ERROR"
                row.api_key_encrypted = ""  # admin saves the form without typing a key
                await db.commit()
            run(touch)
            self.assertEqual(asyncio.run(secrets_at_rest.encrypt_stored_secrets()), 0)
        self.assertEqual(raw("radarr"), stored)
        self.assertEqual(load("radarr").api_key_encrypted, "k1")  # old secret restored

    def test_new_key_can_be_saved_and_is_reported(self):
        add("radarr", "k1")
        app.dependency_overrides[get_current_active_user] = lambda: None
        app.dependency_overrides[get_admin_user] = lambda: None
        client = TestClient(app)

        def entry():
            configs = client.get("/api/v1/integrations/config").json()["configs"]
            return next(c for c in configs if c["service_name"] == "radarr")

        with patch.object(config, "JWT_SECRET", ROTATED):
            self.assertEqual((entry()["api_key"], entry()["key_unreadable"]), ("", True))
            res = client.put("/api/v1/integrations/config/radarr",
                             json={"api_url": "http://svc.invalid", "api_key": "rotated-radarr-key"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual((entry()["api_key"], entry()["key_unreadable"]), ("rotated-radarr-key", False))
        self.assertNotIn("rotated-radarr-key", raw("radarr"))

    def test_email_is_not_sent_without_its_password(self):
        add("email", "pw", api_url="smtp.invalid:587:a@b.invalid:true")
        with patch.object(config, "JWT_SECRET", ROTATED), patch("smtplib.SMTP") as smtp:
            self.assertFalse(asyncio.run(send_email_notification("x@y.invalid", "s", "b")))
        smtp.assert_not_called()

    def test_health_check_skips_the_service(self):
        add("radarr", "k1")
        with patch.object(config, "JWT_SECRET", ROTATED), \
                patch.object(integration_health, "check_service") as check:
            run(integration_health.run_health_checks)
        self.assertNotIn("radarr", [c.args[0].service_name for c in check.call_args_list])


class TestReviewFindings(Base):
    def test_database_errors_never_carry_parameters(self):
        self.assertTrue(database.async_engine.sync_engine.hide_parameters)
        self.assertTrue(database.sync_engine.hide_parameters)

    def test_resubmitted_ciphertext_is_not_sealed_twice(self):
        # An old pod's admin form can hold the ciphertext during a rollout.
        add("radarr", "k1")
        add("sonarr", raw("radarr"))
        self.assertEqual(load("sonarr").api_key_encrypted, "k1")

    def test_unreadable_key_warns(self):
        add("radarr", "k1")
        secrets_at_rest._warned = False
        with patch.object(config, "JWT_SECRET", ROTATED), \
                self.assertLogs(secrets_at_rest.logger, "WARNING"):
            load("radarr")

    def test_health_check_marks_the_service(self):
        add("radarr", "k1")
        with patch.object(config, "JWT_SECRET", ROTATED):
            run(integration_health.run_health_checks)
        self.assertEqual(load("radarr").status, "ERROR")


if __name__ == "__main__":
    unittest.main()
