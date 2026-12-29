"""M9 schema: routing corrections, custom user assistants, and workflow execution records.

Revision ID: 008_m9_orchestration
Revises: 007_m8_safety_audit
Create Date: 2026-12-27
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "008_m9_orchestration"
down_revision: Union[str, None] = "007_m8_safety_audit"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "routing_corrections",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("utterance_norm", sa.String(500), nullable=False),
        sa.Column("corrected_assistants_json", sa.Text(), nullable=False),
        sa.Column("original_assistants_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_routing_corrections_utterance", "routing_corrections", ["utterance_norm"])

    op.create_table(
        "custom_assistants",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False, unique=True),
        sa.Column("description", sa.Text(), nullable=False, default=""),
        sa.Column("system_prompt", sa.Text(), nullable=False),
        sa.Column("keywords_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("allowed_groups_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "workflow_executions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("workflow_id", sa.String(64), nullable=False),
        sa.Column("workflow_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("trigger_type", sa.String(64), nullable=False, server_default="manual"),
        sa.Column("dry_run", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.String(32), nullable=False, server_default="running"),
        sa.Column("trace_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("variables_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_wf_exec_workflow_id", "workflow_executions", ["workflow_id"])
    op.create_index("ix_wf_exec_status", "workflow_executions", ["status"])


def downgrade() -> None:
    op.drop_table("workflow_executions")
    op.drop_table("custom_assistants")
    op.drop_table("routing_corrections")
