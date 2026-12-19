"""Initial gateway tables. Leave any legacy ble_beacon_info table untouched."""

import sqlalchemy as sa
from alembic import op

revision = "0001_gateway"
down_revision = None


def upgrade():
    op.create_table(
        "beacons",
        sa.Column("beacon_id", sa.String(), nullable=False),
        sa.Column("uuid", sa.String(), nullable=False),
        sa.Column("major", sa.Integer(), nullable=False),
        sa.Column("minor", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("beacon_id"),
        sa.UniqueConstraint("uuid", "major", "minor"),
    )
    op.create_table(
        "processed_commands",
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("request_id", sa.String(), nullable=False),
        sa.Column("trace_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("scope", "request_id"),
    )
    op.create_index(op.f("ix_processed_commands_created_at"), "processed_commands", ["created_at"], unique=False)
    op.create_table(
        "scan_policies",
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("settings", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("scope"),
    )
    op.create_table(
        "tracking_sessions",
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("beacon_id", sa.String(), nullable=False),
        sa.Column("entered_at", sa.String(), nullable=False),
        sa.Column("exited_at", sa.String(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("interrupted", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["beacon_id"],
            ["beacons.beacon_id"],
        ),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_index(op.f("ix_tracking_sessions_scope"), "tracking_sessions", ["scope"], unique=False)
    op.create_table(
        "tracking_events",
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("trace_id", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["tracking_sessions.session_id"],
        ),
        sa.PrimaryKeyConstraint("event_id"),
    )
    op.create_index(op.f("ix_tracking_events_created_at"), "tracking_events", ["created_at"], unique=False)
    op.create_index(op.f("ix_tracking_events_session_id"), "tracking_events", ["session_id"], unique=False)
    op.create_index(op.f("ix_tracking_events_trace_id"), "tracking_events", ["trace_id"], unique=False)
    op.create_table(
        "mqtt_outbox",
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("trace_id", sa.String(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("sent_at", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["tracking_events.event_id"],
        ),
        sa.PrimaryKeyConstraint("event_id"),
    )
    op.create_index(op.f("ix_mqtt_outbox_scope"), "mqtt_outbox", ["scope"], unique=False)
    op.create_index(op.f("ix_mqtt_outbox_sent_at"), "mqtt_outbox", ["sent_at"], unique=False)


def downgrade():
    op.drop_index(op.f("ix_mqtt_outbox_sent_at"), table_name="mqtt_outbox")
    op.drop_index(op.f("ix_mqtt_outbox_scope"), table_name="mqtt_outbox")
    op.drop_table("mqtt_outbox")
    op.drop_index(op.f("ix_tracking_events_trace_id"), table_name="tracking_events")
    op.drop_index(op.f("ix_tracking_events_session_id"), table_name="tracking_events")
    op.drop_index(op.f("ix_tracking_events_created_at"), table_name="tracking_events")
    op.drop_table("tracking_events")
    op.drop_index(op.f("ix_tracking_sessions_scope"), table_name="tracking_sessions")
    op.drop_table("tracking_sessions")
    op.drop_table("scan_policies")
    op.drop_index(op.f("ix_processed_commands_created_at"), table_name="processed_commands")
    op.drop_table("processed_commands")
    op.drop_table("beacons")
