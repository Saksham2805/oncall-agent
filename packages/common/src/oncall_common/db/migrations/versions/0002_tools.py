"""Tool-call audit log and runbooks (full-text search until embeddings arrive).

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "tool_calls",
        sa.Column("id", pg.UUID, primary_key=True),
        sa.Column("ts", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("principal", sa.Text, nullable=False),
        sa.Column("tool", sa.Text, nullable=False),
        sa.Column("arguments", pg.JSONB, nullable=False),
        sa.Column("decision", sa.Text, nullable=False),  # allow | deny
        sa.Column("reason", sa.Text, nullable=False, server_default=""),
        sa.Column("is_error", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("latency_ms", sa.Integer),
        sa.Column("result", pg.JSONB),
        sa.Column("result_bytes", sa.Integer),
        sa.Column("redactions", pg.JSONB, nullable=False, server_default="{}"),
        sa.Column("approval_jti", sa.Text),
        # No foreign key: ids arrive in caller-supplied headers, and an audit row must never
        # be rejected because one is wrong or the incident was deleted.
        sa.Column("incident_id", pg.UUID),
        sa.Column("investigation_id", pg.UUID),
        sa.CheckConstraint("decision IN ('allow', 'deny')", name="tool_calls_decision_check"),
    )
    op.create_index("tool_calls_ts_idx", "tool_calls", ["ts"])
    op.create_index("tool_calls_incident_ts_idx", "tool_calls", ["incident_id", "ts"])
    # An approval may authorize exactly one executed write.
    op.create_index(
        "tool_calls_approval_jti_key",
        "tool_calls",
        ["approval_jti"],
        unique=True,
        postgresql_where=sa.text("approval_jti IS NOT NULL AND decision = 'allow'"),
    )

    # array_to_string is only STABLE (it accepts any array type), so it cannot appear in a
    # generated column. For text[] it is effectively immutable; wrap it and say so.
    op.execute(
        "CREATE FUNCTION oncall_join_text(text[]) RETURNS text "
        "LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT array_to_string($1, ' ') $$"
    )
    op.create_table(
        "documents",
        sa.Column("id", pg.UUID, primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),  # runbook | postmortem
        sa.Column("slug", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("services", pg.ARRAY(sa.Text), nullable=False, server_default="{}"),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column(
            "search",
            pg.TSVECTOR,
            sa.Computed(
                "setweight(to_tsvector('english'::regconfig, title), 'A') || "
                "setweight(to_tsvector('english'::regconfig, oncall_join_text(services)), 'A') || "
                "setweight(to_tsvector('english'::regconfig, body), 'B')",
                persisted=True,
            ),
        ),
        sa.UniqueConstraint("kind", "slug", name="documents_kind_slug_key"),
    )
    op.create_index("documents_search_idx", "documents", ["search"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_table("documents")
    op.execute("DROP FUNCTION IF EXISTS oncall_join_text(text[])")
    op.drop_table("tool_calls")
