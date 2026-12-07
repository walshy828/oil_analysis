"""Usage engine data integrity

* daily_usage: remove duplicate (location_id, date) rows left by the old partial
  recalculation and add a unique constraint so they cannot come back.
* tank_readings: the scraper stored its live "current level" reading in UTC while the
  Smart Oil Gauge CSV history is US/Eastern local time, placing those readings 4-5 h
  off. Live readings are the only ones with sub-second timestamps; shift them to
  Eastern so every reading shares one clock.

Revision ID: f6a7b8c9d0e1
Revises: e5f6g7h8i9j0
Create Date: 2026-12-07 12:00:00
"""
from alembic import op

revision = 'f6a7b8c9d0e1'
down_revision = 'e5f6g7h8i9j0'
branch_labels = None
depends_on = None

LIVE = "extract(microseconds from timestamp)::bigint % 1000000 <> 0"


def upgrade():
    op.execute("""
        DELETE FROM daily_usage a USING daily_usage b
        WHERE a.location_id = b.location_id AND a.date = b.date AND a.id < b.id
    """)
    op.create_unique_constraint('uq_daily_usage_location_date', 'daily_usage', ['location_id', 'date'])
    op.execute(f"""
        UPDATE tank_readings
        SET timestamp = (timestamp AT TIME ZONE 'UTC') AT TIME ZONE 'America/New_York'
        WHERE {LIVE}
    """)


def downgrade():
    op.execute(f"""
        UPDATE tank_readings
        SET timestamp = (timestamp AT TIME ZONE 'America/New_York') AT TIME ZONE 'UTC'
        WHERE {LIVE}
    """)
    op.drop_constraint('uq_daily_usage_location_date', 'daily_usage', type_='unique')
