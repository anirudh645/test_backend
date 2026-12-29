# Project Assumptions, Gaps, and Design Decisions

This single consolidated log tracks ambiguities found in the backend brief,
assumptions made, and design decisions across all milestones (M1–M10).

---

## Cross-Cutting Constraints

| Area | Decision | Rationale |
|---|---|---|
| Storage | SQLite for structured state; ChromaDB for vector store (M6+) | Explicitly required by the brief and confirmed by user. No Redis, Celery, or external DB servers. |
| RAG Embeddings | `sentence-transformers` only (local-first) | Confirmed by user; keeps embeddings local with zero external API calls. Offline tests use a deterministic fake embedder behind the same interface. |
| Dependencies | Exact dependency list from user's previous `pyproject.toml` (deduplicated) + `dev` extras (`pytest`, `pytest-asyncio`, `httpx`) | User requested no extra third-party packages beyond the approved list without asking first. Duplicate `langchain-core`, `langgraph`, and `langchain-anthropic` entries were deduplicated, and `sentence-transformers>=3.0` was used (matching `[project.optional-dependencies].embeddings` rather than `>=6.3.0`). |
| LLM Provider | Anthropic/Claude via `langchain-anthropic` with Portkey (`x-portkey-api-key`) header support (M5+) | User is authenticating via Portkey's `x-portkey-api-key` for Anthropic models. Keys are read strictly from environment / `.env` only, never persisted or logged. |
| Git & Per-Milestone Plans | No per-milestone one-page plans; all assumptions live in this file. Git operations are managed by the user. | Confirmed by user. |
| Seed Data | Based on `Backend_resources/Seed Data Guide and Folder Structure.docx`, `seed-data.txt`, and sample images supplied before each milestone. | Only the listing and guide are in `Backend_resources/`; actual test fixtures remain synthetic and local. |

---

## Milestone 1: Foundation and Python Core

### Ambiguities / Gaps Found in Brief
1. **Settings precedence order was unspecified.**
   - *Decision*: Explicit 6-tier precedence (lowest → highest):
     1. Built-in defaults
     2. User profile defaults (e.g. `profile.json` timezone/locale/communication style)
     3. Local settings file (`<data_dir>/settings.json`)
     4. `.env` file (project root or explicit path)
     5. Process environment variables (`ASSISTANT_*`, `PORTKEY_*`, `ANTHROPIC_API_KEY`)
     6. Per-run explicit overrides (`load_settings(overrides=...)` / CLI flags)
   - *Rationale*: Mirrors standard twelve-factor desktop config while still letting a user override any run without editing files.
2. **Which settings are hot-reloadable vs. restart-required was unspecified.**
   - *Decision* (confirmed by user):
     - **Hot-reloadable**: `log_level`, `log_format`, `observability_enabled`, `observability_verbose`, `retention_days`, `rate_limit_per_minute`, `max_request_size_bytes`, `tone`, `verbosity`, `formality`, `persona`, `language`, `active_profile`, `notifications`, `quiet_hours`, `working_hours`, `default_model`, `fallback_models`, `llm_max_retries`, `llm_retry_backoff_seconds`, `spend_alert_threshold_usd`, `timezone`, `locale`, `currency`, `date_format`, `time_format`, `week_starts_on`.
     - **Restart required**: `data_dir`, `api_host`, `api_port`, `api_token`, `workspace_roots`, `portkey_base_url`.
   - *Rationale*: Changing storage location, network binding, auth credentials, or sandbox boundaries live can leave active connections or file handles in an inconsistent state. Attempting to hot-reload a restart-required field fails atomically with `RestartRequiredError`.
   - *Future API integration*: `SettingsManager` is designed to be wired directly to `GET/PATCH /api/v1/settings`, `POST /api/v1/settings/reload`, and `POST /api/v1/settings/undo` in M3.
3. **Default local data directory path was unspecified.**
   - *Decision*: `<Server>/data/` by default (gitignored), configurable via `ASSISTANT_DATA_DIR`, containing `db/`, `logs/`, `observability/runs/`, `vector_store/`, `uploads/`, `exports/`, `backups/`, and `cache/`.
   - *Rationale*: Keeps local state self-contained inside the project folder during dev while allowing users to point at an external drive (`storage.migrate_data_dir()`).
