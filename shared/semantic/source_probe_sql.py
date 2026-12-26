"""Render a canonical PostgreSQL proof/probe statement for the source's dialect.

One helper for the join-population and join-path proofs. Statements are built
in canonical PostgreSQL and translated once through
``shared.connector_qualify.transpile_preview_sql`` so every dialect rule
(quoting, ``LIMIT`` -> ``TOP`` on SQL Server, Redshift grammar) lives in the
single shared boundary.
"""
from __future__ import annotations

from shared.connector_qualify import transpile_preview_sql


def render_probe_sql(canonical_sql: str, connector: str) -> str:
    """Render canonical PostgreSQL ``canonical_sql`` once for ``connector``."""
    return transpile_preview_sql(connector, canonical_sql)
