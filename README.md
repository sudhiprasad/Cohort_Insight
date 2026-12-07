# Cohort Insights API

A FastAPI service that turns submitted text into a mock summary and keyword tags. MongoDB stores both the document and its durable work item. A separate worker processes one stage at a time; Redis tracks admission and caches completed outputs. No external model or credentials are needed.

## Run

With Docker and Compose installed:

```sh
docker compose up --build -d
docker compose ps
curl http://localhost:8000/health
```

Open `http://localhost:8000/docs` for the interactive API. Podman works with the same compose file: start its machine on Windows, then use `podman compose` instead of `docker compose`. If the compose provider is missing and `uv` is installed, use `uvx --from podman-compose podman-compose` as the command prefix. If Windows localhost forwarding isn't available, `podman machine ssh 'curl -s http://127.0.0.1:8000/health'` checks the VM-local port; the containerized test command below does not depend on host forwarding.

Settings and simulation defaults are listed in [.env.example](.env.example). Copy it to `.env` to override them. For a predictable demo, set `FAILURE_PROBABILITY=0` **before** bringing the stack up. By default processing takes 10-20 seconds, enriching takes 5-15 seconds, and each attempt independently fails with probability 0.1. `docker compose down` stops the stack and keeps the Mongo volume. Ports bind only to loopback; this is a local development deployment.

### Run the API directly (PowerShell)

From the project root, start only the backing services and worker in Compose so port 8000 is free for Python:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up --build -d mongo redis worker
uv sync --locked
.\.venv\Scripts\Activate.ps1
python app.py
```

Without activating the environment, use `uv run --locked python app.py`. Open `http://127.0.0.1:8000/docs`. The launcher starts only the API; the worker processes queued documents separately. Both use environment settings, with process environment variables taking precedence over `.env`. Only the credential-free `.env.example` belongs in Git; `.env` and private variants such as `.env.local` are ignored.

If Podman reports healthy containers but Windows refuses connections to `127.0.0.1:27017` or `:6379`, open a separate PowerShell terminal. Forward the two VM ports to Windows and leave this terminal open while running the local API:

```powershell
$vm = podman machine inspect --format '{{json .SSHConfig}}' | ConvertFrom-Json
ssh -NT -o ExitOnForwardFailure=yes -i $vm.IdentityPath -p $vm.Port -L 127.0.0.1:27017:127.0.0.1:27017 -L 127.0.0.1:6379:127.0.0.1:6379 "$($vm.RemoteUsername)@127.0.0.1"
```

[pyproject.toml](pyproject.toml) declares the supported Python version, dependency ranges, development tools and pytest settings. [uv.lock](uv.lock) records the exact direct and transitive dependency versions and package hashes that `uv` resolved. Commit both so `uv sync --locked` can reproduce the environment without reselecting versions; let `uv` generate the lockfile rather than editing it by hand.

### Try one document (PowerShell)

```powershell
$base = 'http://localhost:8000'
$headers = @{'X-User-Id' = 'analyst'}
$body = @{user_id='analyst'; title='Retention'; content='Returning members completed more activities.'; client_doc_ref='cms-42'}
$doc = Invoke-RestMethod "$base/documents" -Method Post -Headers $headers -ContentType 'application/json' -Body ($body | ConvertTo-Json)
$url = "$base/documents/$($doc.document_id)"
Invoke-RestMethod $url -Headers $headers
Invoke-RestMethod "$base/documents/by-ref/cms-42" -Headers $headers
Invoke-RestMethod $url -Method Patch -Headers ($headers + @{'If-Match'='"1"'}) -ContentType 'application/json' -Body '{"content":"Returning members completed fewer activities."}'
```

Poll `GET` until `completed` or `failed`. The response contains `status`, both stages' states and attempts, `failure`, `content_version`, `result` and `is_current`. A successful initial submission is `201` with a `Location` header even when already completed from cache.

