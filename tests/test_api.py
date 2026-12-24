import hashlib
import tempfile
import tracemalloc
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from memory_service.api import create_app
from memory_service.db import connect, is_postgres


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
        self.client = self.enterContext(TestClient(create_app(path, self.clock, database_url=database_url)))
        self.a = self.client.post("/v1/users").json()
        self.b = self.client.post("/v1/users").json()
        self.headers_a = {"Authorization": "Bearer " + self.a["api_key"]}
        self.headers_b = {"Authorization": "Bearer " + self.b["api_key"]}

    def save(self, headers=None, **overrides):
        data = {"scope": "global", "key": "language", "value": "Prefers Python"}
        data.update(overrides)
        return self.client.put("/v1/memories", headers=headers or self.headers_a, json=data)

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
