# Local API Security & Attack-Surface Review (M8)

## Exposure Summary
- **Network binding**: Default `127.0.0.1:8000` (loopback only). Not reachable from cafe WiFi or LAN unless the user explicitly overrides `ASSISTANT_HOST`.
- **Outbound network traffic**: Only LLM API calls (Portkey / Anthropic) leave the machine. Event hooks strictly reject non-loopback URLs (`127.0.0.1`, `localhost`, `::1` only).
- **Authentication**: Single local bearer token (`ASSISTANT_API_TOKEN`) checked with constant-time `hmac.compare_digest`. Fails closed (`503`) if unset. WebSocket `/api/v1/ws/progress` enforces the same token check (`1008 Policy Violation`).

## Identified Threats & Mitigations
| Threat | Surface | Mitigation | Status |
|---|---|---|---|
| Unauthorized LAN / local process access | HTTP + WS API | Loopback bind, `ASSISTANT_API_TOKEN` required, `/health` leaks no user data | Mitigated |
| Path traversal / symlink escape / sibling prefix collision (`workspace-old` vs `workspace`) | File service & RAG indexer | Canonical `Path.resolve()` + `relative_to()` containment in `WorkspaceSandbox`; uniform `403` | Mitigated |
| Prompt injection via documents, web clips, emails | RAG & email workflows | `scan_untrusted_content()` strips/flags directives and wraps content as `<untrusted_data>` | Mitigated |
| Secret / PII leakage to logs, DB, or LLM providers | Logging, observability, LLM gateway | Recursive redaction, `.env`-only keys, `ReversiblePIIVault` placeholders per conversation | Mitigated |
| Tampering with audit trail | SQLite `audit_log` | Append-only SHA-256 hash chain verified by `GET /api/v1/audit/verify` | Mitigated |
| Disguised malicious uploads | `/api/v1/uploads` | Magic-byte inspection (`MZ`, `ELF`, `%PDF-`, PNG/JPEG/ZIP) + SHA-256 verification | Mitigated |
| DoS / runaway memory on local service | HTTP body & request rate | Live hot-reloadable `max_request_size_bytes` (`413`) and sliding-window `rate_limit_per_minute` (`429`) | Mitigated |
| Replay / duplicate mutation | `POST` create routes | Persistent `Idempotency-Key` with SHA-256 payload check (`409` on mismatch) | Mitigated |
| Stale overwrite | `PATCH` / `DELETE` routes | Optimistic locking via integer `version` (`409 version_conflict`) | Mitigated |

## Known Residual Risks
- **Local OS compromise**: Any process running as the same OS user can read `.env`, `data/`, or the SQLite file directly. File permissions should remain user-only.
- **Unencrypted local SQLite / PII vault**: Vault mappings are in-memory only (cleared on restart/erasure); SQLite at rest is unencrypted by default.
- **CORS / DNS rebinding**: Browser frontends added later must restrict CORS origins strictly to the local frontend origin.
- **Token in WebSocket query string**: Browsers cannot set custom WS headers, so `?token=` may appear in client dev tools; avoid logging raw WS query strings.
