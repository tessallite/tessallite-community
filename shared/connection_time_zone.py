"""Optional connection time zone (constitution 4.18).

Generated SQL never names a time zone, so aggregates keep matching. A connection
may instead set ``time_zone`` in its config; every session Tessallite opens on
that connection then runs in that zone, applied the way the database's own
session settings work (``connection_time_zone.json``). A database that cannot set
a session time zone refuses the setting. The time-zone probes of the behaviour
profile (4.17) measure the effective zone, so the router compares what the
databases really do.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

TIME_ZONE_CONFIG_KEY = "time_zone"

_MAPPING_FILE = Path(__file__).with_name("connection_time_zone.json")
# IANA names only: letters, digits and _ + - / . No quote can reach the SQL.
_ZONE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-/]*$")


@lru_cache(maxsize=1)
def _mapping() -> dict[str, dict[str, str]]:
    data = json.loads(_MAPPING_FILE.read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _connector(connection_type: str | None) -> str:
    from shared.schemas.connection_type import normalize_connection_type

    return normalize_connection_type((connection_type or "").lower()) or ""


def supports_time_zone(connection_type: str | None) -> bool:
    return _connector(connection_type) in _mapping()


def validate_time_zone(connection_type: str | None, config: dict[str, Any] | None) -> None:
    """Raise ValueError when ``config`` sets a time zone this connection cannot use."""
    zone = (config or {}).get(TIME_ZONE_CONFIG_KEY)
    if zone in (None, ""):
        return
    if not isinstance(zone, str) or not _ZONE_NAME.match(zone) or not _known_zone(zone):
        raise ValueError(
            f"Time zone {zone!r} is not a recognised IANA time zone name (for example UTC or Europe/London)."
        )
    if not supports_time_zone(connection_type):
        raise ValueError(
            f"A {connection_type} connection cannot set a session time zone; leave the time zone empty. "
            "Its sessions use the database's own time zone, which the behaviour check measures."
        )


@lru_cache(maxsize=1024)
def _known_zone(zone: str) -> bool:
    """Cached: validation runs at every session open, and reading the zone
    database takes milliseconds on the event loop."""
    from zoneinfo import ZoneInfo, available_timezones

    known = available_timezones()
    if known:
        return zone in known
    try:
        ZoneInfo(zone)
    except Exception:
        return False
    return True


def time_zone_of(config: dict[str, Any] | None) -> str | None:
    """The connection's configured zone, or None when it uses the database default."""
    zone = (config or {}).get(TIME_ZONE_CONFIG_KEY)
    return zone if isinstance(zone, str) and zone else None


def spark_result_timestamps_are_aware(zone: str | None) -> bool:
    """PyHive returns wall-clock timestamps; the executor tags explicit UTC."""
    return zone == "UTC"


def session_statement(connection_type: str | None, config: dict[str, Any] | None) -> str | None:
    """The statement to run after opening a session, or None."""
    zone = time_zone_of(config)
    template = _mapping().get(_connector(connection_type), {}).get("statement")
    if zone is None or template is None:
        return None
    validate_time_zone(connection_type, config)
    return template.format(zone=zone)


def connect_params(connection_type: str | None, config: dict[str, Any] | None) -> dict[str, str]:
    """Parameters to pass when opening a session, or an empty dict."""
    zone = time_zone_of(config)
    param = _mapping().get(_connector(connection_type), {}).get("connect_param")
    if zone is None or param is None:
        return {}
    validate_time_zone(connection_type, config)
    return {param: zone}