4. **Exact format of observability records was unspecified.**
   - *Decision*: One JSONL file per run at `<data_dir>/observability/runs/<YYYY-MM-DD>/<run_id>.jsonl`, plus a lightweight append-only summary index at `<data_dir>/observability/index.jsonl`. Every entry carries `run_id`, `entry_id`, `timestamp` (UTC ISO-8601), `component`, `operation`, `status`, `duration_ms`, optional `cost_usd`, `input_tokens`, `output_tokens`, redacted `error_type`/`error_message`, and recursively redacted `metadata`.
   - *Rationale*: Simple, human- and tool-readable, zero external dependencies, easy to inspect or prune.
5. **Sensitive data redaction patterns were unspecified.**
   - *Decision*: Redact both sensitive dictionary keys (`api_key`, `token`, `secret`, `password`, `authorization`, `x-portkey-api-key`, etc.) and value patterns informed by `seed-data/samples/text-snippets-mixed.txt`: API keys (`sk-...`, `AKIA...`, bearer tokens), emails, Indian/international phone numbers, 16-digit card numbers & CVVs, Aadhaar-like 12-digit numbers, PAN numbers, passport-like IDs, IBANs, and Devanagari account digit sequences where formatted as sensitive values. Harmless version strings (`3.12.4567.8901`) and dates (`26/03`) are preserved.
6. **Model evolution across releases.**
   - *Decision*: All persisted domain records and JSON settings envelopes include `schema_version` (starting at `1`). Deserializers ignore/preserve unknown future fields in `extra` and supply safe defaults for missing new fields so older saved notes/tasks/events always load cleanly.
7. **Timestamp and timezone edge cases.**
   - *Decision*: Store all timestamps internally in timezone-aware UTC; attach/preserve source IANA timezone strings (default `Asia/Kolkata`, validated with `zoneinfo.ZoneInfo`) so late-night events landing after midnight and DST shifts convert accurately.
8. **`.env` parsing without `python-dotenv`.**
   - *Decision*: Implemented a small stdlib `.env` parser in `config.py` (supports comments, quoted values, `export ` prefix, blank lines) so we avoid adding any unapproved third-party package.
9. **Observability discoverability.**
   - *Decision*: Startup logs and `python -m main` output explicitly print the resolved `data_dir`, `logs/`, and `observability/` paths so newcomers can locate them immediately.

### Known Limitations / Open Items for Later Milestones
- **M1–M2**: JSON atomic file storage is used for M1 settings and local record envelopes; full SQLite ORM + Alembic migrations arrive in M2.
- **M3**: HTTP API endpoints for hot-reloading settings (`PATCH /api/v1/settings`, etc.) will wrap `SettingsManager` directly.
- **M5**: Confirm exact Portkey environment variable names and free/dev Claude/Anthropic model IDs before implementing the gateway.
- **M6**: Confirm `sentence-transformers` model name and whether `chromadb` runs cleanly on Python 3.13 in this environment.
- **M9 & M10**: Remind the user before M9 to share the missing end of the M9 scenario and full M10 specification images.

---

## Milestone 2: Data Layer

### Decisions Confirmed by User
1. **Soft delete only**: User-facing deletes set `deleted_at` (never immediately erasing data). Records can be restored until purged.
2. **Default purge window**: **30 days** (`soft_delete_retention_days = 30`, hot-reloadable). `preview_expiring()` lets users see what is approaching expiry before `purge_expired()` permanently deletes it.
3. **Concurrent writers**: **Optimistic concurrency using integer `version` numbers**. Every update/soft-delete/restore checks `expected_version` atomically inside SQL (`WHERE id = :id AND version = :expected_version`) and increments `version`. On mismatch, `VersionConflictError` is raised with the current version and snapshot — no silent overwrites.

### Ambiguities / Gaps Resolved
1. **Relationship / deletion rules**:
   - `Conversation -> Message`: `ON DELETE CASCADE` (hard-purging a conversation also purges its messages).
   - `Project -> Note / Task / Event / Workflow / Conversation`: `ON DELETE SET NULL` (deleting/purging a project never destroys linked work items; they stay intact with `project_id = NULL`).
   - `RevisionHistory`: decoupled (no FK cascade) so audit/version history remains inspectable and restorable even while an item is soft-deleted, until explicit retention purge removes expired history.
