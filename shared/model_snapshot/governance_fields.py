"""Live governance retained by serving and definition-only restore.

Response timestamps and authorship are adapter metadata, not part of this
restore contract. Imports and newly inserted rows read supplied values, except
that discard to the deployed version cannot restore missing KPI publication.
"""

KPI_PUBLICATION_FIELDS = ("is_deployed", "deployed_at")

KPI_GOVERNANCE_FIELDS: tuple[str, ...] = (
    "certification_status",
    "replacement_id",
    "owner_user_id",
    *KPI_PUBLICATION_FIELDS,
    "snapshot_frequency",
    "snapshot_retention",
)

NAMED_SET_GOVERNANCE_FIELDS: tuple[str, ...] = (
    "certification_status",
    "replacement_id",
    "owner_user_id",
)
