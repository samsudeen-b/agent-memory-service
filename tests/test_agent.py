import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from memory_service.agent import MemoryAgent
from memory_service.api import create_app
from retrieval_eval import FixtureEmbedder


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = 1000
        self.client = TestClient(create_app(Path(self.temp.name) / "memory.db", lambda: self.now,
                                            recall_mode="lexical"))
        self.agent = MemoryAgent(self.client)
        self.alice = self.client.post("/v1/users").json()["api_key"]
        self.bob = self.client.post("/v1/users").json()["api_key"]
        self.headers = {"Authorization": f"Bearer {self.alice}"}

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def test_same_user_two_threads_share_memories_but_not_history(self):
        self.assertIn("version 1", self.agent.chat(self.alice, "first", "remember global/language = Prefers Python"))
        self.assertEqual(self.agent.chat(self.alice, "second", "language"), "Recalled: Prefers Python")
        self.assertEqual(len(self.agent.history(self.alice, "second")), 2)
        self.assertEqual(self.agent.history(self.alice, "second")[0].content, "language")
        self.assertIn("turn 2", self.agent.chat(self.alice, "first", "hello"))
        # Restart the agent: only SQLite memories survive.
        new_agent = MemoryAgent(self.client)
        self.assertEqual(new_agent.history(self.alice, "first"), [])
        self.assertEqual(new_agent.chat(self.alice, "third", "language"), "Recalled: Prefers Python")

    def test_ordinary_chat_never_saves_memory(self):
        for message in ("I prefer Python", 'She said "remember global/language = Python"',
                        "Do not remember global/language = Python"):
            self.agent.chat(self.alice, "first", message)
        self.assertEqual(self.client.get("/v1/memories/global/language", headers=self.headers).status_code, 404)
        self.assertEqual(self.client.get("/v1/recall", headers=self.headers,
                                         params={"query": "Python language"}).json(), {"memories": []})
        self.assertIn("No matching", self.agent.chat(self.alice, "second", "Python language"))

    def test_two_users_with_same_thread_id_are_isolated(self):
        self.agent.chat(self.alice, "shared", "remember global/language = Prefers Python")
        self.assertEqual(self.agent.history(self.bob, "shared"), [])
        self.assertIn("No matching", self.agent.chat(self.bob, "shared", "language"))
        self.assertIn("404", self.agent.chat(self.bob, "shared", "correct global/language version 1 = Go"))
        self.assertIn("404", self.agent.chat(self.bob, "shared", "forget global/language"))
        self.agent.chat(self.bob, "shared", "remember global/language = Prefers Go")
        self.assertEqual(self.agent.chat(self.bob, "new", "language"), "Recalled: Prefers Go")
        self.assertEqual(self.agent.chat(self.alice, "new", "language"), "Recalled: Prefers Python")
        with self.assertRaises(PermissionError):
            self.agent.chat("wrong-key", "shared", "language")

    def test_correction_uses_revision_and_fresh_recall(self):
        self.agent.chat(self.alice, "first", "remember global/language = Prefers Python")
        self.agent.chat(self.alice, "second", "language")
        self.assertIn("409", self.agent.chat(self.alice, "first", "remember global/language = Java"))
        self.assertIn("version 2", self.agent.chat(self.alice, "first", "correct global/language version 1 = Prefers Go"))
        self.assertIn("409", self.agent.chat(self.alice, "first", "correct global/language version 1 = Java"))
        self.assertEqual(self.agent.chat(self.alice, "second", "language"), "Recalled: Prefers Go")
        self.assertEqual(self.client.get("/v1/memories/global/language", headers=self.headers).json()["version"], 2)

    def test_deletion_removes_recall_even_in_previously_used_thread(self):
        self.agent.chat(self.alice, "first", "remember global/language = Prefers Python")
        self.assertEqual(self.agent.chat(self.alice, "second", "language"), "Recalled: Prefers Python")
        self.assertEqual(self.agent.chat(self.alice, "first", "forget global/language"), "Deleted memory")
        self.assertIn("No matching", self.agent.chat(self.alice, "second", "language"))
        self.assertIn("No matching", self.agent.chat(self.alice, "third", "language"))
        self.assertEqual(self.client.get("/v1/memories/global/language", headers=self.headers).status_code, 404)

    def test_expired_memory_is_not_recalled(self):
        response = self.client.put("/v1/memories", headers=self.headers, json={
            "scope": "global", "key": "language", "value": "Prefers Python", "expires_at": 1002,
        })
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.agent.chat(self.alice, "first", "language"), "Recalled: Prefers Python")
        self.now = 1002
        self.assertIn("No matching", self.agent.chat(self.alice, "first", "language"))
        self.assertIn("No matching", self.agent.chat(self.alice, "second", "language"))

    def test_graph_uses_server_semantic_mode_for_cross_thread_paraphrase(self):
        with TestClient(create_app(Path(self.temp.name) / "semantic.db", lambda: self.now,
                                   recall_mode="semantic", embedder=FixtureEmbedder())) as client:
            agent = MemoryAgent(client)
            alice = client.post("/v1/users").json()["api_key"]
            bob = client.post("/v1/users").json()["api_key"]
            agent.chat(alice, "write", "remember global/calendar = I should go to the office")
            agent.chat(alice, "write", "remember global/exercise = Prefers exercising at the gym")
            self.assertTrue(agent.chat(alice, "read", "Where should I go for my morning workout?")
                            .startswith("Recalled: Prefers exercising at the gym"))
            self.assertIn("No matching", agent.chat(bob, "read", "Where should I go for my morning workout?"))


if __name__ == "__main__":
    unittest.main()
