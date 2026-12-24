import json
import os
import shutil
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient

import test_api
from memory_service.agent import MemoryAgent
from memory_service.api import create_app
from memory_service.db import MIGRATIONS_DIR, connect, is_postgres, migrate_postgres
from memory_service.embeddings import unit_vector
from retrieval_eval import FixtureEmbedder


@unittest.skipUnless(os.getenv("MEMORY_TEST_DATABASE_URL"), "Set MEMORY_TEST_DATABASE_URL for PostgreSQL tests")
class PostgresTests(test_api.MemoryTests):
    @classmethod
    def setUpClass(cls):
        import psycopg

        database_url = os.environ["MEMORY_TEST_DATABASE_URL"]
        if not is_postgres(database_url):
            raise ValueError("MEMORY_TEST_DATABASE_URL must be a PostgreSQL URL")
        with psycopg.connect(database_url) as db:
            name = db.execute("SELECT current_database()").fetchone()[0]
            if not name.endswith("_test"):
                raise ValueError("MEMORY_TEST_DATABASE_URL must connect to a dedicated database ending in _test")
            installed = db.execute(
                "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                "WHERE e.extname = 'vector'"
            ).fetchone()
            cls.has_pgvector = installed == ("public",)

    def setUp(self):
        import psycopg
        from psycopg import sql

        database_url = os.environ["MEMORY_TEST_DATABASE_URL"]
        if not is_postgres(database_url):
            self.fail("MEMORY_TEST_DATABASE_URL must be a PostgreSQL URL")
        schema_name = f"memory_test_{uuid4().hex}"
        schema = sql.Identifier(schema_name)
        with psycopg.connect(database_url) as db:
            name = db.execute("SELECT current_database()").fetchone()[0]
            if not name.endswith("_test"):
                self.fail("MEMORY_TEST_DATABASE_URL must connect to a dedicated database ending in _test")
            db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))

        def drop_schema():
            with psycopg.connect(database_url) as db:
                db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        self.addCleanup(drop_schema)

        parts = urlsplit(database_url)
        options = dict(parse_qsl(parts.query.replace("+", "%2B"), keep_blank_values=True))
        options["options"] = f"{options.get('options', '')} -c search_path={schema_name}".strip()
        self.path = parts._replace(query=urlencode(options, quote_via=quote)).geturl()
        self.correction_barrier = None
        self.start_client(database_url=self.path)

    def clock(self):
        if self.correction_barrier is not None:
            self.correction_barrier.wait()
        return super().clock()

    def semantic_client(self, embedder):
        if not self.has_pgvector:
            self.skipTest("Enable pgvector in public to run PostgreSQL semantic tests")
        return super().semantic_client(embedder)

    def test_unique_key_is_scoped_to_user_and_scope(self):
        self.assertEqual(self.save().status_code, 201)
        self.assertEqual(self.save().status_code, 409)
        self.assertEqual(self.save(scope="work").status_code, 201)
        self.assertEqual(self.save(headers=self.headers_b).status_code, 201)
        response = self.client.get("/v1/recall", params={"query": "Python", "scope": "work"},
                                   headers=self.headers_a)
        self.assertEqual([row["scope"] for row in response.json()["memories"]], ["work"])

    def test_text_round_trip_and_if_match_is_required(self):
        value = "Prefers café\0Python"
        self.assertEqual(self.save(value=value).json()["value"], value)
        path = "/v1/memories/global/language"
        self.assertEqual(self.client.patch(path, headers=self.headers_a, json={"value": "Go"}).status_code, 422)
        self.assertEqual(self.client.get(path, headers=self.headers_a).json()["value"], value)
        response = self.client.get("/v1/recall", params={"query": "CAFÉ"}, headers=self.headers_a)
        self.assertEqual([row["value"] for row in response.json()["memories"]], [value])

    def test_concurrent_requests_can_only_correct_version_once(self):
        if self.has_pgvector:
            embedder = FixtureEmbedder()
            self.client = self.semantic_client(embedder)
        self.assertEqual(self.save().status_code, 201)
        path = "/v1/memories/global/language"
        headers = {**self.headers_a, "If-Match": "1"}

        def correct(value):
            return self.client.patch(path, json={"value": value}, headers=headers)

        values = ("Prefers Go", "Prefers Java")
        self.correction_barrier = Barrier(2, timeout=10)
        try:
            with ThreadPoolExecutor(max_workers=2) as workers:
                responses = list(workers.map(correct, values))
        finally:
            self.correction_barrier = None

        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        value, winner = next((value, response.json()) for value, response in zip(values, responses)
                             if response.status_code == 200)
        self.assertEqual(winner["value"], value)
        self.assertEqual(winner["version"], 2)
        self.assertEqual(self.client.get(path, headers=self.headers_a).json(), winner)
        if self.has_pgvector:
            with connect(self.path) as db:
                row = db.execute("SELECT embedding::text AS vector FROM memories WHERE id = ?",
                                 (winner["id"],)).fetchone()
                self.assertEqual(json.loads(row["vector"]), unit_vector(embedder, f"language: {value}"))

    def test_repeat_migration_preserves_ledger_and_data(self):
        created = self.save().json()
        expected_versions = ["0001_initial"]
        if self.has_pgvector:
            self.semantic_client(FixtureEmbedder())
            expected_versions.append("0002_memory_embeddings")

        original = self.applied_migrations()
        self.assertEqual([row["version"] for row in original], expected_versions)
        migrate_postgres(self.path, with_embeddings=self.has_pgvector)
        with TestClient(create_app(database_url=self.path, clock=self.clock, recall_mode="lexical")) as restarted:
            path = "/v1/memories/global/language"
            self.assertEqual(restarted.get(path, headers=self.headers_a).json(), created)
        self.assertEqual(self.applied_migrations(), original)

    def applied_migrations(self):
        with connect(self.path) as db:
            return db.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()

    def copy_migrations(self):
        migrations = Path(self.enterContext(tempfile.TemporaryDirectory())) / "migrations"
        shutil.copytree(MIGRATIONS_DIR, migrations)
        self.enterContext(patch("memory_service.db.MIGRATIONS_DIR", migrations))
        return migrations

    def test_edited_applied_migration_is_rejected(self):
        created = self.save().json()
        original = self.applied_migrations()
        migrations = self.copy_migrations()
        initial = migrations / "0001_initial.sql"
        initial.write_text(initial.read_text(encoding="utf-8") + "\n-- edited after applying\n", encoding="utf-8")
        (migrations / "0003_pending.sql").write_text("CREATE TABLE pending (id TEXT);", encoding="utf-8")

        with self.assertRaisesRegex(RuntimeError, "checksum mismatch: 0001_initial"):
            migrate_postgres(self.path)

        self.assertEqual(self.applied_migrations(), original)
        with connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT to_regclass('pending') AS tbl").fetchone()["tbl"])
        path = "/v1/memories/global/language"
        self.assertEqual(self.client.get(path, headers=self.headers_a).json(), created)

    def test_upgrade_legacy_migration_ledger_preserves_data_and_timestamps(self):
        original = self.applied_migrations()[0]
        created = self.save(value="Existing PostgreSQL memory\0with a NUL").json()
        with connect(self.path) as db:
            db.execute("ALTER TABLE schema_migrations DROP COLUMN checksum")

        migrations = self.copy_migrations()
        initial = migrations / "0001_initial.sql"
        original_sql = initial.read_text(encoding="utf-8")
        initial.write_text(original_sql + "\n-- edited before ledger upgrade\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch: 0001_initial"):
            migrate_postgres(self.path)
        self.assertEqual(self.applied_migrations(), [
            {"version": original["version"], "applied_at": original["applied_at"]},
        ])

        initial.write_text(original_sql, encoding="utf-8", newline="\r\n")
        with TestClient(create_app(database_url=self.path, clock=self.clock)) as restarted:
            path = "/v1/memories/global/language"
            self.assertEqual(restarted.get(path, headers=self.headers_a).json(), created)
            self.assertEqual(MemoryAgent(restarted).chat(self.a["api_key"], "read", "PostgreSQL"),
                             f"Recalled: {created['value']}")
        self.assertEqual(self.applied_migrations(), [original])
