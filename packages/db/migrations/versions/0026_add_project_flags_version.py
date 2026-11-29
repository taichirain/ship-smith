"""Add a monotonic project-level feature flag revision."""
from alembic import op
import sqlalchemy as sa

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(
            sa.Column("flags_version", sa.Integer(), nullable=False, server_default="0")
        )
    op.execute(
        """
        UPDATE projects
        SET flags_version = COALESCE(
            (SELECT MAX(version) FROM feature_flags
             WHERE feature_flags.project_id = projects.id),
            0
        )
        """
    )


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("flags_version")
