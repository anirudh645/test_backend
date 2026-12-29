"""M7 schema: commitments, long-term memory facts/conflicts, and workflow run metadata.

Revision ID: 006_m7_workflows_memory
Revises: 005_m6_rag_knowledge
Create Date: 2026-12-27
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "006_m7_workflows_memory"
down_revision: Union[str, None] = "005_m6_rag_knowledge"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "commitments",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("source_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("meeting_title", sa.String(255), nullable=False),
        sa.Column("meeting_date", sa.String(64), nullable=False, server_default=""),
        sa.Column("speaker", sa.String(200), nullable=False),
        sa.Column("owner", sa.String(200), nullable=True),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("due_hint", sa.String(128), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="open"),
        sa.Column("task_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_commitments_source_hash", "commitments", ["source_hash"], unique=True)
    op.create_index("ix_commitments_status", "commitments", ["status"])

    op.create_table(
        "memory_facts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("fact_key", sa.String(200), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("category", sa.String(64), nullable=False, server_default="preference"),
        sa.Column("source_type", sa.String(64), nullable=False),
        sa.Column("source_id", sa.String(128), nullable=False, server_default=""),
        sa.Column("source_excerpt", sa.Text(), nullable=False, server_default=""),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0.8"),
        sa.Column("status", sa.String(32), nullable=False, server_default="active"),
        sa.Column("superseded_by_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_memory_facts_key", "memory_facts", ["fact_key"])
    op.create_index("ix_memory_facts_category", "memory_facts", ["category"])
    op.create_index("ix_memory_facts_status", "memory_facts", ["status"])

    op.create_table(
        "memory_conflicts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("fact_key", sa.String(200), nullable=False),
        sa.Column("fact_a_id", sa.String(64), nullable=False),
        sa.Column("fact_b_id", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("resolved", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_memory_conflicts_key", "memory_conflicts", ["fact_key"])

    op.create_table(
        "workflow_runs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("thread_id", sa.String(128), nullable=False),
        sa.Column("parent_thread_id", sa.String(128), nullable=True),
        sa.Column("parent_checkpoint_id", sa.String(128), nullable=True),
        sa.Column("workflow_name", sa.String(128), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="running"),
        sa.Column("input_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("output_json", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_workflow_runs_thread_id", "workflow_runs", ["thread_id"])
    op.create_index("ix_workflow_runs_name", "workflow_runs", ["workflow_name"])
    op.create_index("ix_workflow_runs_status", "workflow_runs", ["status"])


def downgrade() -> None:
    op.drop_table("workflow_runs")
    op.drop_table("memory_conflicts")
    op.drop_table("memory_facts")
    op.drop_table("commitments")
