# Agent Memory Service

A small, testable service for remembering explicit user facts across conversations. **Milestone 2A** adds a LangGraph workflow to the existing persistent user-scoped memory API, with deterministic recall and an offline response stub. Semantic retrieval, embeddings and candidate extraction are planned in [PLAN.md](PLAN.md).

## Why this exists

An agent needs to recall a preference in a later conversation, but must not mix users, repeat expired information, or silently overwrite a newer correction. The API treats a memory as `(user, scope, key, value, version)`; the client decides which statements are worth saving.

## Windows PowerShell setup

With Python installed, run the following from the project folder:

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

SQLite is the durable long-term store. Every graph memory operation uses the authenticated REST API, which already enforces user scope, expiry and revision checks. The graph retrieves fresh matching memories on ordinary chat turns. The deterministic response stub uses these current results and the conversation turn count, with no external model calls. Retrieved records are kept out of the checkpoint state, although historical messages may contain facts that were previously said or recalled. Deletion removes the long-term memory and future recall, while past transcripts are retained in the running process.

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

The five original API tests cover hashed bearer keys and authentication, isolation of read/write/delete operations, version conflicts, expiry and deletion, and invalid input or recall limits. All tests use temporary databases and deterministic inputs.

## Run the REST API server

```powershell
.\.venv\Scripts\python.exe -m uvicorn memory_service.api:app --host 127.0.0.1 --port 8002
```

Open `http://127.0.0.1:8002/docs` for the API documentation. The server creates `memory.db` locally; `.gitignore` excludes it. Do not upload that database or a real API key to GitHub.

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

Registration is unrestricted for the **local demo only**. Authentication hardening, registration admission limits, PostgreSQL and vector retrieval are future milestones. Do not expose this version to the public internet.

## Resume wording after verification

**Agent Memory Service** | Python, FastAPI, SQLite, REST APIs, LangGraph, Python unittest

- Built a user-scoped memory API with persistent preferences, versioned correction, expiration, deletion and deterministic recall.
- Integrated a LangGraph workflow with per-user conversation checkpoints, explicit memory commands and cross-thread recall through the REST API.
- Tested user and thread isolation, revision conflicts, deletion, expiry and explicit-save behavior using a deterministic response stub.

Add PostgreSQL, pgvector and semantic retrieval to the resume after those integrations and tests are verified.