2. **Crash safety on laptop power loss**: SQLite runs with `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA foreign_keys=ON`, and `PRAGMA busy_timeout=5000` on every connection.
3. **Full-text search (FTS5)**: Single virtual table `search_index` (`fts5`, `unicode61` tokenizer) indexing `note` (title, content, tags), `task` (title, description, tags, project), and `message` (content). Queries are tokenized and double-quoted safely so punctuation/Unicode/Devanagari never crash SQLite FTS5 syntax. Soft-deleted items are removed from `search_index` immediately and re-inserted on restore.
4. **Restoring an earlier version**: `restore_revision()` appends a *new* incremented version containing the old snapshot's fields rather than rewriting history, keeping the audit trail append-only.
5. **Seed schema alignment**: `notes.json` uses `body` (mapped to `content`), `tasks.json` uses `due` / `recurrence` (mapped to `due_at` / `recurrence_rule`), `events.json` uses `start` / `end` / `notes` / `recurrence.{rrule,exdates}`, and conversations use `started_at` / `ts` / `scope` / `incognito` / `learning_paused`. `old-todo-export.csv` is parsed defensively without failing on loose dates (`15-Mar`, `fri`, `Jul 2026`).

---

## Milestone 3: Service Layer and Local API

### Decisions Confirmed by User
1. **API versioning & deprecation**: All endpoints live under `/api/v1/...` with `X-API-Version: 1` on every response. When `v2` is introduced, `v1` routes stay live for at least one minor release with `Deprecation: true` and `Sunset: <RFC 7231 date>` headers before removal.
2. **Local-only binding & single token auth**: Default bind is `127.0.0.1:8000` (never `0.0.0.0`). Every `/api/*` request requires `Authorization: Bearer <ASSISTANT_API_TOKEN>` (or `X-API-Token`), verified with `hmac.compare_digest`. If `ASSISTANT_API_TOKEN` is unset, `/api/*` fails closed with `503`. `/health`, `/docs`, `/redoc`, and `/openapi.json` remain unauthenticated locally.
3. **Hot-reload settings API**: `GET/PATCH /api/v1/settings`, `POST /api/v1/settings/reload`, and `POST /api/v1/settings/undo` wrap M1's `SettingsManager` directly.
4. **Local-only event hooks**: Task/event changes notify in-process callbacks and registered webhooks strictly restricted to loopback hosts (`127.0.0.1`, `localhost`, `::1`). External URLs are rejected so nothing leaves the machine. Every delivery attempt is logged in `hook_deliveries`.
5. **Rate & request size limits**: Defaults are `120 req/min` (`429 Too Many Requests` + `Retry-After`) and `10 MB` (`413 Payload Too Large`), both hot-reloadable live from `SettingsManager`.

### Ambiguities / Gaps Resolved
1. **Workspace access boundary (`sandbox.py`)**: Uses canonical path resolution (`Path.resolve`) plus `relative_to` containment (with `os.path.normcase` on Windows) to stop `..` traversal, symlink escapes, and prefix collisions (`workspace-old/` never matches `workspace/`). Denials always return the same generic `403 access_denied` message without disclosing whether the target exists.
2. **Idempotent writes**: `POST` create routes accept `Idempotency-Key` persisted in SQLite `idempotency_keys` with a SHA-256 request payload hash. Retries with the same key & payload replay the original response (`X-Idempotent-Replay: true`); reusing the key with a different payload returns `409 idempotency_conflict`.
3. **DST-safe recurrence expansion**: Recurring rules (`dateutil.rrule`) are evaluated on naive wall-clock datetimes inside `event.timezone` (e.g. `America/New_York`) and converted back to UTC, so a 10:00 AM New York meeting stays 10:00 AM after DST transitions even as its UTC/IST offset shifts by an hour. `EXDATE` entries match local calendar dates.
4. **Request observability**: Every HTTP request runs inside M1's `observer.run_context(label="http_request")`, sets `X-Run-ID` on the response, and records duration, status code, method, and path.

---

## Milestone 4: Concurrent Work, Streaming, and Background Jobs

### Decisions Confirmed by User
1. **Missed-job policies on wake-up**:
   - `reminder` (default): `run_late` — enqueues missed occurrences with `missed=true` and explains the delay in `status_reason`.
   - `daily_briefing`: `merge` — coalesces multiple missed runs into a single job so the user isn't flooded with stale briefings.
   - `ephemeral_sync` / `cache_warm`: `drop` — marks missed runs `dropped` with the exact reason recorded.
2. **Dead-letter handling**: After `max_attempts` (default `3`, exponential backoff `backoff_seconds * 2^(attempt-1)`), jobs move to `dead_letter` with `last_error` preserved; users can manually re-queue them via `POST /api/v1/jobs/{id}/retry`.
3. **File safety inspection**: Checks extension allow-list, emptiness, executable magic bytes (`MZ`, `\x7fELF`, Mach-O), PDF `%PDF-` signature, image magic bytes, ZIP/Office container headers, and UTF-8 validity before accepting uploads.
4. **Live progress feed**: Single multiplexed `ProgressHub` powering WebSocket `/api/v1/ws/progress` (token-authenticated via `?token=` or `X-API-Token`) and `/api/v1/progress/recent`, plus cancellable bit-by-bit SSE streaming on `/api/v1/stream/text`.

