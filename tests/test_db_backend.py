import os
import unittest
from unittest.mock import patch

import db


class DbBackendSelectionTests(unittest.TestCase):
    def test_test_runner_always_uses_sqlite(self):
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql://u:p@host/db"}):
            self.assertEqual(db.backend(), "sqlite")

    def test_postgres_url_selects_postgres_outside_tests(self):
        with patch.object(db, "_running_under_tests", return_value=False), \
             patch.dict(os.environ, {"DATABASE_URL": "postgresql://u:p@host/db", "DB_PATH": "data/app.db", "DB_FORCE_SQLITE": ""}):
            self.assertEqual(db.backend(), "postgres")

    def test_force_sqlite_overrides_postgres_url(self):
        with patch.object(db, "_running_under_tests", return_value=False), \
             patch.dict(os.environ, {"DATABASE_URL": "postgres://u:p@host/db", "DB_FORCE_SQLITE": "true"}):
            self.assertEqual(db.backend(), "sqlite")

    def test_sqlite_url_selects_sqlite(self):
        with patch.object(db, "_running_under_tests", return_value=False), \
             patch.dict(os.environ, {"DATABASE_URL": "sqlite:///data/app.db", "DB_FORCE_SQLITE": ""}):
            self.assertEqual(db.backend(), "sqlite")

    def test_placeholder_translation(self):
        self.assertEqual(db._pg_sql("SELECT * FROM t WHERE a = ? AND b = ?"), "SELECT * FROM t WHERE a = %s AND b = %s")


class DbPostgresFailureTests(unittest.TestCase):
    """With Postgres selected but unreachable, logging must not raise or block."""

    def test_chat_log_write_is_queued_and_failure_is_swallowed(self):
        calls = []

        def boom(row):
            calls.append(row)
            raise RuntimeError("database paused")

        with patch.object(db, "backend", return_value="postgres"), \
             patch.object(db, "_write_chat_row", side_effect=boom):
            db.log_chat_interaction("2026-12-11T10:00:00", "CA", "Inter", "q" * 900, "a", "material",
                                    0.9, True, "m", 10)
            db._get_writer().shutdown(wait=True)
            db._writer = None
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]["question"]), 500)

    def test_init_db_returns_false_instead_of_raising(self):
        with patch.object(db, "backend", return_value="postgres"), \
             patch.object(db, "_init_pg_schema", side_effect=RuntimeError("unreachable")):
            self.assertFalse(db.init_db())

    def test_ping_reports_failure(self):
        with patch.object(db, "_fetch_value", side_effect=RuntimeError("down")):
            self.assertEqual(db.ping()["ok"], False)


class DbErrorClassificationTests(unittest.TestCase):
    def test_classifies_common_connection_failures(self):
        self.assertEqual(db._classify_pg_error('FATAL:  password authentication failed for user "postgres.x"'), "password_rejected")
        self.assertEqual(db._classify_pg_error("FATAL: Tenant or user not found"), "wrong_user_or_project")
        self.assertEqual(db._classify_pg_error("could not translate host name \"db.x\" to address"), "unknown_host")
        self.assertEqual(db._classify_pg_error("connection timeout expired"), "connect_timeout")


if __name__ == "__main__":
    unittest.main()
