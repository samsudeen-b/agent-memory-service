import hashlib
import os
import re
import secrets
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from heapq import nsmallest

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field

from .db import connect, initialize, is_postgres, scan


class MemoryInput(BaseModel):
    scope: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    key: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    value: str = Field(min_length=1, max_length=2000)
    expires_at: int | None = None


class MemoryChange(BaseModel):
    value: str = Field(min_length=1, max_length=2000)
    expires_at: int | None = None


def create_app(db_path: str | os.PathLike[str] | None = None, clock: Callable[[], int] = lambda: int(time.time()),
               *, database_url: str | None = None) -> FastAPI:
    if db_path is not None and database_url is not None:
        raise ValueError("Choose either a SQLite path or a PostgreSQL URL")
    from_environment = db_path is None and database_url is None
    if from_environment:
        database_url = os.getenv("MEMORY_DATABASE_URL") or None
    if database_url is not None and not is_postgres(database_url):
        raise ValueError("MEMORY_DATABASE_URL must be a PostgreSQL connection URL")
    target = database_url or os.fspath(db_path if db_path is not None else os.getenv("MEMORY_DB_PATH", "memory.db"))
    postgres = is_postgres(target)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Importing the server app must not open the default database during tests or demos.
        if from_environment:
            initialize(target)
        yield

    if not from_environment:
        initialize(target)

    app = FastAPI(title="Agent Memory Service", version="0.1.0", lifespan=lifespan)

    def require_user(authorization: str | None = Header(default=None)) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "Bearer key required")
        key = authorization[7:]
        if not key or len(key) > 200:
            raise HTTPException(401, "Invalid key")
        digest = hashlib.sha256(key.encode()).hexdigest()
        with connect(target) as db:
            user = db.execute("SELECT id FROM users WHERE api_key_hash = ?", (digest,)).fetchone()
        if user is None:
            raise HTTPException(401, "Invalid key")
        return user["id"]

    def memory_value(row) -> str:
        return row["value"].decode("utf-8") if postgres else row["value"]

    def present(row) -> dict:
        result = {k: row[k] for k in ("id", "scope", "key", "value", "version", "expires_at", "created_at", "updated_at")}
        result["value"] = memory_value(row)
        return result

    @app.post("/v1/users", status_code=status.HTTP_201_CREATED)
    def register():
        # Local demo registration. Deployments must add admission limits before exposing it publicly.
        user_id, key = str(uuid.uuid4()), secrets.token_urlsafe(32)
        with connect(target) as db:
            db.execute("INSERT INTO users (id, api_key_hash, created_at) VALUES (?, ?, ?)",
                       (user_id, hashlib.sha256(key.encode()).hexdigest(), clock()))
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
        value = payload.value.encode("utf-8") if postgres else payload.value
        with connect(target) as db:
            row = db.execute(
                "INSERT INTO memories (id, user_id, scope, key, value, version, expires_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?) ON CONFLICT (user_id, scope, key) DO NOTHING RETURNING *",
                (memory_id, user_id, payload.scope, payload.key, value, payload.expires_at, now, now),
            ).fetchone()
            if row is None:
                raise HTTPException(409, "Memory already exists; use revision-based correction")
        return present(row)

    def check_address(scope: str, key: str) -> None:
        # PostgreSQL TEXT parameters cannot contain NUL. Such addresses cannot be created through the API.
        if postgres and ("\0" in scope or "\0" in key):
            raise HTTPException(404, "Memory not found")

    @app.get("/v1/memories/{scope}/{key}")
    def get_memory(scope: str, key: str, user_id: str = Depends(require_user)):
        check_address(scope, key)
        with connect(target) as db:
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
        check_address(scope, key)
        value = payload.value.encode("utf-8") if postgres else payload.value
        with connect(target) as db:
            row = db.execute(
                "UPDATE memories SET value = ?, expires_at = ?, version = version + 1, updated_at = ? "
                "WHERE user_id = ? AND scope = ? AND key = ? AND version = ? "
                "AND (expires_at IS NULL OR expires_at > ?) RETURNING *",
                (value, payload.expires_at, now, user_id, scope, key, if_match, now),
            ).fetchone()
            if row is None:
                exists = db.execute(
                    "SELECT 1 FROM memories WHERE user_id = ? AND scope = ? AND key = ? "
                    "AND (expires_at IS NULL OR expires_at > ?)", (user_id, scope, key, now),
                ).fetchone()
                raise HTTPException(409 if exists else 404, "Revision conflict" if exists else "Memory not found")
        return present(row)

    @app.delete("/v1/memories/{scope}/{key}", status_code=204)
    def delete_memory(scope: str, key: str, user_id: str = Depends(require_user)):
        check_address(scope, key)
        with connect(target) as db:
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
        if not terms or (postgres and scope is not None and "\0" in scope):
            return {"memories": []}

        def matches(rows):
            for row in rows:
                words = set(re.findall(r"\w+", (row["key"] + " " + memory_value(row)).casefold()))
                score = len(terms & words)
                if score:
                    yield (-score, -row["updated_at"], row["id"], row)

        sql = (
            "SELECT * FROM memories WHERE user_id = ? AND (CAST(? AS TEXT) IS NULL OR scope = ?) "
            "AND (expires_at IS NULL OR expires_at > ?)"
        )
        with connect(target) as db, scan(db, sql, (user_id, scope, scope, clock())) as rows:
            best = nsmallest(limit, matches(rows), key=lambda match: match[:3])
        return {"memories": [present(row) for _, _, _, row in best]}

    return app


app = create_app()
