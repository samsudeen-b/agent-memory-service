# Agent Memory Service

A small, testable service for remembering explicit user facts across conversations. The LangGraph workflow uses a user-scoped REST API with deterministic recall and an offline response stub. **Milestone 2B part 1** adds PostgreSQL as an optional backend. Semantic retrieval, embeddings and candidate extraction are planned in [PLAN.md](PLAN.md).

## Why this exists

An agent needs to recall a preference in a later conversation, but must not mix users, repeat expired information, or silently overwrite a newer correction. The API treats a memory as `(user, scope, key, value, version)`; the client decides which statements are worth saving.

## Windows PowerShell setup

With Python 3.11 or newer installed, run the following from the project folder:

```powershell
Set-Location 'C:\Users\UY\Documents\agent-memory-service'
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Run the LangGraph demo

```powershell
.\.venv\Scripts\python.exe -m memory_service.demo
```

The demo uses FastAPI's test client to call the real API in the same process and registers two temporary users. It needs no paid AI key or running server. Alice mentions Java in one thread, and another thread finds no saved Java memory. She explicitly saves Python, recalls it in a second thread, corrects it to Go and deletes it. Bob uses the same thread name as Alice and sees only his own memories. Demo data lives in a temporary SQLite database.

### Graph and memory lifecycle

```mermaid
flowchart TD
    Start([New human message]) --> Route{Check explicit command}
    Route -->|remember| Save[PUT memory]
    Route -->|correct| Correct[PATCH with If-Match]
    Route -->|forget| Delete[DELETE memory]
    Route -->|ordinary chat| Recall[GET recall and generate reply]
    Save --> End([Append reply and end])
    Correct --> End
    Delete --> End
    Recall --> End
```

`MemoryAgent.chat(api_key, thread_id, message)` authenticates with `GET /v1/users/me` before invoking the graph. LangGraph's `InMemorySaver` keeps messages under a thread identifier combining the authenticated user ID and the thread name. The same user can continue a conversation, and two users can safely reuse a thread name. The checkpoints are local to the agent process and disappear on restart.

SQLite or PostgreSQL provides durable long-term storage. Every graph memory operation uses the authenticated REST API, which enforces user scope, expiry and revision checks. The graph retrieves fresh matching memories on ordinary chat turns. The deterministic response stub uses these current results and the conversation turn count, with no external model calls. Retrieved records are kept out of the checkpoint state, although historical messages may contain facts that were previously said or recalled. Deletion removes the long-term memory and future recall, while past transcripts are retained in the running process.

For this milestone, explicit permission uses a small command syntax. The entire latest user message must match one of these forms:

| Command | Effect |
| --- | --- |
| `remember global/language = Prefers Python` | Create a fact and return its version |
| `correct global/language version 1 = Prefers Go` | Correct the specified revision |
| `forget global/language` | Delete the fact |
| `language` | Recall matching stored facts |

Use a stable `scope/key` with letters, digits, underscores or hyphens. A duplicate save or stale correction returns a conflict. Ordinary text, such as `I prefer Python`, stays in its own conversation history. Optional expiry remains available through the REST API. The demo is designed for sequential turns within a process.

### Tests in plain language

| Agent test | What it demonstrates |
| --- | --- |
| Same user, two threads | A saved fact follows Alice between chats, each chat has its own history, and stored facts survive an agent restart. |
| Ordinary chat | Statements and quoted or negated commands do not create memories. |
| Two users | Alice and Bob can reuse a thread name without seeing each other's chats or memories, and incorrect credentials are rejected. |
| Correction | The new revision is recalled immediately, and duplicate saves and stale revisions fail. |
| Deletion | A previously recalled fact disappears from future recall in both old and new threads. |
| Expiry | A test clock advances to the expiry time and recall stops returning the expired fact. |

The API contract tests run against temporary SQLite databases and can also run against PostgreSQL. They cover hashed bearer keys, authentication, user isolation, version conflicts, expiry, deletion, and recall limits. PostgreSQL tests also check composite uniqueness, two concurrent corrections and repeatable migration startup.

## Run the REST API server with SQLite

```powershell
Remove-Item Env:MEMORY_DATABASE_URL -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe -m uvicorn memory_service.api:app --host 127.0.0.1 --port 8002
```

Open `http://127.0.0.1:8002/docs` for the API documentation. SQLite uses `memory.db` in the current directory by default. Set `$env:MEMORY_DB_PATH` before launch to use another SQLite file. Git ignores local `.db` files.

