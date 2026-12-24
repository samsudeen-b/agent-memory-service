# Agent Memory Service

## Problem
An assistant should remember useful facts across conversations, permit corrections and deletion, and avoid returning one user's memories to another user. A stale or expired preference must not be treated as current.

## Milestone 1: explicit memory API (implemented)
- Register a user and issue a random API key once. Store only its SHA-256 digest.
- Persist memories in SQLite for a local demo. Require authentication on every memory operation and scope every query by authenticated user ID.
- Save a fact under a stable `key` and `scope`. Creating a memory with an existing user, scope, and key returns `409 Conflict`. Updating an existing memory requires `If-Match` and increments its version.
- Support optional expiry, explicit deletion, and deterministic token-overlap retrieval. Never return deleted or expired memories.
- Test isolation, token hashing, expiry, stale revisions, and retrieval.

## Milestone 2A: agent integration (implemented)
- LangGraph workflow with in-process conversation checkpoints scoped by authenticated user and thread.
- Long-term memories backed by the existing SQLite REST API. Explicit user commands authorize writes, revision-based correction and deletion.
- Deterministic response generator, cross-thread recall, isolation and expiry tests, and a runnable Windows demo.

## Milestone 2B: semantic retrieval and memory extraction
- Part 1: PostgreSQL backend and versioned SQL migrations. Keep the SQLite demo and the existing API contract, and test transactional corrections against a dedicated PostgreSQL database.
- Part 2: local MiniLM embeddings, exact cosine ranking with pgvector, and a labelled Recall@5 evaluation. Lexical recall remains the upgrade default on both backends. Semantic activation is opt-in with `MEMORY_RECALL_MODE=semantic`, the cached model, and pgvector on PostgreSQL.
- Semantic recall reserves at least one slot for cosine ranking with the active embedding model and revision. Token matches with missing or incompatible embeddings appear first and can use up to `limit - 1` slots, or the full limit when no eligible compatible vectors exist. Activation performs no bulk backfill. Legacy facts need token overlap until a semantic correction generates a compatible embedding. Both stages enforce the existing user, scope and expiry filters.
- The upgrade regression saves a pre-embedding fact, restarts the app, and recalls it through the agent on SQLite and PostgreSQL. PostgreSQL lexical tests can run without pgvector. Its semantic tests require the extension in the dedicated test database.
- Planned: extract candidate memories from conversations with validation and deduplication. External content cannot authorize memory writes.

## Milestone 3: reliability and operations (planned)
- Audit history of corrections, deletion and retention policy, rotation/revocation of API keys, bounded requests and rate limits.
- Metrics for useful retrieval, stale memory, cross-user leakage, latency and cost; negative tests and reproducible demos.

The resume description may mention a feature only after its code, tests and documentation are verified.
