# Agent Memory Service

A small, testable service for remembering explicit user facts across conversations. This is **milestone 1**: persistent user-scoped memories, correction, expiration, deletion and deterministic recall. It does not yet extract memories from chat, use LangGraph, generate embeddings, or perform semantic retrieval. See [PLAN.md](PLAN.md) for the later milestones.

## Why this exists

An agent needs to recall a preference in a later conversation, but must not mix users, repeat expired information, or silently overwrite a newer correction. The API treats a memory as `(user, scope, key, value, version)`; the client decides which statements are worth saving.

## Windows PowerShell setup

Create a **new folder** for this project, separate from IntegrationFlow. With Python installed:

```powershell
Set-Location 'C:\Users\UY\Documents\agent-memory-service'
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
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
| `PUT /v1/memories` | Create an explicit memory; a duplicate key returns `409` |
| `GET /v1/memories/{scope}/{key}` | Read a live memory |
| `PATCH /v1/memories/{scope}/{key}` | Correct it with `If-Match` version |
| `DELETE /v1/memories/{scope}/{key}` | Delete it |
| `GET /v1/recall?query=...&scope=...&limit=5` | Deterministic word overlap recall |

Registration is unrestricted for the **local demo only**. Authentication hardening, registration admission limits, PostgreSQL, vector retrieval and agent orchestration are future milestones. Do not expose this version to the public internet.

## Resume wording after verification

**Agent Memory Service** | Python, FastAPI, SQLite, REST APIs, Python unittest

- Built a user-scoped memory API with persistent preferences, versioned correction, expiration, deletion and deterministic recall.
- Tested cross-user isolation, stale revision rejection and removal of expired memories from retrieval.

Add LangGraph, PostgreSQL and pgvector to the title only after those integrations work and their tests pass.
