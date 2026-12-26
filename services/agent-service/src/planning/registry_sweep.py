"""Startup revalidation sweep for stored project query-shape documents.

QSE-17 / Bug-10094: a project's query-shape document is validated when it is
saved, against the built-in registry of that platform version. A later
platform version can ship a changed guard or contract that the stored document
no longer satisfies; every agent question in that project is then refused
(fail-closed, unchanged). This sweep runs when the agent service starts, which
is every deploy, and reports each affected project in the logs and on the
``tessallite_agent_shape_registry_invalid_total{source="startup"}`` metric, so
operators learn about them before a user's question is refused. It only
reports: it never rewrites or discards a modeller's document.
"""
from __future__ import annotations

import logging

from sqlalchemy import select

from shared.core_restart import active_tenant_slugs
from shared.db.models import ProjectAgentConfig
from shared.db.session import get_tenant_session_factory
from shared.metrics import AGENT_SHAPE_REGISTRY_INVALID
from src.planning.matcher import report_invalid_stored_registries

logger = logging.getLogger(__name__)


async def sweep_stored_shape_registries() -> dict[str, int]:
    """Validate every stored document of every active tenant; report failures."""
    invalid = tenants_failed = 0
    for tenant in await active_tenant_slugs():
        # One unreachable tenant database must not stop the others being
        # checked, nor the service starting.
        try:
            factory = await get_tenant_session_factory(tenant)
            async with factory() as db:
                rows = (await db.execute(
                    select(ProjectAgentConfig.project_id, ProjectAgentConfig.query_shapes)
                    .where(ProjectAgentConfig.query_shapes.is_not(None))
                )).all()
        except Exception:
            logger.exception("Query-shape revalidation sweep skipped tenant %s", tenant)
            tenants_failed += 1
            continue
        for project_id, problems in report_invalid_stored_registries(
            [(row[0], row[1]) for row in rows]
        ):
            invalid += 1
            AGENT_SHAPE_REGISTRY_INVALID.labels(source="startup").inc()
            logger.error(
                "Tenant %s project %s: the stored query shape configuration is "
                "invalid on this platform version, so the agent refuses every "
                "question in this project until a modeller corrects it: %s",
                tenant, project_id, "; ".join(problems),
            )
    return {"invalid_projects": invalid, "tenants_failed": tenants_failed}
