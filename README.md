# Local Desktop Assistant — Backend & Agent Layer

A local-first desktop assistant backend built milestone by milestone on Python 3.11+, SQLite, FastAPI, LangChain/LangGraph, ChromaDB, and `sentence-transformers`. Only configured LLM API calls leave the machine.

## Current Status

- **M1 — Foundation and Python core**: Settings (multi-source precedence + validation + atomic hot-reload & undo), configurable local data directory & migration helper, forward-compatible domain models, secret/PII-safe structured logging, per-run observability recorder, seed profile loader, and offline pytest suite.
- **M2 — Data layer**: Async SQLite (WAL + FK enforced), Alembic migrations (`upgrade`/`downgrade`), soft-delete only with 30-day default retention purge, version-number optimistic concurrency, append-only revision history & restore, FTS5 search across notes/tasks/messages.
- **M3 — Service layer and local API**: Decoupled services (`sandbox`, `calendar`, `tasks`, `notes`, `files`, `hooks`), FastAPI `/api/v1` with OpenAPI docs (`/docs`), single local token auth, rate/size limits (`429`/`413`), persistent `Idempotency-Key`, DST-safe recurring events with `EXDATE` & conflict hints, hot-reload settings endpoints, localhost-only event hooks with delivery log, and request-level observability (`X-Run-ID`).
- **M4 — Concurrent work, streaming, and background jobs**: Persistent SQLite job queue with priorities/retries/exponential backoff/dead-letter, concurrency limiter, missed-job policies (`run_late`/`merge`/`drop`), DST-safe schedules, queue pause/resume, resumable chunked uploads with magic-byte safety inspection, tag-invalidated TTL cache, cancellable SSE streaming, and multiplexed WebSocket progress feed (`/api/v1/ws/progress`).
- **M5 — LLM gateway and first agents**: Single `LLMGateway` (LangChain/LangGraph + `ChatAnthropic`), Portkey-first (`x-portkey-api-key`) with native `ANTHROPIC_API_KEY` fallback, model catalog & pricing, default-model availability/cost checks, configurable retries & fallback chains, `AllFallbacksExhaustedError`, per-attempt cost/usage logs, and 4 assistants (`general`, `personalized`, `calendar`, `task`).
- **M6 — Knowledge and RAG**: Incremental SHA-256 multi-format indexing (`.txt/.md/.csv/.json/.html/.pdf/.xlsx/.docx`) respecting `WorkspaceSandbox`, duplicate detection, ChromaDB + `sentence-transformers` (lazy-loaded) + SQLite FTS5 hybrid **RRF** retrieval with rank explanations, contradiction detection, crash recovery (`recover_index()`), tracked retrieval evals (Hit Rate / Recall@K / MRR), and Document QA / Research / Tabular assistants.
- **M7 — LangGraph assistants and long-term memory**: Parallel meeting analyzer with idempotent `source_hash` commitments & partial-failure handling, self-critiquing presentation creator emitting a single self-contained HTML artifact with inherited Lumora templates & inline SVG chart, draft-only Hinglish/safety-aware email assistant, provenance-backed long-term memory (`why do you believe this?`, dedup, conflicts, forget), and durable replay/branch/compare workflow runner.
- **M8 — Safety, control, and trust**: Prompt-injection isolation (`<untrusted_data>`), settings-driven rule engine (`allow`/`ask`/`deny`) with dry-run preview & restart-persistent approval queue, reversible per-conversation PII vault, SHA-256 hash-chained tamper-evident audit log, spend/file-burst/injection anomaly alerts, full data export & verified permanent erasure, and [SECURITY_REVIEW.md](SECURITY_REVIEW.md).
- **M9 — Multi-agent coordination and workflow creator**: Single entry-point router (single/multi/none + learned user corrections), custom user assistants, sandboxed plug-ins, policy/injection-gated MCP tool bridge, versioned workflow DSL (variables, conditions, loops, parallel branches, sub-workflows, approval timeouts/escalation, LIFO rollback, dry-run simulation, explain plan, triggers, portable share/import).
- **M10 — Monitoring, evaluation, and shipping**: Run trace lookup, 5-category LLM-as-judge eval harness + statistical regression gate, synthetic case generator, usage/cost forecast & what-if budgets, local-only crash reporting, atomic-save fault-injection check, plain-English health report, operator CLI ([src/cli.py](src/cli.py)), [Dockerfile](Dockerfile), and CI workflow ([ci.yml](.github/workflows/ci.yml)).

