"""Chunks of runbooks and postmortems with embeddings, for semantic search. The tools
service fills them from `documents`; the dimension matches the configured model.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql as pg

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

EMBEDDING_DIM = 384  # BAAI/bge-small-en-v1.5; a model with another size needs a migration


def upgrade() -> None:
    op.create_table(
        "chunks",
        sa.Column("id", pg.UUID, primary_key=True),
        sa.Column(
            "document_id",
            pg.UUID,
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("content_sha256", sa.Text, nullable=False),
        sa.Column("embedding", Vector(EMBEDDING_DIM), nullable=False),
        sa.Column("embedding_model", sa.Text, nullable=False),
        sa.UniqueConstraint("document_id", "ordinal", name="chunks_document_ordinal_key"),
    )
    op.create_index(
        "chunks_embedding_idx",
        "chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )


def downgrade() -> None:
    op.drop_table("chunks")