| Method and route | Contract |
|---|---|
| `POST /documents` | `user_id`, `title`, `content`, optional `client_doc_ref`. New: 201. Same ref/owner/current content: 200 without mutation (including title). Different content: 409; use PATCH. |
| `GET /documents/{document_id}` | Poll stages and read the last complete snapshot; null result if none yet. |
| `PATCH /documents/{document_id}` | New `content` only. Changed: 202 queued, or 200 completed from cache. Exact same content: 200 no-op. Optional `If-Match: "2"` checks the **content version**, not a worker status; stale: 412. Without it, writes are serialized, last accepted edit wins. |
| `POST /documents/{document_id}/retry` | Failed documents only (otherwise 409). Acquires capacity and resumes the failed stage; 202. |
| `GET /users/{user_id}/documents` | `page` (1-based), `page_size` (1-100), optional `status`. Returns `{page, page_size, items}`, newest first, `_id` breaks ties. `GET /documents` lists the caller's documents too. |
| `GET /documents/by-ref/{client_doc_ref}` | Indexed, owner-scoped lookup; unknown or foreign ref: 404. |
| `GET /health`, `GET /health/ready` | Check both stores. Redis unavailable: 200 degraded; Mongo unavailable: 503. |

**Identity and validation.** Document routes require `X-User-Id`; it models a trusted upstream identity, not authentication. Missing/invalid identity: 401. Body/header mismatch: 403. Foreign and nonexistent reads, edits and retries: the same 404. IDs/refs accept up to 128 URL-safe identifier characters; title is trimmed, content must be nonblank and is limited to 200,000 characters. Extra body fields are rejected. Application errors carry `error.code`, `error.message` and a request ID matching the response header.

**Crosswalk.** A globally unique partial Mongo index on `client_doc_ref` includes only documents where the field exists. Omitted/null input is stored as absent. The unique index arbitrates concurrent inserts; on a collision we reread and apply the same policy. A delayed submission with old content cannot undo a PATCH. Claiming an occupied ref owned by someone else gets a generic 409, never their ID or result. Global uniqueness necessarily makes ref *availability* observable to submitters.

## Schema & Staleness Design

One Mongo document is the consistency boundary. It contains owner, content, SHA-256 of exact UTF-8 bytes, monotonic `content_version`, status, per-stage metadata, a private stage-one checkpoint and a public `result`. During admission it also holds `slot` and an admission token. No worker reconstructs a response by joining records.

1. A changed PATCH atomically increments the version, installs content/hash, invalidates the lease and clears the private checkpoint. On a miss it queues both stages but retains the **entire** previous public snapshot. On a cache hit it instead publishes an entire snapshot stamped with the new version.
2. A worker atomically claims a stage with a fresh lease token. To finish it must still match document ID, version, stage **and** token. Claim expiry permits another worker to take over; the old token cannot overwrite the replacement's work. The configured lease exceeds the longest simulated stage; a paused worker may repeat work, not publish twice.
3. Stage one stores its summary stamped with version and hash. Stage two checks that stamp, computes tags from that summary, and writes `{summary, tags, content_version, content_hash, completed_at}` together with `completed` in **one update**. On enrichment failure the private summary survives for retry.
4. Reads expose output **only** from that public snapshot and compute `is_current` by comparing its version with the content version from the **same read**. Example: after a change from v1 to v2, a reader can see current v1 before the edit, stale v1 alongside content version 2, or current v2. It cannot see v2 tags with a v1 summary. Reverting to earlier text still creates a new generation; the hash enables reuse but is not a concurrency token.

## Capacity, caching and failure modes

