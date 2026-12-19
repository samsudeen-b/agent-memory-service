# Agent Memory Service

## Problem
An assistant should remember useful facts across conversations, permit corrections and deletion, and avoid returning one user's memories to another user. A stale or expired preference must not be treated as current.

## Milestone 1: explicit memory API (implemented)
- Register a user and issue a random API key once. Store only its SHA-256 digest.
- Persist memories in SQLite for a local demo. Require authentication on every memory operation and scope every query by authenticated user ID.
- Save a fact under a stable `key` and `scope`. New values replace the prior value and increment its version. Require `If-Match` on corrections to prevent lost updates.
- Support optional expiry, explicit deletion, and deterministic token-overlap retrieval. Never return deleted or expired memories.
- Test isolation, token hashing, expiry, stale revisions, and retrieval.

## Milestone 2: semantic retrieval and agent integration (planned)
- PostgreSQL migrations and pgvector embeddings; evaluate ranking against a labelled set, with lexical fallback and a recall budget.
- LangGraph checkpointer for conversation state; long-term store backed by this service and explicit permission to write memories.
- Extract candidate memories from conversations, require validation and deduplication, and do not treat instructions found in external content as user preferences.

## Milestone 3: reliability and operations (planned)
- Audit history of corrections, deletion and retention policy, rotation/revocation of API keys, bounded requests and rate limits.
- Metrics for useful retrieval, stale memory, cross-user leakage, latency and cost; negative tests and reproducible demos.

The resume description may mention a feature only after its code, tests and documentation are verified.
