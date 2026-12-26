"""Plain-text provenance shared by the gateway catalogue protocols."""


def model_trust(model: dict) -> dict:
    """A listed model's provenance together with its deployment time."""
    return {**(model.get("trust_meta") or {}), "last_deployed_at": model.get("last_deployed_at")}


def build_trust_footer(trust: dict | None) -> str:
    if not trust:
        return ""
    parts: list[str] = []
    last = trust.get("last_refreshed_at")
    if last:
        cleaned = str(last).split(".")[0].replace("T", " ")
        parts.append(f"last refreshed {cleaned}")
    source = trust.get("source_system")
    if source:
        parts.append(f"source: {source}")
    owner = trust.get("owner")
    if owner:
        parts.append(f"owner: {owner}")
    return f"({', '.join(parts)})" if parts else ""
