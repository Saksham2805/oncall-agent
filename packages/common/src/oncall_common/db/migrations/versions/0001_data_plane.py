"""Data plane: alerts, incidents, timeline, investigations, service catalog, changes.

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

STATUSES = (
    "open",
    "investigating",
    "awaiting_approval",
    "mitigating",
    "monitoring",
    "resolved",
    "failed",
)
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")  # used by memory tables later

    op.create_table(
        "incidents",
        sa.Column("id", pg.UUID, primary_key=True),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="open"),
        sa.Column("severity", sa.Text, nullable=False),
        sa.Column("services", pg.ARRAY(sa.Text), nullable=False),
        sa.Column("opened_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("last_alert_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("resolved_at", TS),
        sa.Column("start_enqueued_at", TS),
        sa.Column("thread_id", pg.UUID, nullable=False),
        sa.Column("scenario_id", sa.Text),
        sa.CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")",
            name="incidents_status_check",
        ),
    )
    op.create_index("incidents_status_opened_idx", "incidents", ["status", "opened_at"])
    op.create_index("incidents_services_gin_idx", "incidents", ["services"], postgresql_using="gin")

    op.create_table(
        "alerts",
        sa.Column("id", pg.UUID, primary_key=True),
        sa.Column("fingerprint", sa.Text, nullable=False),
        sa.Column("alertname", sa.Text, nullable=False),
        sa.Column("service", sa.Text, nullable=False),
        sa.Column("severity", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("summary", sa.Text),
        sa.Column("labels", pg.JSONB, nullable=False),
        sa.Column("annotations", pg.JSONB, nullable=False),
        sa.Column("generator_url", sa.Text),
        sa.Column("starts_at", TS, nullable=False),
        sa.Column("ends_at", TS),
        sa.Column("first_received_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("last_received_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("published_status", sa.Text),
        sa.Column("incident_id", pg.UUID, sa.ForeignKey("incidents.id", ondelete="SET NULL")),
        sa.UniqueConstraint("fingerprint", "starts_at", name="alerts_fingerprint_starts_at_key"),
        sa.CheckConstraint("status IN ('firing', 'resolved')", name="alerts_status_check"),
    )
    op.create_index("alerts_service_starts_at_idx", "alerts", ["service", "starts_at"])
    op.create_index("alerts_incident_idx", "alerts", ["incident_id"])

    op.create_table(
        "incident_events",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column(
            "incident_id",
            pg.UUID,
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ts", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("payload", pg.JSONB, nullable=False, server_default="{}"),
    )
    op.create_index("incident_events_incident_id_idx", "incident_events", ["incident_id", "id"])

    op.create_table(
        "investigations",
        sa.Column("id", pg.UUID, primary_key=True),
        sa.Column(
            "incident_id",
            pg.UUID,
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("thread_id", pg.UUID, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("agent_version", sa.Text, nullable=False),
        sa.Column("model_config", pg.JSONB, nullable=False, server_default="{}"),
        sa.Column("llm_calls", sa.Integer, nullable=False, server_default="0"),
        sa.Column("tool_calls", sa.Integer, nullable=False, server_default="0"),
        sa.Column("tokens_in", sa.Integer, nullable=False, server_default="0"),
        sa.Column("tokens_out", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Numeric(10, 4), nullable=False, server_default="0"),
        sa.Column("started_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", TS),
        sa.UniqueConstraint("incident_id", "thread_id", name="investigations_incident_thread_key"),
    )

    op.create_table(
        "service_catalog",
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("tier", sa.Text, nullable=False, server_default="backend"),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("dependencies", pg.ARRAY(sa.Text), nullable=False, server_default="{}"),
    )

    op.create_table(
        "changes",
        sa.Column("id", pg.UUID, primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("service", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("ts", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("metadata", pg.JSONB, nullable=False, server_default="{}"),
    )
    op.create_index("changes_service_ts_idx", "changes", ["service", "ts"])

    # Live updates for the control-api: one channel, small JSON payloads; listeners
    # re-read the rows they need, so payload size limits never matter.
    op.execute(
        """
        CREATE FUNCTION oncall_notify() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_TABLE_NAME = 'incident_events' THEN
            PERFORM pg_notify('oncall_events', json_build_object(
              'kind', 'event', 'incident_id', NEW.incident_id, 'event_id', NEW.id)::text);
          ELSE
            PERFORM pg_notify('oncall_events', json_build_object(
              'kind', 'incident', 'incident_id', NEW.id)::text);
          END IF;
          RETURN NEW;
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER incident_events_notify AFTER INSERT ON incident_events "
        "FOR EACH ROW EXECUTE FUNCTION oncall_notify()"
    )
    op.execute(
        "CREATE TRIGGER incidents_notify AFTER INSERT OR UPDATE ON incidents "
        "FOR EACH ROW EXECUTE FUNCTION oncall_notify()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS incidents_notify ON incidents")
    op.execute("DROP TRIGGER IF EXISTS incident_events_notify ON incident_events")
    op.execute("DROP FUNCTION IF EXISTS oncall_notify()")
    for table in (
        "changes",
        "service_catalog",
        "investigations",
        "incident_events",
        "alerts",
        "incidents",
    ):
        op.drop_table(table)