See [ASSUMPTIONS.md](ASSUMPTIONS.md) for the consolidated log of assumptions, gaps, and design decisions.

## Setup (Reproducible)

From inside `Server/`:

```powershell
# 1. Create virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install M1 test runner (full stack dependencies are declared in pyproject.toml)
pip install -e ".[dev]"

# 3. Configure local secrets & settings (never commit .env!)
Copy-Item .env.example .env
# Edit .env to set ASSISTANT_API_TOKEN and (for M5+) PORTKEY_API_KEY
```

*(During M1, runtime modules use the Python standard library plus `tzdata` for IANA time zones on Windows; `pytest` is used to run tests. All dependencies are declared in `pyproject.toml`.)*

## Running & Inspecting

```powershell
# Print resolved configuration (secrets redacted) and observability/log folder locations
python src/main.py

# Override settings for a single run without editing any file
python src/main.py --set log_level=DEBUG --set tone=neutral

# Inspect where logs and observability run records are stored
python src/main.py --show-paths

# Start the local FastAPI server (Swagger UI at http://127.0.0.1:8000/docs)
python src/serve.py
```

## Running Tests

```powershell
pytest
```

All M1 tests run completely offline, use isolated temporary directories, and never touch real user data or call any LLM.

## Configuration Precedence (lowest → highest)

1. Built-in defaults
2. User profile defaults (`profile.json` / active profile from `settings-profiles.json`)
3. Local settings file (`<data_dir>/settings.json`)
4. `.env` file
5. Environment variables (`ASSISTANT_*`, `PORTKEY_API_KEY`, `PORTKEY_BASE_URL`, `ANTHROPIC_API_KEY`)
6. Per-run explicit overrides (`load_settings(overrides=...)` or `--set key=value`)

## Hot-Reload vs. Restart-Required Settings

- **Hot-reloadable** (applied atomically at runtime with undo support): `log_level`, `log_format`, `observability_enabled`, `observability_verbose`, `retention_days`, `rate_limit_per_minute`, `max_request_size_bytes`, `tone`, `verbosity`, `formality`, `persona`, `language`, `active_profile`, `notifications`, `quiet_hours`, `working_hours`, `default_model`, `fallback_models`, `llm_max_retries`, `llm_retry_backoff_seconds`, `spend_alert_threshold_usd`, `timezone`, `locale`, `currency`, `date_format`, `time_format`, `week_starts_on`.
- **Restart required** (rejected if updated at runtime): `data_dir`, `api_host`, `api_port`, `api_token`, `workspace_roots`, `portkey_base_url`.

## Local Data & Observability Layout

By default, all runtime state lives under `Server/data/` (gitignored). Override with `ASSISTANT_DATA_DIR`:

```text
data/
├── settings.json
├── db/
├── logs/
│   ├── assistant.log          # Human-readable log (redacted)
│   └── assistant.jsonl        # Tool-friendly JSONL log (redacted)
├── observability/
│   ├── index.jsonl            # One summary line per run
│   └── runs/
│       └── <YYYY-MM-DD>/
│           └── <run_id>.jsonl # Every span/event in that run
├── vector_store/
├── uploads/
├── exports/
├── backups/
└── cache/
```

## Secret & Data Hygiene Policy

- `.env`, `data/`, `*.db`, `*.sqlite*`, `logs/`, and `observability/` are excluded in `.gitignore`.
- API keys (`PORTKEY_API_KEY`, `ANTHROPIC_API_KEY`, `ASSISTANT_API_TOKEN`) are read exclusively from environment variables / `.env` and are **never** written to `settings.json`, SQLite, logs, observability records, or API responses.
- Both logging and observability recursively redact sensitive keys and PII/secret-like patterns (API keys, emails, phones, card numbers, Aadhaar/PAN/passport/IBAN).
