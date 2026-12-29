"""M5 schema: LLM model registry and usage/cost audit log (zero secrets stored in DB).

Revision ID: 004_m5_llm_gateway
Revises: 003_m4_jobs_uploads
Create Date: 2026-12-27
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "004_m5_llm_gateway"
down_revision: Union[str, None] = "003_m4_jobs_uploads"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "llm_models",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("provider", sa.String(64), nullable=False, server_default="anthropic"),
        sa.Column("display_name", sa.String(200), nullable=False),
        sa.Column("input_price_per_1m", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("output_price_per_1m", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("capability_tier", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "llm_usage_logs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("run_id", sa.String(64), nullable=True),
        sa.Column("assistant_name", sa.String(64), nullable=False, server_default="gateway"),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("model_id", sa.String(128), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("is_fallback", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("input_text_preview", sa.Text(), nullable=False, server_default=""),
        sa.Column("output_text_preview", sa.Text(), nullable=False, server_default=""),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("latency_ms", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_llm_usage_logs_run_id", "llm_usage_logs", ["run_id"])
    op.create_index("ix_llm_usage_logs_model_id", "llm_usage_logs", ["model_id"])
    op.create_index("ix_llm_usage_logs_status", "llm_usage_logs", ["status"])
    op.create_index("ix_llm_usage_logs_created_at", "llm_usage_logs", ["created_at"])


def downgrade() -> None:
    op.drop_table("llm_usage_logs")
    op.drop_table("llm_models")
