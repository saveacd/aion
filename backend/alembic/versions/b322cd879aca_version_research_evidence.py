"""Link formal strategy versions to the research specification evaluated."""
import sqlalchemy as sa

from alembic import op

revision = "b322cd879aca"
down_revision = "a321b7840df1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("strategy_versions", sa.Column("research_candidate_id", sa.Uuid(), nullable=True))
    op.create_foreign_key("fk_version_research_candidate", "strategy_versions", "strategy_candidates",
                          ["research_candidate_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("fk_version_research_candidate", "strategy_versions", type_="foreignkey")
    op.drop_column("strategy_versions", "research_candidate_id")
