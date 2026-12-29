"""M6 schema: knowledge documents, chunks, FTS5 index, and RAG evaluation runs.

Revision ID: 005_m6_rag_knowledge
Revises: 004_m5_llm_gateway
Create Date: 2026-12-27
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "005_m6_rag_knowledge"
down_revision: Union[str, None] = "004_m5_llm_gateway"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "knowledge_documents",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("rel_path", sa.String(1000), nullable=False),
        sa.Column("root_path", sa.String(1000), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("file_size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("extension", sa.String(32), nullable=False, server_default=""),
        sa.Column("group_name", sa.String(100), nullable=False, server_default="General"),
        sa.Column("project_name", sa.String(100), nullable=True),
        sa.Column("category", sa.String(100), nullable=True),
        sa.Column("sensitivity", sa.String(32), nullable=False, server_default="internal"),
        sa.Column("status", sa.String(32), nullable=False, server_default="indexed"),
        sa.Column("duplicate_of_id", sa.String(64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_kdocs_rel_path", "knowledge_documents", ["rel_path"])
    op.create_index("ix_kdocs_content_hash", "knowledge_documents", ["content_hash"])
    op.create_index("ix_kdocs_group_name", "knowledge_documents", ["group_name"])
    op.create_index("ix_kdocs_project_name", "knowledge_documents", ["project_name"])
    op.create_index("ix_kdocs_sensitivity", "knowledge_documents", ["sensitivity"])
    op.create_index("ix_kdocs_status", "knowledge_documents", ["status"])

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "document_id",
            sa.String(64),
            sa.ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_kchunks_document_id", "knowledge_chunks", ["document_id"])

    op.execute(
        """
        CREATE VIRTUAL TABLE knowledge_fts USING fts5(
            chunk_id UNINDEXED,
            document_id UNINDEXED,
            rel_path UNINDEXED,
            group_name UNINDEXED,
            project_name UNINDEXED,
            sensitivity UNINDEXED,
            content,
            tokenize='unicode61'
        )
        """
    )

    op.create_table(
        "rag_eval_runs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("label", sa.String(200), nullable=False),
        sa.Column("total_questions", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("hit_rate", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("recall_at_k", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("mrr", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("details_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_rag_eval_runs_created_at", "rag_eval_runs", ["created_at"])


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS knowledge_fts")
    op.drop_table("rag_eval_runs")
    op.drop_table("knowledge_chunks")
    op.drop_table("knowledge_documents")