### Ambiguities / Gaps Resolved
1. **Queue durability**: Jobs, schedules, and resumable upload sessions are stored in SQLite (`003_m4_jobs_uploads`), surviving restarts cleanly without Redis or Celery.
2. **Concurrency limiting**: `asyncio.Semaphore(max_concurrency)` caps concurrent background jobs so heavy bursts never starve interactive HTTP requests. Per-type and global queue pause/resume controls are exposed.
3. **Cache staleness prevention**: `TTLCache` supports both per-entry TTL expiry and immediate tag-based invalidation.

---

## Milestone 5: LLM Gateway and First Agents

### Decisions Confirmed by User
1. **Provider auth priority**: Use `PORTKEY_API_KEY` (passed as `x-portkey-api-key` header to `PORTKEY_BASE_URL`, default `https://api.portkey.ai/v1`) via `langchain-anthropic`'s `ChatAnthropic` whenever defined; otherwise fall back to native `ANTHROPIC_API_KEY`. Raise a clear `MissingAPIKeyError` (`503`) if neither is set.
2. **Secret hygiene**: API keys are never stored in `llm_models`, `llm_usage_logs`, observability records, logs, or returned by any API endpoint.

### Ambiguities / Gaps Resolved
1. **Default model switch checks**: Changing the default model blocks missing or disabled models (`ModelUnavailableError`), and emits warnings whenever the target model is a higher capability tier or >1.5× more expensive (combined per-1M token price) than the current default.
2. **Retry & fallback chain**: Configured via hot-reloadable settings (`default_model`, `fallback_models`, `llm_max_retries`, `llm_retry_backoff_seconds`). Retryable errors (`timeout`, `429`, `5xx`, `connection`, `overloaded`) retry with exponential backoff before moving to the next fallback model. If every attempt fails, `AllFallbacksExhaustedError` lists every provider/model attempted and why.
3. **Usage & cost tracking**: Every attempt — including failures and fallbacks — writes a redacted row to `llm_usage_logs` with token counts, USD cost, latency, and `run_id`, plus an aggregate `usage_summary()` endpoint.
4. **Conversation memory shortening**: `_compact_history()` retains the most recent 8 turns while pinning earlier user messages expressing preferences/constraints (`prefer`, `always`, `never`, `remember`, `concise`, `short`, etc.) so rules like "never schedule on Fridays" survive long chats.

---

## Milestone 6: Knowledge and RAG

### Decisions Confirmed by User
1. **Embeddings**: `sentence-transformers` only (`all-MiniLM-L6-v2` by default, lazily loaded) paired with local persistent **ChromaDB**. Offline tests inject `DeterministicHashEmbedder` behind the same `EmbeddingProvider` interface.
2. **Hybrid retrieval + reranking**: Combines SQLite **FTS5 (BM25)** keyword search with **ChromaDB** cosine similarity via **Reciprocal Rank Fusion (RRF, `k=60`)**, returning an explicit ranking explanation (`keyword_rank`, `vector_rank`, `rrf_score`) on every retrieved chunk.
3. **Contradiction detection**: Numeric/value disagreements across distinct documents sharing significant topic terms (e.g. policy 2025 vs 2026 or charter v1 vs v2) are surfaced explicitly to both caller and LLM rather than silently resolved.

### Ambiguities / Gaps Resolved
1. **Multi-format extraction without extra packages**: `.docx` is extracted via stdlib `zipfile` + `xml.etree.ElementTree`, `.html` via stdlib `HTMLParser`, `.pdf` via `pypdf`, and `.xlsx` via `openpyxl` (skipping blank rows). Corrupt/empty/unsupported files (`documents/misc/`) are skipped/marked failed gracefully without aborting indexing.
2. **Incremental indexing & crash recovery**: Files are hashed with SHA-256; unchanged files are skipped, exact duplicate copies are flagged via `duplicate_of_id`, deleted files are purged from both FTS5 and ChromaDB, and every document commits atomically. `recover_index()` rebuilds both FTS5 and ChromaDB cleanly from stored `knowledge_chunks`.
3. **Access boundary enforcement**: `index_folder` enforces M3 `WorkspaceSandbox`; `hybrid_retrieve` enforces both `allowed_groups` and `max_sensitivity` (`public < internal < confidential < restricted`).

