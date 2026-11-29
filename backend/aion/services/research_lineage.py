"""Research Lineage Graph & Failed-Hypothesis Memory Service (PHASE 05 — v2.18-B).

Persists the causal chain:
HYPOTHESIS -> DATASET -> EXPERIMENT -> FACTOR / STRATEGY -> TRADE_OUTCOME -> ATTRIBUTION
and archives failed hypothesis AST fingerprints so laboratories avoid repeating
dead-end explorations.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from aion.models.research import ResearchLineageEdge, ResearchLineageNode


async def upsert_lineage_node(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    node_type: str,
    ref_key: str,
    title: str,
    symbol: str | None = None,
    laboratory: str | None = None,
    agent_role: str | None = None,
    status: str = "ACTIVE",
    payload: Mapping[str, Any] | None = None,
) -> ResearchLineageNode:
    """Atomically create or update a ResearchLineageNode scoped to ``user_id`` (A17).

    Uses PostgreSQL ``INSERT ... ON CONFLICT DO UPDATE`` so concurrent workers
    submitting the same node key never fail on unique-constraint races.
    """
    norm_ref = ref_key[:128]
    norm_sym = symbol.upper() if symbol else None
    norm_title = title[:240]
    payload_dict = dict(payload or {})

    stmt = pg_insert(ResearchLineageNode).values(
        id=uuid.uuid4(),
        user_id=user_id,
        node_type=node_type,
        ref_key=norm_ref,
        symbol=norm_sym,
        laboratory=laboratory,
        agent_role=agent_role,
        status=status,
        title=norm_title,
        payload=payload_dict,
    )
    update_cols: dict[str, Any] = {
        "status": stmt.excluded.status,
        "title": stmt.excluded.title,
    }
    if norm_sym is not None:
        update_cols["symbol"] = stmt.excluded.symbol
    if laboratory is not None:
        update_cols["laboratory"] = stmt.excluded.laboratory
    if agent_role is not None:
        update_cols["agent_role"] = stmt.excluded.agent_role
    if payload is not None:
        update_cols["payload"] = stmt.excluded.payload

    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[
                ResearchLineageNode.user_id,
                ResearchLineageNode.node_type,
                ResearchLineageNode.ref_key,
            ],
            set_=update_cols,
        )
    )
    node = await db.scalar(
        select(ResearchLineageNode).where(
            ResearchLineageNode.user_id == user_id,
            ResearchLineageNode.node_type == node_type,
            ResearchLineageNode.ref_key == norm_ref,
        )
    )
    if node is None:
        raise RuntimeError(f"failed to load upserted lineage node {node_type}:{norm_ref}")
    return node


async def link_lineage_nodes(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    source_node_id: uuid.UUID,
    target_node_id: uuid.UUID,
    relation: str,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    """Idempotently link two lineage nodes."""
    stmt = pg_insert(ResearchLineageEdge).values(
        id=uuid.uuid4(),
        user_id=user_id,
        source_node_id=source_node_id,
        target_node_id=target_node_id,
        relation=relation[:32],
        metadata_json=dict(metadata or {}),
    )
    await db.execute(
        stmt.on_conflict_do_nothing(constraint="uq_research_lineage_edge")
    )


async def list_failed_fingerprints(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    symbol: str | None = None,
) -> set[str]:
    """Return AST fingerprints previously rejected on OOS validation."""
    stmt = select(ResearchLineageNode.ref_key).where(
        ResearchLineageNode.user_id == user_id,
        ResearchLineageNode.node_type == "FAILED_HYPOTHESIS",
    )
    if symbol:
        stmt = stmt.where(ResearchLineageNode.symbol == symbol.upper())
    rows = (await db.execute(stmt.limit(500))).scalars().all()
    return set(rows)


async def persist_arena_lineage(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    symbol: str,
    dataset_id: str,
    arena_report: Mapping[str, Any],
) -> dict[str, int]:
    """Record dataset, blind submissions, validated factors, and failed hypotheses in the graph."""
    ds_node = await upsert_lineage_node(
        db,
        user_id=user_id,
        node_type="DATASET",
        ref_key=dataset_id,
        symbol=symbol,
        title=f"Dataset {symbol} ({dataset_id[:12]})",
        payload={"dataset_id": dataset_id},
    )
    created_nodes = 1
    created_edges = 0

    for sub in arena_report.get("submissions", ()):
        seal = str(sub.get("seal") or "")
        if not seal:
            continue
        passed = bool(sub.get("passed"))
        hyp_node = await upsert_lineage_node(
            db,
            user_id=user_id,
            node_type="HYPOTHESIS",
            ref_key=seal,
            symbol=symbol,
            laboratory=sub.get("lab_id"),
            agent_role=sub.get("agent_role"),
            status="VALIDATED" if passed else "REJECTED",
            title=str(sub.get("hypothesis") or f"Blind proposal {seal[:8]}"),
            payload={
                "expression": sub.get("expression"),
                "economic_mechanism": sub.get("economic_mechanism"),
                "status": sub.get("status"),
            },
        )
        created_nodes += 1
        await link_lineage_nodes(
            db,
            user_id=user_id,
            source_node_id=hyp_node.id,
            target_node_id=ds_node.id,
            relation="EVALUATED_ON",
        )
        created_edges += 1

        if passed:
            fac_node = await upsert_lineage_node(
                db,
                user_id=user_id,
                node_type="FACTOR",
                ref_key=f"fac:{seal}",
                symbol=symbol,
                laboratory=sub.get("lab_id"),
                agent_role=sub.get("agent_role"),
                status="VALIDATED",
                title=f"Validated Factor ({sub.get('economic_mechanism')})",
                payload={
                    "expression": sub.get("expression"),
                    "oos_validation": sub.get("oos_validation"),
                },
            )
            created_nodes += 1
            await link_lineage_nodes(
                db,
                user_id=user_id,
                source_node_id=hyp_node.id,
                target_node_id=fac_node.id,
                relation="VALIDATED_INTO",
            )
            created_edges += 1

    for fp in arena_report.get("failed_fingerprints_archived", ()):
        await upsert_lineage_node(
            db,
            user_id=user_id,
            node_type="FAILED_HYPOTHESIS",
            ref_key=str(fp),
            symbol=symbol,
            status="ARCHIVED",
            title=f"Archived failed AST {fp}",
            payload={"fingerprint": fp},
        )
        created_nodes += 1

    return {"nodes_recorded": created_nodes, "edges_recorded": created_edges}


async def query_lineage_graph(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    symbol: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Return user-scoped Research Lineage Graph nodes, edges, and summary counts."""
    stmt = select(ResearchLineageNode).where(ResearchLineageNode.user_id == user_id)
    if symbol:
        stmt = stmt.where(
            (ResearchLineageNode.symbol == symbol.upper()) | (ResearchLineageNode.symbol.is_(None))
        )
    nodes = (
        await db.execute(stmt.order_by(ResearchLineageNode.created_at.desc()).limit(limit))
    ).scalars().all()
    node_ids = [n.id for n in nodes]
    edges: list[ResearchLineageEdge] = []
    if node_ids:
        edges = list(
            (
                await db.execute(
                    select(ResearchLineageEdge).where(
                        ResearchLineageEdge.user_id == user_id,
                        ResearchLineageEdge.source_node_id.in_(node_ids),
                        ResearchLineageEdge.target_node_id.in_(node_ids),
                    )
                )
            ).scalars().all()
        )

    by_type: dict[str, int] = {}
    by_lab: dict[str, int] = {}
    for n in nodes:
        by_type[n.node_type] = by_type.get(n.node_type, 0) + 1
        if n.laboratory:
            by_lab[n.laboratory] = by_lab.get(n.laboratory, 0) + 1

    return {
        "node_count": len(nodes),
        "edge_count": len(edges),
        "counts_by_type": by_type,
        "counts_by_laboratory": by_lab,
        "nodes": [
            {
                "id": str(n.id),
                "node_type": n.node_type,
                "ref_key": n.ref_key,
                "symbol": n.symbol,
                "laboratory": n.laboratory,
                "agent_role": n.agent_role,
                "status": n.status,
                "title": n.title,
                "payload": n.payload,
                "created_at": n.created_at,
            }
            for n in nodes
        ],
        "edges": [
            {
                "id": str(e.id),
                "source_node_id": str(e.source_node_id),
                "target_node_id": str(e.target_node_id),
                "relation": e.relation,
                "metadata": e.metadata_json,
                "created_at": e.created_at,
            }
            for e in edges
        ],
    }
