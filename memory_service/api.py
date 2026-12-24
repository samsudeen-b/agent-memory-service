import hashlib
import json
import os
import re
import secrets
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from heapq import nsmallest
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field

from .db import connect, initialize, is_postgres, scan
from .embeddings import Embedder, MiniLMEmbedder, unit_vector


RecallMode = Literal["lexical", "semantic"]
MEMORY_FIELDS = ("id", "scope", "key", "value", "version", "expires_at", "created_at", "updated_at")
MEMORY_COLUMNS = ", ".join(MEMORY_FIELDS)


class MemoryInput(BaseModel):
    scope: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    key: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    value: str = Field(min_length=1, max_length=2000)
    expires_at: int | None = None


class MemoryChange(BaseModel):
    value: str = Field(min_length=1, max_length=2000)
    expires_at: int | None = None


def create_app(db_path: str | os.PathLike[str] | None = None, clock: Callable[[], int] = lambda: int(time.time()),
               *, database_url: str | None = None, embedder: Embedder | None = None,
               recall_mode: RecallMode | None = None) -> FastAPI:
    if db_path is not None and database_url is not None:
        raise ValueError("Choose either a SQLite path or a PostgreSQL URL")
    from_environment = db_path is None and database_url is None
    if from_environment:
        database_url = os.getenv("MEMORY_DATABASE_URL") or None
    if database_url is not None and not is_postgres(database_url):
        raise ValueError("MEMORY_DATABASE_URL must be a PostgreSQL connection URL")
    target = database_url or os.fspath(db_path if db_path is not None else os.getenv("MEMORY_DB_PATH", "memory.db"))
    postgres = is_postgres(target)
    if recall_mode is None:
        recall_mode = os.getenv("MEMORY_RECALL_MODE", "lexical") if from_environment else "lexical"
    if recall_mode not in ("semantic", "lexical"):
        raise ValueError("MEMORY_RECALL_MODE must be semantic or lexical")
    semantic_enabled = recall_mode == "semantic"
    if semantic_enabled:
        embedder = embedder if embedder is not None else MiniLMEmbedder()
    vector_parameter = "CAST(? AS public.vector)" if postgres else "?"

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Importing the server app must not open the default database during tests or demos.
        if from_environment:
            initialize(target, with_embeddings=semantic_enabled)
        yield

    if not from_environment:
        initialize(target, with_embeddings=semantic_enabled)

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
        result = {key: row[key] for key in MEMORY_FIELDS}
        result["value"] = memory_value(row)
        return result

    def embed(text: str) -> list[float]:
        try:
            return unit_vector(embedder, text)
        except Exception:
            raise HTTPException(503, "Embedding unavailable; check local model setup") from None

    def embedding_fields(key: str, value: str) -> tuple:
        return json.dumps(embed(f"{key}: {value}")), embedder.model, embedder.revision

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
        columns = "id, user_id, scope, key, value, version, expires_at, created_at, updated_at"
        placeholders = "?, ?, ?, ?, ?, 1, ?, ?, ?"
        params = (memory_id, user_id, payload.scope, payload.key, value, payload.expires_at, now, now)
        if semantic_enabled:
            columns += ", embedding, embedding_model, embedding_revision"
            placeholders += f", {vector_parameter}, ?, ?"
            params += embedding_fields(payload.key, payload.value)
        with connect(target) as db:
            row = db.execute(
                f"INSERT INTO memories ({columns}) VALUES ({placeholders}) "
                f"ON CONFLICT (user_id, scope, key) DO NOTHING RETURNING {MEMORY_COLUMNS}",
                params,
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
                f"SELECT {MEMORY_COLUMNS} FROM memories WHERE user_id = ? AND scope = ? AND key = ? "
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
        changes = "value = ?, expires_at = ?, version = version + 1, updated_at = ?"
        params = (value, payload.expires_at, now)
        if semantic_enabled:
            changes += f", embedding = {vector_parameter}, embedding_model = ?, embedding_revision = ?"
            params += embedding_fields(key, payload.value)
        with connect(target) as db:
            row = db.execute(
                f"UPDATE memories SET {changes} "
                "WHERE user_id = ? AND scope = ? AND key = ? AND version = ? "
                "AND (expires_at IS NULL OR expires_at > ?) RETURNING *",
                (*params, user_id, scope, key, if_match, now),
            ).fetchone()
            if row is None:
                exists = db.execute(
                    "SELECT 1 FROM memories WHERE user_id = ? AND scope = ? AND key = ? "
                    "AND (expires_at IS NULL OR expires_at > ?)", (user_id, scope, key, now),
                ).fetchone()
                raise HTTPException(409 if exists else 404, "Revision conflict" if exists else "Memory not found")
            if not semantic_enabled and "embedding" in row.keys() and row["embedding"] is not None:
                # The update holds the write lock, so schema and vector invalidation stay in this transaction.
                db.execute("UPDATE memories SET embedding = NULL, embedding_model = NULL, embedding_revision = NULL "
                           "WHERE id = ?", (row["id"],))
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
               mode: RecallMode | None = None, user_id: str = Depends(require_user)):
        if not 1 <= limit <= 20 or len(query) > 500:
            raise HTTPException(400, "Invalid query or limit")
        if postgres and scope is not None and "\0" in scope:
            return {"memories": []}
        filters = "user_id = ? AND (CAST(? AS TEXT) IS NULL OR scope = ?) AND (expires_at IS NULL OR expires_at > ?)"
        params = (user_id, scope, scope, clock())
        if (mode or recall_mode) == "semantic":
            if not semantic_enabled:
                raise HTTPException(503, "Semantic recall is disabled on this server")
            return {"memories": semantic_recall(query, filters, params, limit)}
        return {"memories": lexical_recall(query, filters, params, limit)}

    def semantic_recall(query, filters, params, limit):
        if not query.strip():
            return []
        compatible = "(embedding IS NOT NULL AND COALESCE(embedding_model = ? AND embedding_revision = ?, FALSE))"
        params += (embedder.model, embedder.revision)
        legacy_matches = lexical_recall(query, f"{filters} AND NOT {compatible}", params, limit)
        filters += f" AND {compatible}"
        if len(legacy_matches) == limit:
            with connect(target) as db:
                if db.execute(f"SELECT 1 FROM memories WHERE {filters} LIMIT 1", params).fetchone() is None:
                    return legacy_matches

        # Reserve at least one slot for compatible vectors, even when the legacy list is full.
        fallback = legacy_matches[:limit - 1]
        remaining = limit - len(fallback)
        if fallback:
            # A concurrent correction can make a fallback row compatible between the two scans.
            placeholders = ", ".join("?" for _ in fallback)
            filters += f" AND id NOT IN ({placeholders})"
            params += tuple(row["id"] for row in fallback)

        query_vector = embed(query)
        if postgres:
            with connect(target) as db:
                rows = db.execute(
                    f"SELECT {MEMORY_COLUMNS} FROM memories WHERE {filters} "
                    "ORDER BY embedding OPERATOR(public.<=>) CAST(? AS public.vector), updated_at DESC, id "
                    "LIMIT ?", (*params, json.dumps(query_vector), remaining),
                ).fetchall()
            vectors = [present(row) for row in rows]
        else:
            def semantic_matches(rows):
                for row in rows:
                    similarity = sum(a * b for a, b in zip(query_vector, json.loads(row["embedding"]), strict=True))
                    yield (-similarity, -row["updated_at"], row["id"], row)

            vectors = ranked(f"SELECT {MEMORY_COLUMNS}, embedding FROM memories WHERE {filters}",
                             params, remaining, semantic_matches)
        return fallback + vectors if vectors else legacy_matches

    def lexical_recall(query, filters, params, limit):
        terms = set(re.findall(r"\w+", query.casefold()))
        if not terms:
            return []

        def matches(rows):
            for row in rows:
                words = set(re.findall(r"\w+", (row["key"] + " " + memory_value(row)).casefold()))
                score = len(terms & words)
                if score:
                    yield (-score, -row["updated_at"], row["id"], row)

        return ranked(f"SELECT {MEMORY_COLUMNS} FROM memories WHERE {filters}", params, limit, matches)

    def ranked(sql, params, limit, matches):
        with connect(target) as db, scan(db, sql, params) as rows:
            best = nsmallest(limit, matches(rows), key=lambda match: match[:3])
        return [present(row) for _, _, _, row in best]

    return app


app = create_app()
