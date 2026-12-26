"""Licence loading helpers (PUBLIC glue): key-spec parsing and licence-file reading.

The trust root itself is owned by model-service ``licensing_guard.license_public_keys()``,
which returns only the built-in Tessallite key (Bug-9223). This module never reads a
public key from settings.
"""
from __future__ import annotations

import base64
import json
import logging

from .keys import KeyRegistry

_logger = logging.getLogger(__name__)


def build_registry(spec: str) -> KeyRegistry:
    """Parse ``key_id:base64,key_id:base64`` into a public-key registry.

    F-031-24: a present-but-unparseable fragment fails closed (no silent skip).
    Duplicate key_ids keep the first entry so the vendor key cannot be replaced
    by a later fragment in the same spec.

    Bug-9223: the registry is frozen after construction so no further keys can
    be injected at runtime. An empty registry (no valid keys) is logged at ERROR
    so a misconfigured deployment is immediately visible.
    """
    reg = KeyRegistry()
    for part in (p.strip() for p in (spec or "").split(",") if p.strip()):
        if ":" not in part:
            raise ValueError(f"unparseable public-key spec fragment: {part!r}")
        key_id, b64 = part.split(":", 1)
        key_id = key_id.strip()
        if key_id in reg:
            continue
        try:
            raw = base64.b64decode(b64.strip())
            reg.add_ed25519(key_id, raw)
        except Exception as exc:
            raise ValueError(f"unparseable public-key spec fragment: {part!r}") from exc

    # Bug-9223: validate and freeze the registry so no keys can be added after
    # startup. Log the loaded key_ids for operational visibility.
    if len(reg) == 0:
        _logger.error(
            "License key registry is EMPTY after parsing the public-key spec; "
            "no license can be verified."
        )
    else:
        _logger.info(
            "License key registry loaded and frozen with %d key(s): %s",
            len(reg), ", ".join(sorted(reg.key_ids)),
        )
    reg.freeze()
    return reg


def load_license_doc(path: str) -> dict | None:
    if not path:
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)

