"""Operational CLI for the Local Desktop Assistant backend (M10 shipping deliverable)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Sequence

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from assistant.config import load_settings  # noqa: E402
from assistant.db import Database  # noqa: E402
from assistant.db.migrate import current_revision, upgrade_db  # noqa: E402
from assistant.monitoring import inspect_run_trace, plain_english_health  # noqa: E402
from assistant.observability import ObservabilityRecorder  # noqa: E402
from assistant.safety import AuditLogService, PolicyEngine  # noqa: E402


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="assistant-cli", description="Operate Local Desktop Assistant.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="Apply latest Alembic SQLite migrations.")
    sub.add_parser("status", help="Show DB revision, paths, and LLM auth mode (no secrets).")
    sub.add_parser("health", help="Plain-English system health report.")
    sub.add_parser("audit-verify", help="Verify SHA-256 hash chain integrity of audit_log.")
    p_run = sub.add_parser("run-lookup", help="Inspect all observability records for a run_id.")
    p_run.add_argument("run_id")

    args = parser.parse_args(argv)
    settings = load_settings(ensure_dirs=True)
    db_path = settings.paths.db_dir / "assistant.db"

    if args.command == "migrate":
        upgrade_db(db_path)
        print(json.dumps({"migrated_to": current_revision(db_path), "db_path": str(db_path)}, indent=2))
        return 0

    if args.command == "status":
        print(
            json.dumps(
                {
                    "schema_revision": current_revision(db_path),
                    "paths": settings.paths.as_dict(),
                    "llm_key_configured": settings.has_llm_key(),
                    "active_profile": settings.active_profile,
                },
                indent=2,
            )
        )
        return 0

    if args.command == "run-lookup":
        obs = ObservabilityRecorder(settings.paths.observability_dir)
        print(json.dumps(inspect_run_trace(obs, args.run_id), indent=2))
        return 0

    async def _async_cmd() -> int:
        upgrade_db(db_path)
        db = Database(db_path)
        try:
            audit = AuditLogService(db)
            if args.command == "audit-verify":
                res = await audit.verify_integrity()
                print(json.dumps(res, indent=2))
                return 0 if res["valid"] else 1
            if args.command == "health":
                policy = PolicyEngine(db)
                pending = len(await policy.list_approvals(status="pending"))
                res = await plain_english_health(
                    db,
                    audit,
                    llm_key_configured=settings.has_llm_key(),
                    pending_approvals=pending,
                )
                print(json.dumps(res, indent=2))
                return 0 if res["healthy"] else 1
        finally:
            await db.dispose()
        return 0

    return asyncio.run(_async_cmd())


if __name__ == "__main__":
    raise SystemExit(main())
