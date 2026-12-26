"""Source measurements publication takes before it holds any lock.

Deploy measures the selected version's joins and fact-group join paths on the
source. A source can be slow, so the measurement runs before deploy takes the
authority fence and the model definition lock; holding either while a source
answers would block every Save, edit and publication of the model, and every
authority change of the account, for as long as the source takes.

Under the locks, publication checks that the measurement used the selected
definition, policy and connection. Deploy asks the modeller to retry if those
inputs change while the probe is running.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.transaction_release import release_read_only_transaction
from shared.model_snapshot.import_contracts import REVERT_CERTIFICATION_KEY

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourceProbe:
    """Source connection and probe policy shared by the deploy-time validators."""

    connections: dict
    conn_obj: Any
    connector: str
    measure: bool
    threshold: float
    budget: float

    def key(self) -> tuple:
        """What a measurement depends on besides the definition itself."""
        return (
            tuple(sorted((str(k), str(v.id), str(v.updated_at)) for k, v in self.connections.items())),
            self.measure, self.threshold, self.budget, self.connector,
            str(getattr(self.conn_obj, "id", None)),
            str(getattr(self.conn_obj, "updated_at", None)),
        )


async def source_probe(
    tenant_db: AsyncSession,
    *,
    model_id: UUID,
    snapshot: dict,
    system_session: AsyncSession | None = None,
) -> SourceProbe:
    """Resolve the source connection and the probe policy for one model.

    Join population and the fact-group path proof measure the same source
    under the same model-level switch and system-level budget. Never raises:
    any failure yields ``measure=False`` so the validators record unmeasured
    verdicts instead of failing the deploy.
    """
    from shared.semantic.join_population_validator import (
        DEFAULT_PROBE_BUDGET_SECONDS,
        DEFAULT_ROW_EFFECT_WARNING_THRESHOLD,
    )

    connections = {}
    conn_obj = None
    connector = ""
    measure = True
    threshold = DEFAULT_ROW_EFFECT_WARNING_THRESHOLD
    budget = DEFAULT_PROBE_BUDGET_SECONDS
    try:
        from shared.config.resolver import get_setting
        from shared.semantic.join_population_validator import (
            SETTING_PROBE_BUDGET_SECONDS,
            SETTING_ROW_EFFECT_THRESHOLD,
            SETTING_VALIDATION_MODE,
        )

        try:
            mode = await get_setting(
                SETTING_VALIDATION_MODE,
                tenant_session=tenant_db, model_id=model_id,
            )
        except Exception:
            mode = "on"
        if str(mode).lower() == "off":
            measure = False
        else:
            try:
                threshold = float(
                    await get_setting(
                        SETTING_ROW_EFFECT_THRESHOLD,
                        system_session=system_session,
                        tenant_session=tenant_db,
                    )
                )
            except Exception:
                threshold = DEFAULT_ROW_EFFECT_WARNING_THRESHOLD
            try:
                budget = float(
                    await get_setting(
                        SETTING_PROBE_BUDGET_SECONDS,
                        system_session=system_session,
                        tenant_session=tenant_db,
                    )
                )
            except Exception:
                budget = DEFAULT_PROBE_BUDGET_SECONDS
            from shared.semantic.join_population_validator import snapshot_join_connections

            connections = await snapshot_join_connections(tenant_db, model_id, snapshot)
            try:
                from shared.aggregate_connection import resolve_source_connection
                from shared.source_executor import resolve_connector_type

                conn_obj = await resolve_source_connection(model_id, tenant_db)
                connector = await resolve_connector_type(conn_obj)
            except Exception:
                # No usable source connection: record unmeasured verdicts
                # rather than skipping, so the health surface cannot keep
                # showing the previous deploy's numbers.
                logger.warning(
                    "join population validation: no source connection for "
                    "model %s; recording unmeasured verdicts", model_id,
                )
                conn_obj = None
    except Exception:
        logger.warning(
            "join population validation setup failed for model %s",
            model_id, exc_info=True,
        )
        measure = False

    return SourceProbe(connections, conn_obj, connector, measure, threshold, budget)


def snapshot_fingerprint(snapshot: Any) -> str:
    """Identity of a definition; the restore certification is not part of it."""
    if isinstance(snapshot, dict):
        snapshot = {k: v for k, v in snapshot.items() if k != REVERT_CERTIFICATION_KEY}
    encoded = json.dumps(snapshot, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class PublicationSourceMeasurement:
    """Verdicts measured for one definition under one probe policy and connection.

    ``join_verdicts`` maps join id to verdict; ``path_verdicts`` lists the
    fact-group path proofs. Either is None when its measurement failed.
    """

    fingerprint: str
    probe_key: tuple
    join_verdicts: dict[str, Any] | None
    path_verdicts: list[Any] | None

    def applies_to(self, snapshot: Any, probe: SourceProbe) -> bool:
        return self.probe_key == probe.key() and self.fingerprint == snapshot_fingerprint(snapshot)


async def measure_publication_sources(
    tenant_db: AsyncSession,
    *,
    model_id: UUID,
    snapshot: Any,
    system_session: AsyncSession | None = None,
) -> PublicationSourceMeasurement | None:
    """Measure ``snapshot`` on the model's source; the caller must hold no lock.

    Writes nothing. Returns None when the measurement could not be prepared.
    Never raises.
    """
    if not isinstance(snapshot, dict):
        return None
    try:
        import shared.semantic.join_path_validator as path_validator
        import shared.semantic.join_population_validator as population_validator
        from shared.semantic.fact_group_assistant import analyse_fact_groups

        probe = await source_probe(tenant_db, model_id=model_id, snapshot=snapshot, system_session=system_session)
        # The settings are read; do not keep a system connection in an open
        # transaction while the source answers.
        await release_read_only_transaction(system_session)
        join_verdicts = await population_validator.measure_model_joins(
            model_id=model_id,
            snapshot=snapshot,
            connections=probe.connections,
            threshold=probe.threshold,
            measure=probe.measure,
            budget_seconds=probe.budget,
            tenant_session=tenant_db,
        )
        try:
            path_verdicts = await path_validator.prove_path_pairs(
                items=analyse_fact_groups(
                    snapshot.get("tables") or [],
                    snapshot.get("joins") or [],
                    snapshot.get("fact_groups") or [],
                ),
                graph=path_validator.path_graph_from_snapshot(snapshot),
                conn_obj=probe.conn_obj,
                connector=probe.connector,
                measure=probe.measure and probe.conn_obj is not None,
                budget_seconds=probe.budget,
                tenant_session=tenant_db,
            )
        except Exception:
            logger.warning(
                "fact-group path measurement failed for model %s", model_id, exc_info=True,
            )
            path_verdicts = None
        return PublicationSourceMeasurement(
            snapshot_fingerprint(snapshot), probe.key(), join_verdicts, path_verdicts,
        )
    except Exception:
        logger.warning(
            "publication source measurement failed for model %s", model_id, exc_info=True,
        )
        return None
