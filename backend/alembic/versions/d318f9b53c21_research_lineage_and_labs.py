"""Add Research Lineage Graph nodes and edges for long-term research memory."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "d318f9b53c21"
down_revision = "c317e8a42b10"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "research_lineage_nodes",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
        sa.Column("node_type", sa.String(32), nullable=False),
        sa.Column("ref_key", sa.String(128), nullable=False),
        sa.Column("symbol", sa.String(32), nullable=True),
        sa.Column("laboratory", sa.String(64), nullable=True),
        sa.Column("agent_role", sa.String(64), nullable=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="ACTIVE"),
        sa.Column("title", sa.String(240), nullable=False),
        sa.Column("payload", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "node_type", "ref_key", name="uq_research_lineage_node_ref"),
    )
    op.create_index("ix_research_lineage_type_symbol", "research_lineage_nodes", ["node_type", "symbol"])

    op.create_table(
        "research_lineage_edges",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
        sa.Column(
            "source_node_id",
            UUID(as_uuid=True),
            sa.ForeignKey("research_lineage_nodes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "target_node_id",
            UUID(as_uuid=True),
            sa.ForeignKey("research_lineage_nodes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("relation", sa.String(32), nullable=False),
        sa.Column("metadata_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("source_node_id", "target_node_id", "relation", name="uq_research_lineage_edge"),
    )
    op.create_index(
        "ix_research_lineage_edge_src_tgt",
        "research_lineage_edges",
        ["source_node_id", "target_node_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_research_lineage_edge_src_tgt", table_name="research_lineage_edges")
    op.drop_table("research_lineage_edges")
    op.drop_index("ix_research_lineage_type_symbol", table_name="research_lineage_nodes")
    op.drop_table("research_lineage_nodes")
