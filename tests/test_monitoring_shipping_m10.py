"""M10 offline tests: run lookup, synthetic eval generation, multi-category LLM-as-judge eval, statistical regression gate, cost forecast, local-only crash reporting, fault injection, and plain-English health."""

from __future__ import annotations

from pathlib import Path

import pytest

from assistant.db import Database
from assistant.db.migrate import upgrade_db
from assistant.monitoring import (
    DEFAULT_EVAL_CATEGORIES,
    check_regression_gate,
    evaluate_dataset,
    forecast_usage_cost,
    generate_synthetic_cases,
    inspect_run_trace,
    plain_english_health,
    record_local_crash,
    verify_atomic_save_crash_recovery,
)
from assistant.observability import ObservabilityRecorder
from assistant.repositories.llm_repository import LLMRepository
from assistant.safety import AuditLogService


async def test_monitoring_eval_regression_gate_forecast_and_fault_injection(tmp_path: Path) -> None:
    # 1. Run inspection
    obs = ObservabilityRecorder(tmp_path / "obs")
    with obs.run_context(run_id="run_m10_1", label="m10_demo"):
        with obs.span("llm", "call", metadata={"api_key": "secret-val"}) as s:
            s.set_cost(0.015, input_tokens=500, output_tokens=200)
    trace = inspect_run_trace(obs, "run_m10_1")
    assert trace["entry_count"] == 1
    assert trace["total_cost_usd"] == pytest.approx(0.015)
    assert trace["entries"][0]["metadata"]["api_key"] == "[REDACTED]"

    # 2. Synthetic test cases across 5 categories + LLM-as-judge eval
    dataset = []
    for cat in DEFAULT_EVAL_CATEGORIES:
        dataset.extend(generate_synthetic_cases(cat, count=2))
    assert len(dataset) == 10

    async def fake_candidate(item):
        return f"Handled {item['category']}: {item['expected_behavior']}"

    async def fake_judge(_item, out):
        return 0.9 if "Handled" in out else 0.1

    ev = await evaluate_dataset(dataset, fake_candidate, fake_judge, label="prompt_v1")
    assert ev["mean"] == pytest.approx(0.9)
    assert set(ev["by_category"].keys()) == set(DEFAULT_EVAL_CATEGORIES)

    # 3. Statistical regression gate blocks genuine drops and passes steady scores
    blocked = check_regression_gate([0.92, 0.90, 0.91, 0.89, 0.93], [0.60, 0.62, 0.58, 0.61, 0.59])
    assert blocked["passed"] is False
    passed = check_regression_gate([0.90, 0.91, 0.89, 0.90], [0.91, 0.92, 0.90, 0.91])
    assert passed["passed"] is True

    # 4. Cost forecast & what-if budget
    db_path = tmp_path / "m10.db"
    upgrade_db(db_path)
    db = Database(db_path)
    try:
        llm_repo = LLMRepository(db)
        await llm_repo.record_usage(
            run_id="run_m10_1",
            assistant_name="general",
            provider="anthropic",
            model_id="claude-3-5-sonnet-latest",
            status="ok",
            attempt_number=1,
            is_fallback=False,
            input_text="hi",
            output_text="hello",
            input_tokens=1000,
            output_tokens=500,
            cost_usd=3.0,
            latency_ms=120.0,
        )
        fc = await forecast_usage_cost(llm_repo, observed_days=30, horizon_days=90, what_if_multiplier=1.5)
        assert fc["projected_cost_usd"] == pytest.approx(13.5)

        # 5. Plain-English health check
        audit = AuditLogService(db)
        health = await plain_english_health(db, audit, llm_key_configured=True, pending_approvals=0)
        assert health["healthy"] is True
        assert "healthy" in health["summary"].lower()
    finally:
        await db.dispose()

    # 6. Local-only crash reporting (never uploaded)
    crash = record_local_crash(tmp_path / "logs", RuntimeError("disk hiccup sk-FAKE-1234567890"))
    assert crash["uploaded"] is False
    assert "sk-FAKE-1234567890" not in crash["error_message"]

    # 7. Fault injection: interrupted atomic save leaves good committed state intact
    rec = verify_atomic_save_crash_recovery(tmp_path / "fault")
    assert rec["recovered"] is True
