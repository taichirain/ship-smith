"""Add immutable deployment log feed snapshots and backfill existing logs.

Stop ALL old Core writers before upgrading, then start only the new Core after
this migration commits. Mixed-version writers are unsupported: the table lock
protects the backfill, not writes from an old Core after migration completes.
On PostgreSQL, table locks wait for in-flight writes and prevent concurrent log
changes through the migration transaction. SQLite migrations require exclusive
maintenance access (there is no PostgreSQL-style table/row locking).
"""
from alembic import op
import sqlalchemy as sa

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("LOCK TABLE deployments, deployment_logs IN SHARE ROW EXCLUSIVE MODE")

    op.add_column("deployments", sa.Column("log_cursor", sa.BigInteger(), nullable=False, server_default="0"))
    op.create_table(
        "deployment_log_events",
        sa.Column("deployment_id", sa.Integer(), sa.ForeignKey("deployments.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("cursor", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("log_id", sa.Integer(), nullable=False),
        sa.Column("deployment_target_id", sa.Integer(), nullable=True),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("phase", sa.String(32), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    # Preserve source timestamps and IDs; seq is local to a target, never a
    # deployment-wide ordering key. Historical snapshot order follows log ID.
    op.execute("""
        INSERT INTO deployment_log_events
            (deployment_id, cursor, log_id, deployment_target_id, seq, phase, content, created_at)
        SELECT deployment_id,
               ROW_NUMBER() OVER (PARTITION BY deployment_id ORDER BY id),
               id, deployment_target_id, seq, phase, content, created_at
        FROM deployment_logs
    """)
    op.execute("""
        UPDATE deployments SET log_cursor = COALESCE(
            (SELECT MAX(cursor) FROM deployment_log_events
             WHERE deployment_log_events.deployment_id = deployments.id), 0)
    """)


def downgrade() -> None:
    op.drop_table("deployment_log_events")
    op.drop_column("deployments", "log_cursor")