---

## Milestone 7: LangGraph Assistants and Long-Term Memory

### Decisions Confirmed by User
1. **Meeting commitments**: Extracted via LangGraph parallel branches (commitments + cross-meeting trends) with partial-failure isolation; deduplicated by `source_hash` so re-running a transcript never creates duplicate tasks.
2. **Presentation creator**: Self-contained single HTML file with inherited templates (`base -> lumora-corporate -> lumora-executive`), Lumora brand colors, inline SVG chart (zero external JS/CDN), and bounded self-critique/revision loop (`max_revisions=2`).
3. **Email assistant**: Draft/prepare **only** (`sent` is always `False`). Flags Hinglish mixed language, confidentiality restrictions, PII, and suspicious prompt-injection directives.
4. **Long-term memory provenance**: Every fact stores `source_type`, `source_id`, `source_excerpt`, and `confidence`, merges duplicates, flags conflicts, supports expiry & forget, and answers `"why do you believe this?"`.
5. **Durable run tracking**: `DurableGraphRunner` persists run inputs/outputs/parent-branch pointers in SQLite (`workflow_runs`), emits live progress to `ProgressHub`, and supports branching replay & side-by-side comparison.

---

## Milestone 8: Safety, Control, and Trust

### Decisions Confirmed by User
1. **Policy engine & approvals**: JSON-configurable rules (`allow`/`ask`/`deny`) per assistant, action, resource glob, sensitivity, and per-assistant spend limit; `ask` decisions persist in `approval_requests` across restarts with a `dry_run_preview`.
2. **Tamper-evident audit log**: Append-only SHA-256 hash chain (`prev_hash -> entry_hash`) with `GET /api/v1/audit/verify` detecting altered, deleted, or reordered rows.
3. **Reversible PII vault**: Deterministic conversation-scoped placeholders (`<EMAIL_1>`, `<PHONE_1>`, `<CARD_1>`, `<BANK_REF_1>`, `<AADHAAR_1>`, `<PAN_1>`, `<IBAN_1>`) restored locally after outbound LLM calls.
4. **Export & verified erasure**: `GET /api/v1/privacy/export` produces a portable JSON bundle; `POST /api/v1/privacy/erase` (requiring explicit confirmation phrase) permanently clears all live tables, soft-deleted rows, FTS5 indexes, ChromaDB vectors, revision history, memory facts/conflicts, PII vault, and backup files, returning zero-count verification.
5. **Written attack-surface review**: Maintained in `Server/SECURITY_REVIEW.md`.

---

## Milestone 9: Multi-Agent Coordination and Workflow Creator

### Decisions / Design
1. **Single entry-point router**: Matches built-in + custom user-defined assistants (`routing_corrections` table lets user corrections permanently override future routing for the same normalized utterance). Explicitly admits when no assistant fits.
2. **Restricted plug-ins & MCP bridge**: Plug-ins are confined strictly to `<data_dir>/plugins/` via `WorkspaceSandbox`. Every MCP tool invocation runs through M8 `PolicyEngine`, logs to `audit_log`, and scans output through `scan_untrusted_content()`.
3. **Workflow DSL engine**: Supports variables (`{{var}}`), conditions (`if`), loops (`for_each`), parallel branches, sub-workflows, approval gates (with timeout/escalation), LIFO rollback undo on failure, dry-run simulation, human-readable plan explanation, event triggers (`file_changed`, `inbox_item`, `calendar_event`, `workflow_finished`), and portable share/import bundles (`desktop-assistant-workflow/v1`).

---

## Milestone 10: Monitoring, Evaluation, and Shipping

### Decisions / Design
1. **Statistical regression gate**: Compares baseline vs candidate evaluation score distributions using mean delta + standard error / z-score (`max_drop=0.05`, `z_threshold=1.96`) instead of single-run noise.
2. **Local-only crash reporting**: Crash reports write strictly to `<data_dir>/logs/crashes.jsonl` with secrets/PII scrubbed and never transmit remotely unless the user explicitly enables an uploader later.
3. **Packaging & CI**: Operator CLI (`src/cli.py`), reproducible `Dockerfile` (non-root user, loopback healthcheck), and GitHub Actions workflow (`.github/workflows/ci.yml`) running `compileall` + offline `pytest`.
4. **Dependency audit**: All runtime dependencies match the user's approved `pyproject.toml` (with `langgraph-checkpoint-sqlite>=2.0,<2.1` pinned for compatibility with `langgraph==0.2.60`).








