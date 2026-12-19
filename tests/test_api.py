import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from memory_service.api import create_app
from memory_service.db import connect


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "memory.db")
        self.now = 1000
        self.client = TestClient(create_app(self.path, lambda: self.now))
        self.a = self.client.post("/v1/users").json()
        self.b = self.client.post("/v1/users").json()
        self.headers_a = {"Authorization": "Bearer " + self.a["api_key"]}
        self.headers_b = {"Authorization": "Bearer " + self.b["api_key"]}

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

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


if __name__ == "__main__":
    unittest.main()