## Set up PostgreSQL on Windows

Install PostgreSQL 17 with the command-line tools and start its Windows service. In PowerShell, run the following as the PostgreSQL administrator. Adjust the executable path and port if you chose different installer settings. The interactive `\password` commands prompt for the new roles' passwords without including them in the command text.

```powershell
$psql = 'C:\Program Files\PostgreSQL\17\bin\psql.exe'
& $psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -v ON_ERROR_STOP=1
```

At the `psql` prompt, run these commands once:

```sql
CREATE ROLE agent_memory_app LOGIN;
\password agent_memory_app
CREATE DATABASE agent_memory OWNER agent_memory_app;
CREATE ROLE agent_memory_test_runner LOGIN;
\password agent_memory_test_runner
CREATE DATABASE agent_memory_test OWNER agent_memory_test_runner;
\q
```

From the project folder, configure PostgreSQL and run the API in the same PowerShell window:

```powershell
$secret = Read-Host 'PostgreSQL password for agent_memory_app' -AsSecureString
$encodedPassword = [Uri]::EscapeDataString([System.Net.NetworkCredential]::new('', $secret).Password)
$env:MEMORY_DATABASE_URL = "postgresql://agent_memory_app:${encodedPassword}@127.0.0.1:5432/agent_memory"
Remove-Variable secret, encodedPassword
.\.venv\Scripts\python.exe -m uvicorn memory_service.api:app --host 127.0.0.1 --port 8002
Remove-Item Env:MEMORY_DATABASE_URL
```

`MEMORY_DATABASE_URL` takes precedence over `MEMORY_DB_PATH` when set. The URL stays in the current PowerShell process and is inherited by the server it launches. Keep it out of tracked files, terminal output, and pasted logs. The server applies pending SQL migrations at startup. The LangGraph demo still uses its own temporary SQLite database.

If Windows Application Control blocks Psycopg's bundled DLL, run these commands before launching the server or integration tests. Psycopg will use the PostgreSQL client library from the installed Windows package.

```powershell
$env:Path = 'C:\Program Files\PostgreSQL\17\bin;' + $env:Path
$env:PSYCOPG_IMPL = 'python'
```

### Run the PostgreSQL integration tests

From the project folder, use the dedicated test database:

```powershell
$secret = Read-Host 'PostgreSQL password for agent_memory_test_runner' -AsSecureString
$encodedPassword = [Uri]::EscapeDataString([System.Net.NetworkCredential]::new('', $secret).Password)
$env:MEMORY_TEST_DATABASE_URL = "postgresql://agent_memory_test_runner:${encodedPassword}@127.0.0.1:5432/agent_memory_test"
Remove-Variable secret, encodedPassword
try {
    .\.venv\Scripts\python.exe -m unittest discover -s tests -v
} finally {
    Remove-Item Env:MEMORY_TEST_DATABASE_URL
}
```

For just the integration tests, use `-p test_postgres.py` after `-s tests`. With the test URL unset, discovery skips PostgreSQL tests and runs the SQLite API and LangGraph tests. The PostgreSQL suite checks that the connected database name ends in `_test`. Each test creates and cleans up its own schema inside that database.

### PostgreSQL schema and transactions

- `users` holds each user's ID, the SHA-256 digest of their bearer key, and their creation time. The server hashes the key supplied in a request and uses the digest to find the user ID.
- `memories` holds each fact and its owner, scope, key, revision, and timestamps. PostgreSQL stores the fact as UTF-8 bytes so every string accepted by the SQLite API can round-trip. The unique constraint on `(user_id, scope, key)` allows two users to save the same address. The same user can also reuse a key in different scopes. Every read or write uses the authenticated user's ID. Read, recall and correction ignore records at or past their expiry. Deletion can remove expired records too.
- `schema_migrations` records which numbered SQL files ran and their checksums. At startup, the server verifies the checksums of applied migrations before running pending migrations. If an edit to an applied SQL file causes a checksum mismatch, startup fails. Startup locks migration execution so two workers cannot apply files at the same time. PostgreSQL commits the schema changes and their ledger entries together. On failure it rolls them back, and the next startup can retry them. Add a new numbered file for future schema changes.

