import hashlib
import json
import os
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from memory_service.agent import MemoryAgent
from memory_service.api import create_app
from memory_service.db import connect, is_postgres
from memory_service.embeddings import MiniLMEmbedder, unit_vector
from retrieval_eval import CASES, CORRECTED_DRINK, FACTS, OTHER_USER_FACT, FixtureEmbedder


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "memory.db")
        self.start_client(self.path)

    def clock(self):
        return self.now

    def start_client(self, path=None, *, database_url=None):
        self.now = 1000
        self.client = self.enterContext(TestClient(create_app(path, self.clock, database_url=database_url,
                                                             recall_mode="lexical")))
        self.a = self.client.post("/v1/users").json()
        self.b = self.client.post("/v1/users").json()
        self.headers_a = {"Authorization": "Bearer " + self.a["api_key"]}
        self.headers_b = {"Authorization": "Bearer " + self.b["api_key"]}

    def save(self, headers=None, **overrides):
        data = {"scope": "global", "key": "language", "value": "Prefers Python"}
        data.update(overrides)
        return self.client.put("/v1/memories", headers=headers or self.headers_a, json=data)

    def app_for_database(self, **options):
        target = {"database_url": self.path} if is_postgres(self.path) else {"db_path": self.path}
        return create_app(**target, clock=self.clock, **options)

    def restart_client(self, **options):
        return self.enterContext(TestClient(self.app_for_database(**options)))

    def semantic_client(self, embedder):
        return self.restart_client(recall_mode="semantic", embedder=embedder)

    def test_agent_recalls_pre_embedding_fact_after_default_restart(self):
        alice, bob = self.a["api_key"], self.b["api_key"]
        with TestClient(self.app_for_database(recall_mode="lexical")) as before:
            agent = MemoryAgent(before)
            self.assertEqual(agent.chat(alice, "write", "remember global/language = Prefers Python"),
                             "Saved memory (version 1)")
        with connect(self.path) as db:
            row = db.execute("SELECT * FROM memories").fetchone()
            self.assertNotIn("embedding", row.keys())

        config = {"MEMORY_DATABASE_URL": self.path if is_postgres(self.path) else "", "MEMORY_DB_PATH": self.path}
        with patch.dict(os.environ, config):
            os.environ.pop("MEMORY_RECALL_MODE", None)
            app = create_app(clock=self.clock)
        with TestClient(app) as client:
            restarted = MemoryAgent(client)
            self.assertEqual(restarted.history(alice, "write"), [])
            self.assertEqual(restarted.chat(alice, "read", "language"), "Recalled: Prefers Python")
            self.assertIn("No matching", restarted.chat(bob, "read", "language"))

    def test_semantic_activation_recalls_legacy_fact_alongside_new_vectors(self):
        with TestClient(self.app_for_database(recall_mode="lexical")) as before:
            agent = MemoryAgent(before)
            self.assertEqual(agent.chat(self.a["api_key"], "write", "remember work/language = Prefers Python"),
                             "Saved memory (version 1)")
        self.assertEqual(self.save(scope="global", value="Other scope language").status_code, 201)
        self.assertEqual(self.save(scope="work", key="expired", value="Expired language", expires_at=1001)
                         .status_code, 201)
        self.assertEqual(self.save(headers=self.headers_b, scope="work", value="Bob's language").status_code, 201)
        self.now = 1001

        self.client = self.semantic_client(FixtureEmbedder())
        self.assertEqual(self.save(scope="work", key="new", value="Prefers Go").status_code, 201)
        agent = MemoryAgent(self.client)
        self.assertTrue(agent.chat(self.a["api_key"], "read", "Python").startswith("Recalled: Prefers Python"))
        params = {"query": "language", "scope": "work"}
        response = self.client.get("/v1/recall", headers=self.headers_a, params=params)
        self.assertEqual([row["value"] for row in response.json()["memories"]], ["Prefers Python", "Prefers Go"])
        response = self.client.get("/v1/recall", headers=self.headers_a, params={**params, "limit": 1})
        self.assertEqual([row["value"] for row in response.json()["memories"]], ["Prefers Go"])

    def test_legacy_matches_leave_room_for_compatible_vector(self):
        legacy_ids = set()
        for i in range(5):
            response = self.save(key=f"legacy-{i}", value=f"Morning workout calendar reminder {i}")
            self.assertEqual(response.status_code, 201)
            legacy_ids.add(response.json()["id"])

        self.client = self.semantic_client(FixtureEmbedder())
        params = {"query": "morning workout", "scope": "global", "limit": 5}
        response = self.client.get("/v1/recall", headers=self.headers_a, params=params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual({row["id"] for row in response.json()["memories"]}, legacy_ids)

        relevant = self.save(key="exercise", value="Prefers exercising at the neighborhood gym at dawn.")
        self.assertEqual(relevant.status_code, 201)
        relevant_id = relevant.json()["id"]

        response = self.client.get("/v1/recall", headers=self.headers_a, params={**params, "mode": "semantic"})
        self.assertEqual(response.status_code, 200)
        ids = [row["id"] for row in response.json()["memories"]]
        self.assertEqual(len(ids), 5)
        self.assertIn(relevant_id, ids)
        self.assertEqual(len(legacy_ids.intersection(ids)), 4)

        with TestClient(self.app_for_database()) as default_client:
            response = default_client.get("/v1/recall", headers=self.headers_a, params=params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual({row["id"] for row in response.json()["memories"]}, legacy_ids)

    def test_lexical_correction_invalidates_existing_vector(self):
        embedder = FixtureEmbedder()
        self.client = self.semantic_client(embedder)
        self.assertEqual(self.save().status_code, 201)
        self.client = self.restart_client()
        response = self.client.patch("/v1/memories/global/language", json={"value": "Prefers Go"},
                                     headers={**self.headers_a, "If-Match": "1"})
        self.assertEqual(response.status_code, 200)
        with connect(self.path) as db:
            row = db.execute("SELECT embedding, embedding_model, embedding_revision FROM memories").fetchone()
        self.assertEqual(tuple(row[key] for key in row.keys()), (None, None, None))
        agent = MemoryAgent(self.semantic_client(embedder))
        self.assertEqual(agent.chat(self.a["api_key"], "read", "Go"), "Recalled: Prefers Go")

    def test_labelled_recall_at_five(self):
        real_model = os.getenv("MEMORY_EVAL_MINILM") == "1"
        self.client = self.semantic_client(MiniLMEmbedder() if real_model else FixtureEmbedder())
        owned = {}
        for scope, key, value in FACTS:
            expiry = 1001 if key in ("old-station", "office") else None
            response = self.save(scope=scope, key=key, value=value, expires_at=expiry)
            self.assertEqual(response.status_code, 201, response.text)
            owned[response.json()["id"]] = response.json()
        other = self.save(headers=self.headers_b, key="movies", value=OTHER_USER_FACT)
        self.assertEqual(other.status_code, 201)
        correction = self.client.patch("/v1/memories/global/drink",
                                       headers={**self.headers_a, "If-Match": "1"}, json={"value": CORRECTED_DRINK})
        self.assertEqual(correction.status_code, 200)
        owned[correction.json()["id"]] = correction.json()
        self.now = 1001

        scores = {}
        for mode in ("lexical", "semantic"):
            recalls = []
            for case in CASES:
                with self.subTest(mode=mode, case=case.label):
                    response = self.client.get("/v1/recall", headers=self.headers_a,
                                               params={"query": case.query, "scope": case.scope, "limit": 5,
                                                       "mode": mode})
                    self.assertEqual(response.status_code, 200, response.text)
                    rows = response.json()["memories"]
                    self.assertLessEqual(len(rows), 5)
                    for row in rows:
                        self.assertIn(row["id"], owned)
                        self.assertEqual(row, owned[row["id"]])
                        self.assertEqual(row["scope"], case.scope)
                        self.assertTrue(row["expires_at"] is None or row["expires_at"] > self.now)
                    if case.relevant:
                        retrieved = {(row["key"], row["version"]) for row in rows}
                        recalls.append(len(case.relevant & retrieved) / len(case.relevant))
                    else:
                        self.assertEqual(rows, [])
            scores[mode] = sum(recalls) / len(recalls) if recalls else 0
        if real_model:
            print(f"\nMiniLM Recall@5 ({'PostgreSQL' if is_postgres(self.path) else 'SQLite'}): {scores}")
        else:
            self.assertEqual(scores, {"lexical": 0.25, "semantic": 1.0})

    def test_embedding_lifecycle_and_lexical_fallback(self):
        legacy = self.save(key="legacy", value="Prefers Python").json()
        embedder = FixtureEmbedder()
        self.client = self.semantic_client(embedder)
        created = self.save().json()
        path = "/v1/memories/global/language"
        headers = {**self.headers_a, "If-Match": "1"}

        def recalled(query, mode="semantic", limit=1):
            response = self.client.get("/v1/recall", headers=self.headers_a,
                                       params={"query": query, "mode": mode, "limit": limit})
            self.assertEqual(response.status_code, 200)
            return response.json()["memories"]

        self.assertEqual(recalled("Prefers Python"), [created])
        self.assertEqual(recalled("Prefers Python", limit=2), [legacy, created])
        updated = self.client.patch(path, headers=headers, json={"value": "Prefers Go"}).json()
        self.assertEqual(updated["version"], 2)
        self.assertEqual(self.client.patch(path, headers=headers, json={"value": "Prefers Java"}).status_code, 409)
        self.assertEqual(recalled("Go"), [updated])
        with connect(self.path) as db:
            row = db.execute("SELECT CAST(embedding AS TEXT) AS vector, embedding_model, embedding_revision "
                             "FROM memories WHERE id = ?",
                             (created["id"],)).fetchone()
            self.assertEqual((row["embedding_model"], row["embedding_revision"]), (embedder.model, "1"))
            self.assertEqual(json.loads(row["vector"]),
                             unit_vector(embedder, "language: Prefers Go"))
        next_embedder = FixtureEmbedder()
        next_embedder.revision = "2"
        self.client = self.semantic_client(next_embedder)
        self.assertEqual(recalled("Go"), [updated])
        self.assertEqual(MemoryAgent(self.client).chat(self.a["api_key"], "read", "Go"), "Recalled: Prefers Go")
        self.assertEqual(recalled("Java"), [])
        self.assertEqual(recalled("Python", "lexical"), [legacy])
        self.assertEqual(recalled("Go", "lexical"), [updated])
        self.assertEqual(self.client.delete(path, headers=self.headers_a).status_code, 204)
        with connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT embedding FROM memories WHERE id = ?", (created["id"],)).fetchone())

    def test_failed_embedding_preserves_fact_and_revision(self):
        class InvalidEmbedder(FixtureEmbedder):
            def embed(self, text):
                return [float("nan")] * 384

        self.client = self.semantic_client(FixtureEmbedder())
        created = self.save().json()
        self.client = self.semantic_client(InvalidEmbedder())
        path = "/v1/memories/global/language"
        self.assertEqual(self.save(key="new").status_code, 503)
        self.assertEqual(self.client.get("/v1/memories/global/new", headers=self.headers_a).status_code, 404)
        response = self.client.patch(path, headers={**self.headers_a, "If-Match": "1"}, json={"value": "Go"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.client.get(path, headers=self.headers_a).json(), created)
        self.client = self.semantic_client(FixtureEmbedder())
        self.assertEqual(self.client.get("/v1/recall", headers=self.headers_a,
                                         params={"query": "Prefers Python"}).json()["memories"], [created])

    def test_registration_stores_only_key_digest_and_requires_auth(self):
        with connect(self.path) as db:
            row = db.execute("SELECT * FROM users WHERE id = ?", (self.a["user_id"],)).fetchone()
        self.assertEqual(row["api_key_hash"], hashlib.sha256(self.a["api_key"].encode()).hexdigest())
        self.assertNotIn(self.a["api_key"], row["api_key_hash"])
        self.assertEqual(self.client.get("/v1/recall", params={"query": "python"}).status_code, 401)
        self.assertEqual(self.client.get("/v1/recall", params={"query": "python"},
                                         headers={"Authorization": "Bearer wrong"}).status_code, 401)

    def test_isolation_for_read_recall_correction_and_deletion(self):
        self.assertEqual(self.save().status_code, 201)
        path = "/v1/memories/global/language"
        self.assertEqual(self.client.get(path, headers=self.headers_b).status_code, 404)
        self.assertEqual(self.client.get("/v1/recall", params={"query": "Python"},
                                         headers=self.headers_b).json(), {"memories": []})
        self.assertEqual(self.client.patch(path, json={"value": "Go"},
                                           headers={**self.headers_b, "If-Match": "1"}).status_code, 404)
        self.assertEqual(self.client.delete(path, headers=self.headers_b).status_code, 404)
        self.assertEqual(self.client.get(path, headers=self.headers_a).json()["value"], "Prefers Python")

    def test_revision_prevents_stale_correction_and_preserves_new_value(self):
        self.save()
        path = "/v1/memories/global/language"
        h = {**self.headers_a, "If-Match": "1"}
        self.assertEqual(self.client.patch(path, json={"value": "Prefers Go"}, headers=h).json()["version"], 2)
        self.assertEqual(self.client.patch(path, json={"value": "Prefers Java"}, headers=h).status_code, 409)
        self.assertEqual(self.save(value="Prefers Java").status_code, 409)
        self.assertEqual(self.client.get(path, headers=self.headers_a).json()["value"], "Prefers Go")
        result = self.client.get("/v1/recall", params={"query": "Go", "scope": "global"},
                                 headers=self.headers_a).json()
        self.assertEqual([m["value"] for m in result["memories"]], ["Prefers Go"])

    def test_expired_and_deleted_memories_never_recalled(self):
        self.assertEqual(self.save(expires_at=1002).status_code, 201)
        self.now = 1002
        self.assertEqual(self.client.get("/v1/memories/global/language", headers=self.headers_a).status_code, 404)
        self.assertEqual(self.client.get("/v1/recall", params={"query": "Python"},
                                         headers=self.headers_a).json(), {"memories": []})
        self.assertEqual(self.client.patch("/v1/memories/global/language", json={"value": "Go"},
                                           headers={**self.headers_a, "If-Match": "1"}).status_code, 404)
        self.assertEqual(self.client.delete("/v1/memories/global/language", headers=self.headers_a).status_code, 204)
        self.assertEqual(self.save().status_code, 201)
        self.assertEqual(self.client.delete("/v1/memories/global/language", headers=self.headers_a).status_code, 204)
        self.assertEqual(self.client.get("/v1/recall", params={"query": "Python"},
                                         headers=self.headers_a).json(), {"memories": []})

    def test_validation_and_bounded_recall(self):
        self.assertEqual(self.save(expires_at=1000).status_code, 400)
        self.assertEqual(self.save(key="../bad").status_code, 422)
        self.assertEqual(self.save(value="").status_code, 422)
        self.assertEqual(self.client.get("/v1/recall", params={"query": "Python", "limit": 21},
                                         headers=self.headers_a).status_code, 400)

    def test_recall_ranks_old_matches_with_bounded_memory(self):
        original_time = self.now
        self.now = original_time + 2
        recent = self.save(key="recent", value="Python").json()

        def add_weaker_matches(first, last):
            value = "Python " + "x" * 1800
            if is_postgres(self.path):
                value = value.encode("utf-8")
            with connect(self.path) as db:
                db.execute(
                    "WITH RECURSIVE numbers(n) AS ("
                    "SELECT CAST(? AS INTEGER) UNION ALL SELECT n + 1 FROM numbers WHERE n < ?"
                    ") INSERT INTO memories (id, user_id, scope, key, value, version, created_at, updated_at) "
                    "SELECT 'newer-' || CAST(n AS TEXT), ?, 'global', 'key-' || CAST(n AS TEXT), ?, 1, ?, ? "
                    "FROM numbers",
                    (first, last, self.a["user_id"], value, self.now - 1, self.now - 1),
                )

        def recall():
            response = self.client.get("/v1/recall", params={"query": "Python SQLite", "limit": 3},
                                       headers=self.headers_a)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([row["id"] for row in response.json()["memories"]],
                             [best["id"], recent["id"], "newer-1"])

        def measured_recall():
            tracemalloc.start()
            try:
                recall()
                return tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()

        add_weaker_matches(1, 1001)
        self.now = original_time
        best = self.save(value="Prefers Python and SQLite").json()
        self.now = original_time + 2
        recall()
        small_peak = measured_recall()
        add_weaker_matches(1002, 5001)
        large_peak = measured_recall()
        self.assertLess(large_peak, small_peak + 1024 * 1024, (small_peak, large_peak))


if __name__ == "__main__":
    unittest.main()
