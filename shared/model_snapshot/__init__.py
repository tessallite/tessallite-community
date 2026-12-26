"""Model snapshot — serialise / rehydrate / round-trip the per-model state.

Used by:
  - Phase 4 versioning (Save creates a snapshot row, Revert rehydrates one)
  - Phase 5 deploy resolver (the deployed snapshot is the runtime view)
  - Phase 6 export / import (the same JSON shape)

The current schema version is exported by ``serialiser.SNAPSHOT_SCHEMA_VERSION``.
Bump that constant when the contract changes; the rehydrator must accept older
versions for read.
"""
from shared.model_snapshot.consistent_read import (
    consistent_read_session,
    consistent_snapshot,
)
from shared.model_snapshot.credential_envelope import (
    build_envelope,
    fernet_from_envelope,
    re_encrypt,
)
from shared.model_snapshot.importer import (
    normalise_snapshot_join_orientations,
    prepare_snapshot_for_import,
)
from shared.model_snapshot.project_rehydrator import ProjectImportError, import_project
from shared.model_snapshot.project_serialiser import export_project
from shared.model_snapshot.rehydrator import (
    OneFactViolationError,
    RehydrationMode,
    SnapshotSchemaError,
    SnapshotVersionError,
    reject_retired_snapshot_fields,
    rehydrate_into_live,
)
from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION, snapshot_model

__all__ = [
    "SNAPSHOT_SCHEMA_VERSION",
    "RehydrationMode",
    "SnapshotSchemaError",
    "SnapshotVersionError",
    "OneFactViolationError",
    "reject_retired_snapshot_fields",
    "consistent_snapshot",
    "consistent_read_session",
    "snapshot_model",
    "rehydrate_into_live",
    "prepare_snapshot_for_import",
    "normalise_snapshot_join_orientations",
    "build_envelope",
    "fernet_from_envelope",
    "re_encrypt",
    "export_project",
    "import_project",
    "ProjectImportError",
]