Think of `If-Match` as the revision printed on the copy you read. The correction issues one SQL statement that finds a live row with your user ID, address and expected revision, updates it, and increments the revision. If two requests both supply revision 1, PostgreSQL lets one update the row first. The other waits for that transaction and checks the condition again. Once the first commits revision 2, the second request gets `409 Conflict`. If the request has no live row for that user and address, it gets `404`. The successful response comes from the row returned by its own update.

### Existing SQLite data

Switching the backend starts with the data already in the chosen database. PostgreSQL startup never reads or imports `memory.db`. An import is unnecessary for a fresh PostgreSQL setup. If existing data needs to move, use an explicit importer with a SQLite snapshot opened read-only and a separately named PostgreSQL destination. Its default dry run should report row counts, expired rows and conflicts without exposing keys or memory values. After reviewing that report, an explicit apply should use one PostgreSQL transaction, preserve IDs, key digests, revisions and timestamps, and roll back on any conflict. Verify counts and sample API reads before switching the server URL. The import plan leaves the original SQLite file available for rollback.

## Try it in a second PowerShell terminal

```powershell
$base = 'http://127.0.0.1:8002/v1'
$user = Invoke-RestMethod -Method Post -Uri "$base/users"
$headers = @{ Authorization = "Bearer $($user.api_key)" }
$body = @{ scope = 'global'; key = 'language'; value = 'Prefers Python' } | ConvertTo-Json
$memory = Invoke-RestMethod -Method Put -Uri "$base/memories" -Headers $headers -ContentType 'application/json' -Body $body
Invoke-RestMethod -Uri "$base/recall?query=Python" -Headers $headers
$correction = @{ value = 'Prefers Go' } | ConvertTo-Json
Invoke-RestMethod -Method Patch -Uri "$base/memories/global/language" -Headers ($headers + @{ 'If-Match' = [string]$memory.version }) -ContentType 'application/json' -Body $correction
Invoke-RestMethod -Uri "$base/recall?query=Go" -Headers $headers
```

The bearer key is shown once at registration. `If-Match` supplies the version being corrected. A stale version returns `409`. A different user's key cannot read, alter or delete this memory.

## API contract

| Method and path | Purpose |
| --- | --- |
| `POST /v1/users` | Issue a local demo key; only its hash is stored |
| `GET /v1/users/me` | Resolve the authenticated user's ID |
| `PUT /v1/memories` | Create an explicit memory; a duplicate key returns `409` |
| `GET /v1/memories/{scope}/{key}` | Read a live memory |
| `PATCH /v1/memories/{scope}/{key}` | Correct it with `If-Match` version |
| `DELETE /v1/memories/{scope}/{key}` | Delete it |
| `GET /v1/recall?query=...&scope=...&limit=5` | Deterministic word overlap recall |

Recall scans the authenticated user's live memory rows, filtered by scope when provided. It fetches rows in batches on PostgreSQL and iterates over them on SQLite. As it scores rows by word overlap, recall keeps only the best matches up to the requested `limit` in Python memory, alongside the rows currently being scanned.

Registration is unrestricted for the **local demo only**. Authentication hardening, registration admission limits and vector retrieval are future milestones. Do not expose this version to the public internet.

## Resume wording after verification

**Agent Memory Service** | Python, FastAPI, SQLite, REST APIs, LangGraph, Python unittest

- Built a user-scoped memory API with persistent preferences, versioned correction, expiration, deletion and deterministic recall.
- Integrated a LangGraph workflow with per-user conversation checkpoints, explicit memory commands and cross-thread recall through the REST API.
- Tested user and thread isolation, revision conflicts, deletion, expiry and explicit-save behavior using a deterministic response stub.

Add PostgreSQL to the resume after verifying the integration suite against a dedicated database. Add pgvector and semantic retrieval after those features are implemented and verified.
