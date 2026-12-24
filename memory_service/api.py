import hashlib
import os
import re
import secrets
import sqlite3
import time
import uuid
from collections.abc import Callable

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field

from .db import connect, initialize


class MemoryInput(BaseModel):
    scope: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    key: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    value: str = Field(min_length=1, max_length=2000)
    expires_at: int | None = None


class MemoryChange(BaseModel):
    value: str = Field(min_length=1, max_length=2000)
    expires_at: int | None = None


def create_app(db_path: str, clock: Callable[[], int] = lambda: int(time.time())) -> FastAPI:
    initialize(db_path)
    app = FastAPI(title="Agent Memory Service", version="0.1.0")

    def require_user(authorization: str | None = Header(default=None)) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "Bearer key required")
        key = authorization[7:]
        if not key or len(key) > 200:
            raise HTTPException(401, "Invalid key")
        digest = hashlib.sha256(key.encode()).hexdigest()
        with connect(db_path) as db:
            user = db.execute("SELECT id FROM users WHERE api_key_hash = ?", (digest,)).fetchone()
        if user is None:
            raise HTTPException(401, "Invalid key")
        return user["id"]

    def present(row: sqlite3.Row) -> dict:
        return {k: row[k] for k in ("id", "scope", "key", "value", "version", "expires_at", "created_at", "updated_at")}

    @app.post("/v1/users", status_code=status.HTTP_201_CREATED)
    def register():
        # Local demo registration. Deployments must add admission limits before exposing it publicly.
        user_id, key = str(uuid.uuid4()), secrets.token_urlsafe(32)
        with connect(db_path) as db:
            db.execute("INSERT INTO users VALUES (?, ?, ?)", (user_id, hashlib.sha256(key.encode()).hexdigest(), clock()))
        return {"user_id": user_id, "api_key": key}

    @app.get("/v1/users/me")
    def current_user(user_id: str = Depends(require_user)):
        return {"user_id": user_id}

    @app.put("/v1/memories", status_code=status.HTTP_201_CREATED)
    def add_memory(payload: MemoryInput, user_id: str = Depends(require_user)):
        now = clock()
        if payload.expires_at is not None and payload.expires_at <= now:
            raise HTTPException(400, "Expiry must be in the future")
        memory_id = str(uuid.uuid4())
        try:
            with connect(db_path) as db:
                db.execute(
                    "INSERT INTO memories VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
                    (memory_id, user_id, payload.scope, payload.key, payload.value, payload.expires_at, now, now),
                )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Memory already exists; use revision-based correction") from None
        return get_memory(payload.scope, payload.key, user_id)

    @app.get("/v1/memories/{scope}/{key}")
    def get_memory(scope: str, key: str, user_id: str = Depends(require_user)):
        with connect(db_path) as db:
            row = db.execute(
                "SELECT * FROM memories WHERE user_id = ? AND scope = ? AND key = ? "
                "AND (expires_at IS NULL OR expires_at > ?)", (user_id, scope, key, clock()),
            ).fetchone()
        if row is None:
            raise HTTPException(404, "Memory not found")
        return present(row)

    @app.patch("/v1/memories/{scope}/{key}")
    def correct_memory(scope: str, key: str, payload: MemoryChange,
                       if_match: int = Header(), user_id: str = Depends(require_user)):
        now = clock()
        if payload.expires_at is not None and payload.expires_at <= now:
            raise HTTPException(400, "Expiry must be in the future")
        with connect(db_path) as db:
            cursor = db.execute(
                "UPDATE memories SET value = ?, expires_at = ?, version = version + 1, updated_at = ? "
                "WHERE user_id = ? AND scope = ? AND key = ? AND version = ? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (payload.value, payload.expires_at, now, user_id, scope, key, if_match, now),
            )
            if cursor.rowcount != 1:
                exists = db.execute(
                    "SELECT 1 FROM memories WHERE user_id = ? AND scope = ? AND key = ? "
                    "AND (expires_at IS NULL OR expires_at > ?)", (user_id, scope, key, now),
                ).fetchone()
                raise HTTPException(409 if exists else 404, "Revision conflict" if exists else "Memory not found")
        return get_memory(scope, key, user_id)

    @app.delete("/v1/memories/{scope}/{key}", status_code=204)
    def delete_memory(scope: str, key: str, user_id: str = Depends(require_user)):
        with connect(db_path) as db:
            cursor = db.execute("DELETE FROM memories WHERE user_id = ? AND scope = ? AND key = ?",
                                (user_id, scope, key))
            if cursor.rowcount != 1:
                raise HTTPException(404, "Memory not found")

    @app.get("/v1/recall")
    def recall(query: str, scope: str | None = None, limit: int = 5,
               user_id: str = Depends(require_user)):
        if not 1 <= limit <= 20 or len(query) > 500:
            raise HTTPException(400, "Invalid query or limit")
        terms = set(re.findall(r"\w+", query.casefold()))
        if not terms:
            return {"memories": []}
        with connect(db_path) as db:
            rows = db.execute(
                "SELECT * FROM memories WHERE user_id = ? AND (? IS NULL OR scope = ?) "
                "AND (expires_at IS NULL OR expires_at > ?) "
                "ORDER BY updated_at DESC, id", (user_id, scope, scope, clock()),
            ).fetchall()
        scored = []
        for row in rows:
            words = set(re.findall(r"\w+", (row["key"] + " " + row["value"]).casefold()))
            score = len(terms & words)
            if score:
                scored.append((score, row["updated_at"], row["id"], row))
        scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
        return {"memories": [present(row) for _, _, _, row in scored[:limit]]}

    return app


app = create_app(os.getenv("MEMORY_DB_PATH", "memory.db"))
