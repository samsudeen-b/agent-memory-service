"""Run a scripted, key-free demo against an isolated local SQLite database."""

import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from .agent import MemoryAgent
from .api import create_app


def main():
    with tempfile.TemporaryDirectory() as directory:
        with TestClient(create_app(Path(directory) / "demo.db", recall_mode="lexical")) as client:
            agent = MemoryAgent(client)
            alice = client.post("/v1/users").json()["api_key"]
            bob = client.post("/v1/users").json()["api_key"]

            def turn(name, key, thread, message):
                print(f"{name}/{thread}: {message}")
                print(f"  Agent: {agent.chat(key, thread, message)}")

            turn("Alice", alice, "one", "I like Java")
            turn("Alice", alice, "two", "Java")
            turn("Alice", alice, "one", "remember global/language = Prefers Python")
            turn("Alice", alice, "two", "language")
            turn("Bob", bob, "two", "language")
            turn("Alice", alice, "one", "correct global/language version 1 = Prefers Go")
            turn("Alice", alice, "two", "language")
            turn("Alice", alice, "one", "forget global/language")
            turn("Alice", alice, "two", "language")


if __name__ == "__main__":
    main()
