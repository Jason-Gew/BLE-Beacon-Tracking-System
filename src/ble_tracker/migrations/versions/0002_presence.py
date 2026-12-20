"""Preserve historical durations and add observed dwell and short returns."""

import sqlalchemy as sa
from alembic import op

revision = "0002_presence"
down_revision = "0001_gateway"


def upgrade():
    for name in ("first_detected_at", "last_received_at", "last_valid_seen_at", "exit_reason"):
        op.add_column("tracking_sessions", sa.Column(name, sa.String()))
    for name in ("entry_delay_ms", "estimated_duration_ms", "weak_windows"):
        op.add_column("tracking_sessions", sa.Column(name, sa.Integer()))
    op.add_column("tracking_sessions", sa.Column("short_return", sa.Boolean(), nullable=False, server_default="0"))
    op.create_index("ix_sessions_recent", "tracking_sessions", ["scope", "beacon_id", "exited_at"])
    # Only confirmed historical exits are evidence of a return. Keep the original outbox intact.
    op.execute("""
        WITH history AS (
            SELECT session_id, entered_at,
                   LAG(CASE WHEN NOT interrupted THEN exited_at END)
                   OVER (PARTITION BY scope, beacon_id ORDER BY entered_at, rowid) AS previous_exit
            FROM tracking_sessions
        )
        UPDATE tracking_sessions SET short_return = 1
        WHERE session_id IN (
            SELECT session_id FROM history
            WHERE ROUND((julianday(entered_at) - julianday(previous_exit)) * 86400000) BETWEEN 0 AND 30000
        )
    """)
    op.execute("""
        CREATE VIEW session_report AS
        SELECT *, COALESCE(estimated_duration_ms, duration_ms) AS dwell_ms
        FROM tracking_sessions
        WHERE exited_at IS NOT NULL
    """)


def downgrade():
    op.execute("DROP VIEW session_report")
    op.drop_index("ix_sessions_recent", table_name="tracking_sessions")
    for name in (
        "first_detected_at",
        "last_received_at",
        "last_valid_seen_at",
        "exit_reason",
        "entry_delay_ms",
        "weak_windows",
        "estimated_duration_ms",
        "short_return",
    ):
        op.drop_column("tracking_sessions", name)