- Each owner gets at most three active documents across `queued`, `processing` **and** `enriching`. A Redis Lua operation expires abandoned reservations and admits at most three tokens in a per-user sorted set. Completion/failure releases only that admission's token. Editing an active document reuses its slot.
- Redis and Mongo cannot commit atomically together. Every active Mongo document therefore owns one of slot numbers 0, 1, 2 under a unique partial `(user_id, slot)` index. Admission tries those bounded choices; terminal transitions remove the fields atomically. An outage, Redis eviction, expired token, or simultaneous API requests cannot admit a fourth active document. Counting then inserting would race. Conservative 429s are possible while a crashed claimant's Redis reservation expires.
- The cache key uses the pipeline namespace and content hash, never document ID. Only summary/tags are shared: another owner gets their own document, ID, version and stage history. A cache hit needs no active slot. On miss or Redis error we check the indexed `result.content_hash` in Mongo, then queue normally. Hashing exact bytes intentionally distinguishes whitespace changes. Sharing deterministic outputs across owners is a demo assumption; tenant-isolated caches would avoid cross-tenant timing signals.
- Worker failures caused by the simulation are persisted as `failure.stage`/`error`/`at`, not retried in a loop. A process crash instead leaves a reclaimable lease. Worker logs contain IDs, stages and versions, not document text. Unexpected database failures are not reported as successful writes.

## Tests

```sh
docker compose --profile test build tests
docker compose --profile test run --rm tests
```

The test service starts its dependencies and uses the same lockfile as the API. Each integration test uses a new database and Redis key prefix; it never flushes the deployment database. Tests use actual Mongo atomic writes/indexes and Redis Lua, an in-process HTTP client, and explicitly controlled stage outcomes rather than sleeping and hoping for a race.

For local development with Python 3.11+ and `uv`, start `mongo` and `redis` with Compose, then run `uv sync --locked` and `uv run python -m pytest -q`. Without either service, `uv run python -m pytest -q -m "not integration"` runs validation and pure transformation tests.

## At 100×

A user with 500K documents does not make an equality lookup on `user_id` useless. It makes that user's index range large. The unfiltered listing index is `(user_id, created_at DESC, _id DESC)`; the filtered variant inserts `status` before the sort keys. A first page walks a short ordered range instead of sorting half a million records. Deep offsets, frequent status changes and full result payloads still cost reads, index maintenance and bandwidth. I would measure keys examined per row returned, tail latency, and the ratio of index size to available memory before adding another index.

Hashing `user_id` distributes ordinary tenants but puts every write for a single hot tenant on one shard. I would consider a tenant plus deterministic document bucket as the routing key, splitting large tenants across buckets while keeping small tenants on few partitions. The cost is a bounded fan-out and merge for listings, and the need to know the bucket on an ID lookup. The existing global ref uniqueness and three-slot constraint do **not** automatically survive sharding: I would keep a separately keyed ref registry and a per-user admission authority, with durable idempotency records, rather than assuming a shard-local unique index enforces a global invariant.

At 100 times the submit QPS, the three-token Lua script is still bounded work. Independent tenants can spread across Redis Cluster keys; one noisy tenant still serializes on one key and can flood Mongo slot retries during Redis degradation. I would instrument denial rate, expired reservations, queue age and Redis latency; apply edge throttling and bounded retry budgets before adding workers. More workers help queue delay but cannot fix a single hot admission key. Cache and admission should have separate eviction policies and capacity budgets.

Finally, `skip/limit` must traverse skipped index entries. Inserts between pages can cause duplicates or omissions. I would replace numbered pages with an opaque cursor carrying the last `(created_at, _id)` and binding the owner and filter. The next query seeks strictly below that pair using the matching compound index. That gives stable ordering and bounded page work, not a frozen snapshot: documents can still enter or leave a status filter while a client paginates.

## With more time

Replace the trusted header with verified identity claims; add metrics for queue age, stale-write discards and stage failures; exercise primary failover on a replica set; add an idempotency key independent of the partner ref for ambiguous network outcomes. For longer or externally billed stages, add renewable leases and external idempotency keys. Add a scheduling policy for fairness across tenants and distinguish transient from permanent failures before adding bounded automatic retries.
