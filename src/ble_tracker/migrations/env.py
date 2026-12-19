"""Run packaged migrations on the gateway's existing SQLite connection."""

from alembic import context

from ble_tracker.models import Base

connection = context.config.attributes["connection"]
context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=True)
with context.begin_transaction():
    context.run_migrations()
