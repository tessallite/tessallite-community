"""Compatibility imports for the service's existing integration fixtures."""
from shared.tests.schema_setup import (  # noqa: F401
    TenantSchemaPool,
    create_tenant_tables,
    schema_catalog,
    tenant_tables,
)
