"""Setting registry — single source of truth for every configurable knob.

Every value previously hardcoded in source lives here as a ``SettingDef``.
The registry drives:

  - validation on write (type coercion, validator callable)
  - UI form rendering at every level
  - the per-key reference doc in ``docs/guides/guides_configuration-reference.md``

Adding a new setting is registry-only: pick a key, level, type, default;
no migration required because storage is JSONB key/value.

Levels
------
A setting declares the lowest level at which it can be set. The resolver
falls back upward (model -> project -> tenant -> system -> default) and
treats a stored ``None`` as "unset, fall through". A setting flagged with
``restart_required=True`` applies when the services in ``restart_services``
start again; System Configuration lists it as pending until they have.

Per-key home is exclusive: each setting lives at exactly one level. The
former ``(override)`` pattern (same key duplicated at lower levels) was
retired in favour of resolver-driven fallback when both system and model
hold the same key string. The model-level row, if set, wins; if unset
(stored as ``None``), the system row wins.

Secrets
-------
The registry contains NO credentials. Per the C-4 decision, every secret
(DB passwords, API keys, JWT signing key, Fernet key, system admin
password, SMTP creds) stays in ``.env`` and is referenced via the
``env_var`` field for read-only display only.

UI metadata
-----------
Each SettingDef can carry ``label``, ``ui_help``, ``ui_group``,
``ui_control``, ``ui_choices``, and ``unit`` so the Configuration UI
can render a friendly form (no raw keys, no cron expressions in
free-text boxes, no cryptic acronyms). These are optional — if omitted
the renderer falls back to a prettified key and generic control.
A screen that shows one group selects it by ``ui_group_id``, never by
the group's label.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Literal, Optional

from shared.schemas.locale_codes import (
    COUNTRIES,
    CURRENCIES,
    DEFAULT_COUNTRY,
    DEFAULT_CURRENCY,
    DEFAULT_TIMEZONE,
)
from shared.semantic.fiscal_year_labels import (
    DEFAULT_FISCAL_YEAR_LABEL_FORMAT,
    FISCAL_YEAR_LABEL_FORMATS,
    validate_fiscal_year_label_format,
)


Level = Literal["system", "tenant", "project", "model"]
SettingType = Literal[
    "int", "float", "str", "bool", "cron", "iso_datetime",
    "list[str]", "dict",
]


@dataclass(frozen=True)
class SettingDef:
    """Declarative definition of a single configurable value."""

    key: str
    level: Level
    type: SettingType
    default: Any
    description: str = ""
    restart_required: bool = False
    env_var: Optional[str] = None
    section: str = "General"
    validator: Optional[Callable[[Any], None]] = None
    sensitive_display: bool = False
    # UI metadata — optional, but strongly recommended so the form renderer
    # does not need to expose the raw registry key to end users.
    label: Optional[str] = None
    ui_help: Optional[str] = None
    ui_group: Optional[str] = None
    # Controls: "switch", "select", "select-multi", "cron", "text", "textarea",
    #          "number", "slider", "url", "dict", "secret", "llm-config-picker"
    ui_control: Optional[str] = None
    ui_choices: Optional[list] = None  # enum options for "select" controls
    unit: Optional[str] = None  # e.g. "seconds", "rows", "hours"
    # When false, the API/UI hides this setting from the primary configuration
    # surface even though it lives in the registry. Used for operational
    # levers we keep typed and validated but don't want admins editing.
    surfaced: bool = True

    @property
    def ui_group_id(self) -> Optional[str]:
        """Stable id of the UI group; screens select a group by id, never by its label."""
        return UI_GROUP_IDS.get(self.ui_group or self.section)


# ---------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------

_CRON_FIELD_RANGES: list[tuple[str, int, int]] = [
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day of month", 1, 31),
    ("month", 1, 12),
    ("day of week", 0, 7),
]


def _validate_cron_field(
    field_name: str, token: str, lo: int, hi: int, *, standalone: bool = False,
) -> None:
    """Validate a single cron field token against its allowed range."""
    for part in token.split(","):
        part = part.strip()
        part, slash, step = part.partition("/")
        if slash:
            if not step.isascii() or not step.isdecimal() or not 1 <= int(step) <= hi - lo:
                raise ValueError(
                    f"Invalid cron field '{field_name}': step must be between 1 and {hi - lo}."
                )
        if part == "*":
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            # The full expression parser checks month and weekday names.
            if field_name in ("month", "day of week") and all(b.isalpha() for b in bounds):
                continue
            if not all(bound.isascii() and bound.isdecimal() for bound in bounds):
                raise ValueError(
                    f"Invalid cron field '{field_name}': range '{part}' is malformed."
                )
            a, b = int(bounds[0]), int(bounds[1])
            if not lo <= a <= b <= hi:
                raise ValueError(
                    f"Invalid cron field '{field_name}': range '{part}' must be ascending and within {lo}-{hi}."
                )
        elif field_name in ("month", "day of week") and part.isalpha():
            continue
        elif part.isascii() and part.isdecimal():
            a, b = int(part), hi
            if a < lo or a > hi:
                raise ValueError(
                    f"Invalid cron field '{field_name}': {a} is outside the allowed range {lo}-{hi}."
                )
        else:
            raise ValueError(
                f"Invalid cron field '{field_name}': '{part}' is not a valid value."
            )
        # APScheduler treats start/step as start-max/step. Full refresh
        # expressions use their own parser and do not share this restriction.
        if standalone and slash and int(step) > b - a:
            raise ValueError(
                f"Invalid cron field '{field_name}': step exceeds the range {a}-{b}."
            )


def _validate_refresh_cron(value: Any) -> None:
    """An artifact's default schedule follows the rule its own policy follows."""
    from shared.schemas.domains.aggregates_security import validate_refresh_cron

    _validate_cron(value)
    validate_refresh_cron(value)


def _validate_cron(value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("cron expression must be a non-empty string")
    parts = value.split()
    if len(parts) != 5:
        raise ValueError(
            f"cron expression must have 5 fields (got {len(parts)}): {value!r}"
        )
    from shared.schemas.domains.aggregates_security import _validate_cron_expression

    for (field_name, lo, hi), token in zip(_CRON_FIELD_RANGES, parts):
        _validate_cron_field(field_name, token, lo, hi)
    _validate_cron_expression(value)


def _validate_cron_minute_spec(value: Any) -> None:
    """One cron minute field as text, for example ``"10"``, ``"*/15"`` or ``"*"``."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("cron minute must be one cron field written as text, e.g. '10' or '*'")
    _validate_cron_field("minute", value.strip(), 0, 59, standalone=True)


def _validate_cron_hour_spec(value: Any) -> None:
    """One cron hour field as text, for example ``"1"``, ``"*/6"`` or ``"*"``."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("cron hour must be one cron field written as text, e.g. '1' or '*'")
    _validate_cron_field("hour", value.strip(), 0, 23, standalone=True)


_TENANT_SLUG_LIST = re.compile(r"^\s*([a-z0-9_-]+\s*(,\s*[a-z0-9_-]+\s*)*)?$")


def _validate_tenant_slug_list(value: Any) -> None:
    """Comma-separated tenant slugs, or empty text for none."""
    if not isinstance(value, str) or not _TENANT_SLUG_LIST.match(value):
        raise ValueError(
            "value must be tenant slugs separated by commas (lowercase letters, "
            "digits, '-' and '_'), or empty"
        )


def _validate_hour(value: int) -> None:
    if not 0 <= value <= 23:
        raise ValueError("hour must be between 0 and 23")


def _validate_minute(value: int) -> None:
    if not 0 <= value <= 59:
        raise ValueError("minute must be between 0 and 59")


def _validate_model_prefixes(value: Any) -> None:
    if not isinstance(value, list):
        raise ValueError("Expected a list of model prefixes")
    for prefix in value:
        _validate_non_empty_str(prefix)
        if prefix != prefix.strip():
            raise ValueError("Model prefixes cannot contain surrounding whitespace")


def _validate_positive_int(value: Any) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"value must be a positive integer (got {value!r})")


def _validate_browser_limit(value: Any) -> None:
    _validate_positive_int(value)
    # JavaScript Number cannot represent larger integer limits exactly.
    if value > 2**53 - 1:
        raise ValueError("Limit exceeds the browser's safe integer range")


def _validate_non_empty_str(value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"value must be a non-empty string (got {value!r})")


def _validate_non_negative_int(value: Any) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"value must be a non-negative integer (got {value!r})")


def _validate_positive_float(value: Any) -> None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"value must be a positive number (got {value!r})")


def _validate_non_negative_float(value: Any) -> None:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"value must be a finite non-negative number (got {value!r})")


def _validate_cost_rate_unit(value: Any) -> None:
    if value not in ("none", "tb_scanned", "source_hour"):
        raise ValueError(
            f"value must be 'none', 'tb_scanned' or 'source_hour' (got {value!r})"
        )


def _validate_ratio(value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError(f"value must be between 0 and 1 (got {value!r})")


def validate_branding_color(value: str | None) -> None:
    """An empty value clears the custom colour."""
    if value in (None, ""):
        return
    if not isinstance(value, str) or not re.fullmatch(r"#(?:[0-9a-fA-F]{3}){1,2}", value):
        raise ValueError("Enter a hex colour like '#abc' or '#0B5FFF'.")


def _validate_url(value: Any) -> None:
    if not isinstance(value, str) or not (
        value.startswith("http://") or value.startswith("https://")
    ):
        raise ValueError(f"value must be a http(s) URL (got {value!r})")


def _validate_optional_url(value: Any) -> None:
    if value is None or value == "":
        return
    _validate_url(value)


def _validate_refresh_policy_list(value: Any) -> None:
    if not isinstance(value, list):
        raise ValueError("value must be a list")
    # F-005-21: ``event`` is a valid pocket refresh policy — a pocket on this
    # policy is re-materialised when the source schema for its model drifts
    # (detected by the scheduler's drift sweep), rather than on a cron. It is
    # accepted as a known value here so a tenant can enable it; aggregates keep
    # their ["schedule","manual"] default list, so this does not change aggregate
    # behaviour.
    allowed = {"schedule", "manual", "event"}
    invalid = [v for v in value if str(v) not in allowed]
    if invalid:
        raise ValueError(
            f"refresh policies must be one of {sorted(allowed)} (invalid={invalid!r})"
        )


def _validate_iso_datetime(value: Any) -> None:
    from datetime import datetime
    if not isinstance(value, str):
        raise ValueError(f"ISO datetime must be a string (got {value!r})")
    try:
        datetime.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"invalid ISO datetime: {value!r} ({exc})") from exc


def _validate_locale(value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("locale must be a non-empty string (e.g. 'en-US')")


def _validate_currency(value: Any) -> None:
    if value not in CURRENCIES:
        raise ValueError(
            f"currency must be an ISO 4217 code such as USD, EUR or GBP (got {value!r})"
        )


def _validate_timezone(value: Any) -> None:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(str(value))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            f"timezone must be an IANA time zone such as GMT, Europe/London or "
            f"America/New_York (got {value!r})"
        ) from exc


def _validate_country(value: Any) -> None:
    if value not in COUNTRIES:
        raise ValueError(
            f"country must be an ISO 3166-1 two-letter code such as US, GB or DE (got {value!r})"
        )


def _validate_quantile_proof_mode(value: Any) -> None:
    # Spec §15: off | shadow | enforce. Default off — the pNN aggregate serving
    # feature is inert until a tenant/model explicitly enables it after coverage
    # backfill and live known-answer gates. ``off`` = quantile queries behave
    # exactly as before the feature landed (MEDIAN via the existing path,
    # non-median pNN to source); ``enforce`` = coverage-gated pNN serving.
    # ``shadow`` is RESERVED: the shadow evaluator (compute+log proofs while
    # source still executes, spec §15 step 3) is NOT yet implemented, so shadow
    # currently behaves identically to ``off``. It is accepted so the setting
    # vocabulary matches the spec, but an operator MUST NOT read a quiet shadow
    # run as enforce-readiness until the evaluator lands (Fable R2 MEDIUM-2).
    allowed = {"off", "shadow", "enforce"}
    if value not in allowed:
        raise ValueError(
            f"quantile proof mode must be one of {sorted(allowed)}, got {value!r}"
        )


def _validate_population_reason_mode(value: Any) -> None:
    allowed = {"legacy", "split"}
    if value not in allowed:
        raise ValueError(
            f"population mismatch reason mode must be one of {sorted(allowed)}, got {value!r}"
        )


#: Lane 9 (plan §3 item 12): the system that owns each metadata property.
METADATA_AUTHORITY_PROPERTIES = ("description", "owner", "formula", "format")
METADATA_AUTHORITIES = ("tessallite", "collibra", "solidatus")


def _validate_metadata_authority(value: Any) -> None:
    if value not in METADATA_AUTHORITIES:
        raise ValueError(
            f"metadata authority must be one of {list(METADATA_AUTHORITIES)}, got {value!r}"
        )


def _validate_judge_context_mode(value: Any) -> None:
    # R2 (F2): distilled | full. Default distilled (spec section 7 escape
    # hatch). 'distilled' strips non-evidential planner boilerplate from the
    # judge evidence pack; 'full' reverts to the verbatim planner system prompt.
    allowed = {"distilled", "full"}
    if value not in allowed:
        raise ValueError(
            f"judge context mode must be one of {sorted(allowed)}, got {value!r}"
        )


#: Bug-8615 (join population governance, G5). The row-effect fraction at or
#: below which a non-neutral, undeclared join is WARNING; above it the model
#: rolls up to BLOCKED and the measured policy row refuses deployment. 1% is
#: the governance plan's stated threshold.
#: Declared here — the registry is the single source of truth for every knob —
#: and re-exported by ``shared.semantic.join_population_validator`` as
#: ``DEFAULT_ROW_EFFECT_WARNING_THRESHOLD`` so the classifier never carries a
#: magic number. Not imported FROM that module: it imports this one.
JOIN_POPULATION_ROW_EFFECT_THRESHOLD_DEFAULT: float = 0.01

#: Wall-clock budget for classifying ONE model's joins at deploy. Deploy is a
#: synchronous request and a wide model can declare dozens of joins at 2-3
#: aggregate statements each, so an unbounded pass would let a merely-slow
#: source hold a deploy open for joins x 3 x the source statement timeout.
#: Once spent, the remaining joins record an unmeasured verdict (the rollup then
#: reports evaluated=false) instead of the deploy stalling. 0 disables the bound.
JOIN_POPULATION_PROBE_BUDGET_SECONDS_DEFAULT: float = 60.0


def _validate_join_population_mode(value: Any) -> None:
    # on | off. Default on. Off does not touch the source: it still clears the
    # previous verdicts and records a conservative unmeasured one per join, so
    # the model's join population status reads UNEVALUATED rather than stale.
    # Off never measures, so its rows remain unmeasured and cannot block.
    allowed = {"on", "off"}
    if value not in allowed:
        raise ValueError(
            f"join population validation mode must be one of {sorted(allowed)}, got {value!r}"
        )


def _validate_join_population_threshold(value: Any) -> None:
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"join population row-effect threshold must be a number, got {value!r}"
        ) from None
    if not (0.0 <= ratio <= 1.0):
        raise ValueError(
            "join population row-effect threshold is a fraction of rows and must "
            f"be between 0 and 1, got {ratio!r}"
        )


def _validate_join_population_budget(value: Any) -> None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"join population probe budget must be a number of seconds, got {value!r}"
        ) from None
    if seconds < 0:
        raise ValueError(
            f"join population probe budget cannot be negative, got {seconds!r}"
        )


# ---------------------------------------------------------------------------
# UI groups — the human-friendly top-level panels on the Configuration page.
# ---------------------------------------------------------------------------

_GRP_SECURITY = "Security"
_GRP_SCHEDULER = "Scheduler"
_GRP_NETWORK = "Network timeouts"
_GRP_RATE = "Rate limiting"
_GRP_RESULT = "Query results"
_GRP_FRONTEND = "Frontend"
_GRP_BOOTSTRAP = "Bootstrap (read-only)"
_GRP_AGG = "Aggregates"
_GRP_AI_SCHED = "AI optimizer"
_GRP_AI_LIMITS = "AI limits"
_GRP_POCKET = "Pocket tables"
_GRP_PREDICTIVE = "Predictive aggregates"
_GRP_LIMITS = "Per-model limits"
_GRP_VERSIONS = "Model versions"
_GRP_DERIVED = "Derived-grain routing"
_GRP_REGIONAL = "Regional settings"
_GRP_METADATA_AUTHORITY = "Metadata authority"

# Stable ids of the groups shown on model and project settings screens. A
# label may be reworded freely; the id a screen selects the group by stays.
UI_GROUP_IDS: dict[str, str] = {
    _GRP_AGG: "aggregates",
    _GRP_AI_SCHED: "ai-optimizer",
    _GRP_POCKET: "pocket",
    _GRP_PREDICTIVE: "predictive",
    _GRP_LIMITS: "limits",
    _GRP_REGIONAL: "regional",
    _GRP_METADATA_AUTHORITY: "metadata-authority",
}

# Agent settings ui_groups removed: agent fields persist on
# ProjectAgentConfig and are edited via the project-drawer agent tabs
# directly (not through the registry).


# ---------------------------------------------------------------------------
# SYSTEM — operator-only · 25 surfaced editable + 1 read-only env mirror
# Plus 2 internal AI-timeout knobs kept for operational tuning (surfaced=False).
# ---------------------------------------------------------------------------

_SYSTEM_SETTINGS: list[SettingDef] = [
    SettingDef(
        key="optimizer.ai_prompt_token_budget",
        level="system", type="int", default=80_000,
        section="AI optimizer",
        description="Maximum estimated input tokens in one AI advisor request. The advisor stops before calling the provider if the final prompt exceeds this limit.",
        validator=_validate_positive_int,
        label="AI advisor request token limit",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="tokens",
    ),
    SettingDef(
        key="optimizer.telemetry_cost_weight_mib",
        level="system", type="float", default=0.5,
        section="AI optimizer",
        description="Priority points per mebibyte scanned when ordering patterns in newly collected advisor telemetry. This does not set a price or change aggregate valuation.",
        validator=_validate_non_negative_float,
        label="Advisor telemetry weight for data scanned",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="points per MiB",
    ),
    SettingDef(
        key="optimizer.telemetry_cost_weight_second",
        level="system", type="float", default=2.0,
        section="AI optimizer",
        description="Priority points per second of query time when ordering patterns in newly collected advisor telemetry.",
        validator=_validate_non_negative_float,
        label="Advisor telemetry weight for query time",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="points per second",
    ),
    SettingDef(
        key="optimizer.telemetry_cost_weight_occurrence",
        level="system", type="float", default=10.0,
        section="AI optimizer",
        description="Priority points per query occurrence when ordering patterns in newly collected advisor telemetry.",
        validator=_validate_non_negative_float,
        label="Advisor telemetry weight for query frequency",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="points per query",
    ),
    SettingDef(
        key="optimizer.agent_suggestion_weight",
        level="system", type="int", default=3,
        section="AI optimizer",
        description="Query-miss-equivalent demand recorded for one chat aggregate suggestion.",
        validator=_validate_positive_int,
        label="Chat suggestion weight",
        ui_group=_GRP_AI_SCHED, ui_control="number",
        restart_required=True,
    ),
    # Authentication
    SettingDef(
        key="auth.jwt_expire_minutes",
        level="system", type="int", default=60,
        section="Authentication",
        description="JWT session lifetime in minutes.",
        validator=_validate_positive_int,
        label="Session lifetime",
        ui_group=_GRP_SECURITY, ui_control="number", unit="minutes",
        ui_help="How long a user's login session lasts before they must sign in again.",
    ),
    SettingDef(
        key="auth.legacy_browser_logout_deadline",
        level="system", type="int", default=0,
        section="Authentication",
        description="Earliest time to confirm legacy browser sign-out, in Unix seconds. Zero keeps sign-out pending.",
        validator=_validate_non_negative_int,
        label="Legacy browser sign-out deadline",
        ui_group=_GRP_SECURITY, ui_control="number", unit="Unix seconds",
        ui_help="Set this after draining old sign-in replicas. Zero keeps legacy sign-out pending.",
    ),

    # Scheduler cadences — operational timing; hidden from the primary UI.
    # Require restart because APScheduler binds job schedules at startup.
    # Defaults are pre-staggered (hours 2-6 UTC, minutes 5/20) and safe.
    SettingDef(
        key="scheduler.refresh_check_minute",
        level="system", type="int", default=5,
        section="Scheduling", restart_required=True,
        description="Minute of every hour at which the refresh sweep runs.",
        validator=_validate_minute,
        label="Refresh sweep minute",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="minute (0-59)",
        surfaced=False,
    ),
    SettingDef(
        key="scheduler.aggregate_failure_retry_delay_hours",
        level="system", type="int", default=6,
        section="Scheduling",
        description=(
            "Hours to wait after a round-trip mismatch or repeated aggregate refresh failure "
            "before another automatic attempt."
        ),
        validator=_validate_positive_int,
        surfaced=False,
    ),
    SettingDef(
        key="scheduler.retirement_hour",
        level="system", type="int", default=3,
        section="Scheduling", restart_required=True,
        description="Hour of day (0-23) when unused-aggregate cleanup runs.",
        validator=_validate_hour,
        label="Aggregate cleanup",
        ui_group=_GRP_SCHEDULER, ui_control="hour-of-day",
        ui_help="Daily time (UTC) when unused aggregates are cleaned up.",
    ),
    SettingDef(
        key="scheduler.schema_drift_hour",
        level="system", type="int", default=4,
        section="Scheduling", restart_required=True,
        description="Hour of day (0-23) when source-schema check runs.",
        validator=_validate_hour,
        label="Source schema check",
        ui_group=_GRP_SCHEDULER, ui_control="hour-of-day",
        ui_help="Daily time (UTC) when source database schema changes are detected.",
    ),
    SettingDef(
        key="scheduler.optimizer_sweep_hour",
        level="system", type="int", default=5,
        section="Scheduling", restart_required=True,
        description="Hour of day (0-23) when AI advisor runs.",
        validator=_validate_hour,
        label="AI advisor",
        ui_group=_GRP_SCHEDULER, ui_control="hour-of-day",
        ui_help="Daily time (UTC) when the AI advisor analyses query patterns and recommends aggregates.",
    ),
    SettingDef(
        key="scheduler.predictive_feedback_hour",
        level="system", type="int", default=6,
        section="Scheduling", restart_required=True,
        description="Hour of day (0-23) when predictive-aggregate validation runs.",
        validator=_validate_hour,
        label="Predictive aggregate check",
        ui_group=_GRP_SCHEDULER, ui_control="hour-of-day",
        ui_help="Daily time (UTC) when predicted aggregates are validated against real queries.",
    ),
    SettingDef(
        key="scheduler.pocket_eviction_hour",
        level="system", type="int", default=2,
        section="Scheduling", restart_required=True,
        description="Hour of day (UTC) for pocket table cleanup.",
        validator=_validate_hour,
        label="Pocket table cleanup",
        ui_group=_GRP_SCHEDULER, ui_control="hour-of-day",
        ui_help="Daily time (UTC) when stale pocket tables are removed.",
    ),
    SettingDef(
        key="scheduler.pocket_refresh_minute",
        level="system", type="int", default=20,
        section="Scheduling", restart_required=True,
        description="Minute of each hour for pocket refresh sweep.",
        validator=_validate_minute,
        label="Pocket refresh sweep minute",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="minute (0-59)",
        surfaced=False,
    ),
    SettingDef(
        key="scheduler.kpi_snapshot_minute",
        level="system", type="int", default=45,
        section="Scheduling", restart_required=True,
        description="Minute of each hour for KPI snapshot sweep.",
        validator=_validate_minute,
        label="KPI snapshot sweep minute",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="minute (0-59)",
        surfaced=False,
    ),
    SettingDef(
        key="scheduler.kpi_snapshot_purge_hour",
        level="system", type="int", default=6,
        section="Scheduling", restart_required=True,
        description="UTC hour for daily KPI snapshot purge sweep.",
        validator=_validate_hour,
        label="KPI snapshot purge hour (UTC)",
        ui_group=_GRP_SCHEDULER, ui_control="hour-of-day",
        ui_help="Daily time (UTC) when excess KPI snapshots are purged.",
    ),
    SettingDef(
        key="scheduler.kpi_snapshot_eval_timeout_seconds",
        level="system", type="int", default=30,
        section="Scheduling", restart_required=True,
        description=(
            "Per-model HTTP timeout (seconds) for the KPI snapshot sweep's "
            "evaluate-batch call to the model-service. Must stay well below the "
            "service token lifetime so a slow model can never outlive its token."
        ),
        validator=_validate_positive_int,
        label="KPI snapshot evaluate timeout (s)",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="seconds",
        surfaced=False,
    ),
    # Durable drains and the AI advisor dispatch: the three tenant sweeps whose
    # cadence is a pair of cron fields. Once a day by default, at different
    # minutes so they do not start together; each also runs once whenever the
    # scheduler starts. Hour "*" with minute "*" restores every minute; hour
    # "*" with a fixed minute is hourly.
    SettingDef(
        key="scheduler.webhook_drain_hour",
        level="system", type="str", default="1",
        section="Scheduling", restart_required=True,
        description=(
            "Cron hour specification (UTC) for the webhook delivery drain, which "
            "retries deliveries whose first attempt failed. '*' means every hour."
        ),
        validator=_validate_cron_hour_spec,
        label="Webhook retry sweep hour (UTC)",
        ui_group=_GRP_SCHEDULER, ui_control="text",
        ui_help=(
            "When failed webhook deliveries are retried. Default: once a day. "
            "Set hour and minute both to * to retry every minute."
        ),
    ),
    SettingDef(
        key="scheduler.webhook_drain_minute",
        level="system", type="str", default="10",
        section="Scheduling", restart_required=True,
        description=(
            "Cron minute specification for the webhook delivery drain. '*' "
            "means every minute of the configured hour."
        ),
        validator=_validate_cron_minute_spec,
        label="Webhook retry sweep minute",
        ui_group=_GRP_SCHEDULER, ui_control="text",
    ),
    SettingDef(
        key="scheduler.physical_cleanup_drain_hour",
        level="system", type="str", default="1",
        section="Scheduling", restart_required=True,
        description=(
            "Cron hour specification (UTC) for the physical cleanup drain, which "
            "retries the removal of aggregate and pocket tables whose immediate "
            "removal failed. '*' means every hour."
        ),
        validator=_validate_cron_hour_spec,
        label="Table removal retry sweep hour (UTC)",
        ui_group=_GRP_SCHEDULER, ui_control="text",
        ui_help=(
            "When the removal of deleted aggregate and pocket tables is retried. "
            "Default: once a day. Set hour and minute both to * to retry every minute."
        ),
    ),
    SettingDef(
        key="scheduler.physical_cleanup_drain_minute",
        level="system", type="str", default="25",
        section="Scheduling", restart_required=True,
        description=(
            "Cron minute specification for the physical cleanup drain. '*' "
            "means every minute of the configured hour."
        ),
        validator=_validate_cron_minute_spec,
        label="Table removal retry sweep minute",
        ui_group=_GRP_SCHEDULER, ui_control="text",
    ),
    SettingDef(
        key="scheduler.ai_run_dispatch_hour",
        level="system", type="str", default="*",
        section="Scheduling", restart_required=True,
        description=(
            "Cron hour specification (UTC) for the durable AI advisor dispatch "
            "sweep, which starts advisor runs accepted as 'queued' whose "
            "immediate start did not happen. '*' means every hour."
        ),
        validator=_validate_cron_hour_spec,
        label="AI advisor dispatch sweep hour (UTC)",
        ui_group=_GRP_SCHEDULER, ui_control="text",
        ui_help=(
            "When queued AI advisor runs that did not start at once are picked "
            "up and started. Default: every hour, at the configured minute. A "
            "run that waits in the queue is never marked failed for waiting; "
            "this interval only decides how long it waits. Set hour and minute "
            "both to * to check every minute."
        ),
    ),
    SettingDef(
        key="scheduler.ai_run_dispatch_minute",
        level="system", type="str", default="40",
        section="Scheduling", restart_required=True,
        description=(
            "Cron minute specification for the durable AI advisor dispatch "
            "sweep. '*' means every minute of the configured hour."
        ),
        validator=_validate_cron_minute_spec,
        label="AI advisor dispatch sweep minute",
        ui_group=_GRP_SCHEDULER, ui_control="text",
    ),
    SettingDef(
        key="scheduler.excluded_tenants",
        level="system", type="str", default="",
        section="Scheduling", restart_required=True,
        description=(
            "Tenant slugs, separated by commas, that the scheduler's tenant "
            "sweeps skip. The tenants stay active and usable; only scheduled "
            "background work (refreshes, snapshots, monitors, retention, "
            "retries) is not run for them. Empty means no tenant is skipped."
        ),
        validator=_validate_tenant_slug_list,
        label="Tenants excluded from scheduled work",
        ui_group=_GRP_SCHEDULER, ui_control="text",
        ui_help=(
            "Comma-separated tenant slugs the scheduler does not visit. Use it "
            "for tenants that are kept but no longer need background work. A "
            "skipped tenant's aggregates, pockets, Named Query results and KPI "
            "snapshots are not refreshed on schedule."
        ),
    ),
    SettingDef(
        key="scheduler.ai_run_dispatch_timeout_seconds",
        level="system", type="int", default=15,
        section="Scheduling", restart_required=True,
        description=(
            "Bug-8034: HTTP timeout (seconds) for the dispatch sweep's call to "
            "the optimizer's internal execute route. The call only starts the "
            "run; it does not wait for the advisor to finish."
        ),
        validator=_validate_positive_int,
        label="AI advisor dispatch timeout (s)",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="seconds",
        surfaced=False,
    ),
    SettingDef(
        key="scheduler.ai_run_dispatch_max_attempts",
        level="system", type="int", default=5,
        section="Scheduling", restart_required=True,
        description=(
            "How many times a queued AI advisor run is handed to the optimizer "
            "without being accepted before the run is marked failed with the "
            "hand-off reason. Waiting in the queue is not counted and is never "
            "a failure."
        ),
        validator=_validate_positive_int,
        label="AI advisor start attempts before a run is failed",
        ui_group=_GRP_SCHEDULER, ui_control="number",
        ui_help=(
            "A queued run is started on the next dispatch sweep. If the "
            "optimizer refuses it or cannot be reached, the attempt is counted "
            "and the run stays queued. After this many attempts the run is "
            "marked failed."
        ),
    ),
    SettingDef(
        key="optimizer.ai_run_claim_grace_seconds",
        level="system", type="int", default=120,
        section="Scheduling", restart_required=True,
        description=(
            "Bug-8034 / review F-559-02: how long a freshly dispatcher-claimed "
            "AI advisor run is protected from the optimizer's orphan janitor. "
            "The janitor treats a free per-model lock as proof of a dead "
            "executor, but a run claimed seconds ago has not reached its lock "
            "yet. During a rolling deploy the starting optimizer would "
            "otherwise terminal-fail a run the scheduler just legitimately "
            "claimed. Raise it only if hand-offs are slower than this."
        ),
        validator=_validate_positive_int,
        label="AI advisor wait before a started run with no executor is failed (s)",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="seconds",
        ui_help=(
            "A run that left the queue and has nothing executing it (the "
            "optimizer stopped while it was in flight, or never took it over) "
            "is marked failed once it has been started for longer than this. "
            "A run that is still executing is never failed by this rule."
        ),
    ),
    SettingDef(
        key="optimizer.ai_run_max_seconds",
        level="system", type="int", default=3600,
        section="Scheduling", restart_required=False,
        description=(
            "The longest an AI advisor run may execute. A run still executing "
            "after this time is stopped and marked failed with that reason, so "
            "a run that hangs cannot block later runs of its model. Applies to "
            "scheduled and manual runs."
        ),
        validator=_validate_positive_int,
        label="AI advisor maximum run time (s)",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="seconds",
        ui_help=(
            "A run that is still executing after this time is stopped and "
            "marked failed. Changes apply to new runs after the settings refresh."
        ),
    ),
    SettingDef(
        key="optimizer.ai_run_janitor_interval_seconds",
        level="system", type="int", default=300,
        section="Scheduling", restart_required=True,
        description=(
            "Bug-8034 / review F-559-01-R2: how often the optimizer re-runs its "
            "orphan-run janitor. The janitor also ran at startup only, so a run "
            "claimed just before its dispatcher died was skipped by the claim "
            "grace and then never revisited — it stayed 'running' forever and "
            "blocked every later run of that model. Must be shorter than the "
            "delay operators will accept before a dead claim is reconciled."
        ),
        validator=_validate_positive_int,
        label="AI advisor orphan janitor interval (s)",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="seconds",
        surfaced=False,
    ),
    SettingDef(
        key="scheduler.agent_retention_hour",
        level="system", type="int", default=6,
        section="Scheduling", restart_required=True,
        description="UTC hour for the daily agent conversation retention sweep.",
        validator=_validate_hour,
        label="Agent retention sweep hour (UTC)",
        ui_group=_GRP_SCHEDULER, ui_control="hour-of-day",
        ui_help=(
            "Daily time (UTC) when inactive agent conversations are soft-deleted "
            "per project retention, and conversations soft-deleted beyond the "
            "purge grace period are permanently removed."
        ),
    ),
    SettingDef(
        key="scheduler.agent_purge_grace_days",
        level="system", type="int", default=30,
        section="Scheduling", restart_required=True,
        description=(
            "Days a soft-deleted agent conversation is retained before the "
            "retention sweep hard-purges it. 0 = never auto-purge (default 30)."
        ),
        validator=_validate_non_negative_int,
        label="Agent conversation purge grace period",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="days",
        ui_help=(
            "After an agent conversation is soft-deleted (inactive beyond its "
            "project retention window), it is kept this many extra days so it "
            "can still be recovered, then permanently deleted to reclaim "
            "storage. Set to 0 to keep soft-deleted conversations indefinitely."
        ),
    ),
    SettingDef(
        key="scheduler.receipt_retention_days",
        level="system", type="int", default=30,
        section="Scheduling",
        description="Days to keep execution receipts. 0 keeps them indefinitely.",
        validator=_validate_non_negative_int,
        label="Receipt retention period",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="days",
        ui_help="Receipts older than this period are purged daily. 0 disables purging.",
        restart_required=True,
    ),
    SettingDef(
        key="scheduler.webhook_delivery_retention_days",
        level="system", type="int", default=30,
        section="Scheduling", restart_required=True,
        description=(
            "Bug-6316: days a terminal webhook delivery row (delivered or "
            "dead-lettered) is retained before the retention sweep purges it. "
            "0 = never auto-purge. In-flight (pending) deliveries are never "
            "purged regardless of age."
        ),
        validator=_validate_non_negative_int,
        label="Webhook delivery retention period",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="days",
        ui_help=(
            "Delivered and dead-lettered webhook delivery records are kept this "
            "many days so their history can be inspected, then permanently "
            "deleted to reclaim storage. Set to 0 to keep them indefinitely. "
            "Pending (not-yet-delivered) records are never purged."
        ),
    ),
    SettingDef(
        key="scheduler.job_execution_retention_days",
        level="system", type="int", default=30,
        section="Scheduling",
        description=(
            "Days to keep finished scheduler execution history. The latest record for each job "
            "and running attempts are always kept. Set 0 to disable pruning."
        ),
        validator=_validate_non_negative_int,
        surfaced=False,
    ),
    SettingDef(
        key="scheduler.notification_delivery_retention_days",
        level="system", type="int", default=30,
        section="Scheduling", restart_required=True,
        description=(
            "Bug-8385: days an email delivery record or in-app alert is "
            "retained before the retention sweep purges it. 0 = never "
            "auto-purge. Every record is a terminal outcome (sent, or failed "
            "including a misconfiguration skip), so none is in flight."
        ),
        validator=_validate_non_negative_int,
        label="Notification delivery retention period",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="days",
        ui_help=(
            "Records of email attempts and in-app alerts are kept this "
            "many days so a channel that has been failing can be inspected, "
            "then permanently deleted to reclaim storage. Set to 0 to keep "
            "them indefinitely."
        ),
    ),
    SettingDef(
        key="scheduler.misfire_grace_seconds_short",
        level="system", type="int", default=3600,
        section="Scheduling", restart_required=True,
        description="Misfire tolerance window for short-cadence jobs.",
        validator=_validate_positive_int,
        label="Short-job misfire tolerance",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="seconds",
        ui_help="If a short-cadence job is late by more than this, skip it instead of running late.",
        surfaced=False,
    ),
    SettingDef(
        key="scheduler.misfire_grace_seconds_long",
        level="system", type="int", default=3600,
        section="Scheduling", restart_required=True,
        description="Misfire tolerance window for long-cadence jobs.",
        validator=_validate_positive_int,
        label="Long-job misfire tolerance",
        ui_group=_GRP_SCHEDULER, ui_control="number", unit="seconds",
        ui_help="If a long-cadence job is late by more than this, skip it instead of running late.",
        surfaced=False,
    ),

    SettingDef(
        key="metadata.field_surface_timeout_seconds",
        level="system", type="int", default=15,
        section="Metadata requests",
        description="Wait limit for governed field, persona and glossary reads between services.",
        validator=_validate_positive_int,
        label="Governed metadata timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="row_security.simulation_timeout_seconds",
        level="system", type="int", default=30,
        section="Row security",
        description="Wait limit for the query router's row-security simulation probe.",
        validator=_validate_positive_int,
        label="Row-security simulation timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        surfaced=False,
        restart_required=True,
    ),

    # Gateway HTTP client timeouts — operational; hidden from primary UI.
    SettingDef(
        key="gateway.router_client_timeout_default",
        level="system", type="int", default=15,
        section="Gateway timeouts",
        description="Default downstream HTTP client timeout in seconds.",
        validator=_validate_positive_int,
        label="Default downstream timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help="Default timeout for HTTP calls between Tessallite services.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="gateway.router_client_timeout_medium",
        level="system", type="int", default=30,
        section="Gateway timeouts",
        description="Medium-weight downstream HTTP client timeout (hierarchy fetch, auth discover).",
        validator=_validate_positive_int,
        label="Medium-weight timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help="Timeout for medium-weight calls (hierarchy fetch, auth discovery).",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="gateway.router_client_timeout_long",
        level="system", type="int", default=60,
        section="Gateway timeouts",
        description="Long-running downstream HTTP client timeout.",
        validator=_validate_positive_int,
        label="Long-running call timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help="Timeout for longer downstream calls such as list endpoints.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="gateway.router_client_timeout_xlong",
        level="system", type="int", default=120,
        section="Gateway timeouts",
        description="Extra-long downstream HTTP client timeout (large queries).",
        validator=_validate_positive_int,
        label="Extra-long call timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help="Timeout for the heaviest downstream calls, such as large query results.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="gateway.router_client_idle_limit",
        level="system", type="int", default=300,
        section="Gateway timeouts",
        description="Longest silence accepted on a downstream call that has no other time limit.",
        validator=_validate_positive_int,
        label="Idle connection limit",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help="Safety net for calls whose duration the BI tool decides, such as the catalogue list: "
                "a connection that carries no data for this long is closed.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="gateway.login_retry_attempts",
        level="system", type="int", default=1,
        section="Gateway timeouts",
        description="Extra retry attempts for gateway login relays after a transport timeout (Cloud Run cold start).",
        validator=_validate_non_negative_int,
        label="Login retry attempts",
        ui_group=_GRP_NETWORK, ui_control="number", unit="attempts",
        ui_help="How many times the gateway retries a credential login after a downstream timeout before failing the request.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="gateway.subtotal_grain_max_concurrency",
        level="system", type="int", default=4,
        section="Gateway timeouts",
        description=(
            "Maximum number of subtotal grain / calc-member re-query SQL calls "
            "the XMLA Execute path fires concurrently. Caps the fan-out a single "
            "deep multi-hierarchy pivot can put on the query-router and source DB."
        ),
        validator=_validate_positive_int,
        label="XMLA subtotal query concurrency",
        ui_group=_GRP_NETWORK, ui_control="number", unit="queries",
        ui_help=(
            "Upper bound on concurrent subtotal/re-query SQL calls per XMLA "
            "Execute. Lower values protect the source DB; higher values speed "
            "deep pivots."
        ),
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="gateway.xmla_session_private_view_limit",
        level="system", type="int", default=0,
        section="Gateway security",
        description="Maximum private grouping views in one XMLA connection. 0 means unlimited.",
        validator=_validate_non_negative_int,
        label="Private grouping views per connection",
        ui_group=_GRP_SECURITY, ui_control="number", unit="views",
        ui_help="0 means unlimited. A positive value limits stored private views per connection. Replacing an existing view does not consume another slot.",
        restart_required=True,
    ),
    SettingDef(
        key="gateway.xmla_sessions_per_user_limit",
        level="system", type="int", default=50,
        section="Gateway security",
        description=(
            "Maximum open XMLA sessions of one user. A new session beyond it "
            "replaces that user's least recently used session."
        ),
        validator=_validate_positive_int,
        label="XMLA sessions per user",
        ui_group=_GRP_SECURITY, ui_control="number", unit="sessions",
        ui_help=(
            "Each Excel or Power BI connection keeps a session. When one user "
            "opens a session beyond this number, the session that user has not "
            "used for the longest time ends, with its calculated members and "
            "private views."
        ),
        restart_required=True,
    ),
    SettingDef(
        key="gateway.xmla_session_calculated_member_limit",
        level="system", type="int", default=200,
        section="Gateway security",
        description="Maximum session calculated members in one XMLA connection.",
        validator=_validate_positive_int,
        label="Calculated members per connection",
        ui_group=_GRP_SECURITY, ui_control="number", unit="members",
        ui_help=(
            "Limits the calculated measures and members a client such as Excel "
            "defines in one connection. Replacing an existing member does not "
            "use another place."
        ),
        restart_required=True,
    ),
    SettingDef(
        key="gateway.xmla_grouping_other_caption",
        level="system", type="str", default="Other",
        section="Gateway security",
        description=(
            "Caption of the one member that holds every item outside a private "
            "group, at a grouping level. Excel shows its own label for it."
        ),
        validator=_validate_non_empty_str,
        label="Caption for ungrouped items",
        ui_group=_GRP_SECURITY, ui_control="text",
        ui_help="Shown by clients other than Excel for the member that holds the items not in any group.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="gateway.xmla_ranked_parent_limit",
        level="system", type="int", default=64,
        section="Gateway timeouts",
        description="Maximum parent members whose children XMLA ranks per Execute.",
        validator=_validate_positive_int,
        label="XMLA ranked parent limit",
        ui_group=_GRP_NETWORK, ui_control="number", unit="members",
        ui_help="Inner-field Top and Bottom filters can issue one governed query per parent member.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="gateway.subtotal_grain_max_queries",
        level="system", type="int", default=64,
        section="Gateway timeouts",
        description=(
            "Hard budget on rollup grain SQL queries per XMLA Execute and "
            "parent-bounded hierarchy previews per descendant Discover. "
            "A native-All PivotTable with N flat fields on one "
            "axis requests the full CrossJoin lattice, 2^N - 1 rollup grains "
            "(Bug-9845); beyond this budget the Execute is refused with a clear "
            "fault instead of fanning out unboundedly (deep-review F4)."
        ),
        validator=_validate_positive_int,
        label="XMLA subtotal query budget",
        ui_group=_GRP_NETWORK, ui_control="number", unit="queries",
        ui_help=(
            "Maximum rollup grain queries per PivotTable request or "
            "parent previews per descendant-member request. "
            "64 admits six one-level fields on one axis; raise it only with "
            "source capacity to match."
        ),
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="query_router.aggregate_inventory_max_models",
        level="system", type="int", default=16,
        section="Aggregates",
        description="Maximum model aggregate inventories cached per query-router process.",
        validator=_validate_positive_int,
        label="Aggregate inventory cache capacity",
        ui_group=_GRP_AGG, ui_control="number", unit="models",
        ui_help="Each query router retains this many models' most recently used aggregate inventories.",
        restart_required=True,
    ),
    SettingDef(
        key="query_router.grouping_sets_dialects",
        level="system", type="str", default="postgres,bigquery",
        section="Gateway timeouts",
        description=(
            "Comma-separated sqlglot dialects allowed to serve a rollup lattice "
            "with GROUP BY GROUPING SETS in one source operation (Bug-9864). A "
            "model whose source dialect is not listed is refused the lattice, "
            "and the XMLA gateway falls back to the bounded one-query-per-grain "
            "path -- same numbers, more queries. Only the listed dialects are "
            "verified to render and execute the clause and its GROUPING() "
            "markers identically to the per-grain queries; widen the list only "
            "with evidence for the added dialect."
        ),
        label="Rollup lattice dialects",
        ui_group=_GRP_NETWORK, ui_control="text",
        ui_help=(
            "Source dialects that serve a PivotTable's whole subtotal lattice "
            "in one query instead of one query per subtotal grain. Unlisted "
            "dialects keep the slower per-grain path."
        ),
        surfaced=False,
        restart_required=True,
    ),
    # Bug-7043: CLS catalogue staleness TTL. After CLS configuration changes
    # a JDBC connection's cached catalogue may list columns the persona no
    # longer has access to (or omit newly-allowed columns). This TTL controls
    # how often the gateway re-fetches model metadata to refresh the catalogue.
    # Default 60 seconds: catalogue metadata only, never query results. 0
    # re-validates on every catalogue query. A stored system value comes first,
    # then GATEWAY_CATALOGUE_CLS_TTL, then this default.
    SettingDef(
        key="gateway.catalogue_cls_ttl",
        level="system", type="int", default=60,
        env_var="GATEWAY_CATALOGUE_CLS_TTL",
        section="Gateway security",
        description=(
            "Time in seconds to reuse JDBC catalogue metadata while its live model and "
            "named-query revisions still match. Changed security policies cause an "
            "immediate refresh. At 0, the gateway also rechecks the caller's live persona "
            "choices on every catalogue read. The system setting takes precedence over "
            "the environment variable."
        ),
        validator=_validate_non_negative_int,
        label="Catalogue CLS refresh TTL",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help=(
            "How long a JDBC connection may serve cached catalogue metadata "
            "before re-checking persona column restrictions. Set to 0 for "
            "immediate CLS enforcement in the field list; increase to reduce "
            "model-service load for tenants that rarely change CLS."
        ),
        surfaced=False,
        restart_required=True,
    ),

    # Control-plane timeouts — operational; hidden from primary UI.
    SettingDef(
        key="control.scheduler_config_timeout",
        level="system", type="int", default=5,
        section="Control plane",
        description="Scheduler config API call timeout.",
        validator=_validate_positive_int,
        label="Scheduler config call timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        surfaced=False,
    ),
    SettingDef(
        key="control.llm_config_timeout",
        level="system", type="int", default=90,
        section="Control plane",
        description="LLM provider configuration API call timeout.",
        validator=_validate_positive_int,
        label="LLM config call timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        surfaced=False,
    ),
    SettingDef(
        key="control.admin_timeout",
        level="system", type="int", default=300,
        section="Control plane",
        description="Admin API call timeout; also the limit for one schema upgrade.",
        validator=_validate_positive_int,
        label="Admin call timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        surfaced=False,
    ),

    # AI-run derived timeouts — kept for operational tuning, not surfaced
    # in the primary System UI (see ``surfaced=False``).
    SettingDef(
        key="ai.run_min_timeout",
        level="system", type="int", default=300,
        section="AI", restart_required=True,
        description="Minimum timeout for AI optimizer runs.",
        validator=_validate_positive_int,
        label="AI run minimum timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help="Never use an AI-run timeout below this, even if the derived value is smaller.",
        surfaced=False,
    ),
    SettingDef(
        key="ai.run_timeout_multiplier",
        level="system", type="float", default=5.0,
        section="AI", restart_required=True,
        description="Multiplier applied to LLM timeout to derive AI run timeout.",
        label="AI run timeout multiplier",
        ui_group=_GRP_NETWORK, ui_control="number",
        ui_help="AI-run timeout = this multiplier x LLM call timeout.",
        surfaced=False,
    ),

    SettingDef(
        key="llm.anthropic_budget_model_prefixes",
        level="system", type="list[str]", default=[
            "claude-3",
            "claude-haiku-4-5",
            "claude-sonnet-4-5",
            "claude-opus-4-5",
            "claude-opus-4-1",
            "claude-opus-4-0",
            "claude-sonnet-4-0",
            "claude-opus-4-2025",
            "claude-sonnet-4-2025"
        ],
        section="LLM",
        label="Budget-based Anthropic model prefixes", ui_group=_GRP_AI_LIMITS, ui_control="dict",
        description="Anthropic model prefixes accepting explicit thinking budgets and sampling. Other models use adaptive thinking.",
        validator=_validate_model_prefixes,
    ),
    SettingDef(
        key="llm.anthropic_adaptive_token_floor",
        level="system", type="int", default=16000,
        section="LLM",
        label="Adaptive thinking token floor", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Minimum output token allowance including adaptive thinking.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.narrate_rows", level="system", type="int", default=25,
        section="Agent", surfaced=False, restart_required=True,
        description="Startup fallback for AGENT_MAX_NARRATE_ROWS.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.example_rows", level="system", type="int", default=2,
        section="Agent", label="Narration example rows",
        ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Maximum sample rows in the Markdown and HTML narration examples.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.rich_example_rows", level="system", type="int", default=3,
        section="Agent", label="Rich HTML example rows",
        ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Maximum sample rows in the rich HTML narration example.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.trend_threshold_rows", level="system", type="int", default=5,
        section="Agent", label="Trend summary threshold",
        ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Use trend summary instructions above this many sampled rows with dates.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.tool_diagnostic_chars", level="system", type="int", default=200,
        section="Agent", label="Planner diagnostic length",
        ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Characters of malformed tool output retained for diagnostics.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.judge_sample_rows", level="system", type="int", default=50,
        section="Agent", label="Judge sample rows",
        ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Maximum result rows shown to the judge alongside full-result facts.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.history_window_turns", level="system", type="int", default=30,
        section="Agent", label="Planner history window",
        ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Conversation turns loaded for grounding, increased to the project history depth if larger.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.catalogue_timeout_seconds", level="system", type="int", default=15,
        section="Agent", label="Planner catalogue timeout (seconds)",
        ui_group=_GRP_NETWORK, ui_control="number",
        description="Time allowed to read scoped KPI and named set catalogues.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.pattern_examples",
        level="system", type="int", default=2,
        section="Agent",
        label="Examples per question pattern", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Examples per question pattern in planner context.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.dimension_aliases",
        level="system", type="int", default=30,
        section="Agent",
        label="Dimension aliases per model", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Dimension aliases per model in planner context.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.calendar_aliases",
        level="system", type="int", default=6,
        section="Agent",
        label="Calendar aliases per model", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Calendar aliases per model in planner context.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.example_questions",
        level="system", type="int", default=8,
        section="Agent",
        label="Example questions per model", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Example questions per model in planner context.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.attribute_description_chars",
        level="system", type="int", default=120,
        section="Agent",
        label="Attribute description length", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Maximum characters per attribute description in the planner catalogue.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.query_shapes_chars",
        level="system", type="int", default=20000,
        section="Agent",
        label="Query shape character budget", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Character budget for planner query shapes.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.question_patterns_chars",
        level="system", type="int", default=32000,
        section="Agent",
        label="Question pattern character budget", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Character budget for planner question patterns.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="agent.judge_diagnostic_chars",
        level="system", type="int", default=500,
        section="Agent",
        label="Judge diagnostic length", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Maximum characters retained from malformed judge output.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="optimizer.glossary_batch_size",
        level="system", type="int", default=25,
        section="Optimizer",
        label="Glossary batch size", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Items per glossary generation call.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="optimizer.glossary_request_items",
        level="system", type="int", default=500,
        section="Optimizer",
        label="Glossary request limit", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Maximum items processed in one glossary request.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="optimizer.glossary_batch_delay_seconds",
        level="system", type="float", default=1.0,
        section="Optimizer",
        label="Glossary batch delay (seconds)", ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Seconds between glossary generation calls.",
        validator=_validate_non_negative_float,
    ),
    SettingDef(
        key="query.kpi_inventory_timeout_seconds",
        level="system", type="int", default=15,
        section="Query",
        label="KPI listing timeout (seconds)", ui_group=_GRP_NETWORK, ui_control="number",
        description="KPI owner listing timeout in seconds.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="query.kpi_batch_timeout_seconds",
        level="system", type="int", default=120,
        section="Query",
        label="KPI batch timeout (seconds)", ui_group=_GRP_NETWORK, ui_control="number",
        description="Live KPI batch evaluation timeout in seconds.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="deploy.refusal_examples", level="system", type="int", default=10,
        section="Deploy", label="Examples in deployment errors",
        ui_group=_GRP_RESULT, ui_control="number",
        description="Maximum invalid references or objects listed in a deployment refusal.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="deploy.agent_refresh_timeout_seconds",
        level="system", type="int", default=10,
        section="Deploy",
        label="Agent refresh timeout (seconds)", ui_group=_GRP_NETWORK, ui_control="number",
        description="Agent derived metadata refresh timeout in seconds.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="deploy.aggregate_rebuild_timeout_seconds",
        level="system", type="int", default=3600,
        section="Deploy",
        label="Aggregate rebuild timeout (seconds)", ui_group=_GRP_NETWORK, ui_control="number",
        description="Aggregate rebuild notification timeout in seconds.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="deploy.router_eviction_timeout_seconds",
        level="system", type="int", default=3,
        section="Deploy",
        label="Router eviction timeout (seconds)", ui_group=_GRP_NETWORK, ui_control="number",
        description="Router cache eviction timeout in seconds.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="llm.diagnostic_chars", level="system", type="int", default=500,
        section="LLM", label="Provider diagnostic length",
        ui_group=_GRP_AI_LIMITS, ui_control="number",
        description="Maximum characters from a provider response excerpt in errors.",
        validator=_validate_positive_int,
    ),
    SettingDef(
        key="frontend.pivot_max_row_dims", level="system", type="int", default=3,
        section="Frontend", label="Pivot row dimensions",
        ui_group=_GRP_RESULT, ui_control="number",
        description="Maximum number of dimensions offered by the pivot row picker.",
        validator=_validate_browser_limit,
    ),
    SettingDef(
        key="frontend.pivot_max_column_dims", level="system", type="int", default=3,
        section="Frontend", label="Pivot column dimensions",
        ui_group=_GRP_RESULT, ui_control="number",
        description="Maximum number of dimensions offered by the pivot column picker.",
        validator=_validate_browser_limit,
    ),
    SettingDef(
        key="frontend.pivot_max_cells",
        level="system", type="int", default=50000,
        section="Frontend",
        label="Pivot cell limit", ui_group=_GRP_RESULT, ui_control="number",
        description="Maximum cells rendered or exported by the pivot and row limit requested from the router.",
        validator=_validate_browser_limit,
    ),

    # Frontend defaults — operational; hidden from primary UI.
    SettingDef(
        key="frontend.endpoint_defaults",
        level="system", type="dict",
        default={
            "model_service_port": 8001,
            "query_router_port": 8002,
            "optimizer_port": 8003,
            "scheduler_port": 8004,
            "gateway_http_port": 8080,
            "gateway_jdbc_port": 5433,
        },
        section="Frontend", restart_required=True,
        description="Default ports surfaced in the EndpointsPanel UI and used by the SPA when no per-service override is set.",
        label="Service port defaults",
        ui_group=_GRP_FRONTEND, ui_control="dict",
        ui_help="Default ports the SPA uses for each backend service when a full-URL override is not set.",
        surfaced=False,
    ),
    SettingDef(
        key="frontend.api_base_overrides",
        level="system", type="dict",
        default={
            "model_service": None,
            "query_router": None,
            "optimizer": None,
            "scheduler": None,
            "agent_service": None,
        },
        section="Frontend", restart_required=True,
        description="Per-service base URL overrides for the SPA. null = derive from window.location.",
        label="SPA base URL overrides",
        ui_group=_GRP_FRONTEND, ui_control="dict",
        ui_help="Set a per-service full URL to override what the SPA calls. Leave entries empty to use the current origin.",
        surfaced=False,
    ),

    # Source query timeouts
    SettingDef(
        key="query.connect_timeout_seconds",
        level="system", type="int", default=10,
        section="Query timeouts",
        description="Timeout in seconds for establishing a connection to the source database.",
        validator=_validate_positive_int,
        label="Source connect timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help="Maximum time to wait when opening a connection to a source database.",
        restart_required=True,
    ),
    SettingDef(
        key="query.statement_timeout_seconds",
        level="system", type="int", default=120,
        section="Query timeouts",
        description="Timeout in seconds for source database query execution.",
        validator=_validate_positive_int,
        label="Query timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help="Maximum time a query is allowed to run on the source database before being cancelled.",
        restart_required=True,
    ),

    SettingDef(
        key="query.failure_spike_window_seconds",
        level="system", type="int", default=300,
        section="Query timeouts",
        description="Time window for counting query source and platform failures before sending an alert.",
        validator=_validate_positive_int,
        label="Query failure alert window", unit="seconds",
        ui_group=_GRP_NETWORK, ui_control="number", restart_required=True,
    ),
    SettingDef(
        key="query.failure_spike_threshold",
        level="system", type="int", default=10,
        section="Query timeouts",
        description="Number of query source and platform failures in the configured window needed to send an alert.",
        validator=_validate_positive_int,
        label="Query failure alert threshold",
        ui_group=_GRP_NETWORK, ui_control="number", restart_required=True,
    ),
    SettingDef(
        key="query.cache_canonical_dimensions_max_entries",
        level="system", type="int", default=256,
        section="Query router caches", label="Canonical dimension cache entries",
        description="Maximum number of entries per query-router replica.",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_canonical_dimensions_ttl_seconds",
        level="system", type="int", default=300,
        section="Query router caches", label="Canonical dimension cache lifetime",
        description="Time after which an entry can no longer be reused.",
        unit="seconds",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_pocket_parsed_sql_max_entries",
        level="system", type="int", default=512,
        section="Query router caches", label="Pocket parsed SQL cache entries",
        description="Maximum number of entries per query-router replica.",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_pocket_parsed_sql_ttl_seconds",
        level="system", type="int", default=300,
        section="Query router caches", label="Pocket parsed SQL cache lifetime",
        description="Time after which an entry can no longer be reused.",
        unit="seconds",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_pocket_model_tables_max_entries",
        level="system", type="int", default=256,
        section="Query router caches", label="Pocket model table cache entries",
        description="Maximum number of entries per query-router replica.",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_pocket_model_tables_ttl_seconds",
        level="system", type="int", default=300,
        section="Query router caches", label="Pocket model table cache lifetime",
        description="Time after which an entry can no longer be reused.",
        unit="seconds",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_pocket_join_graph_max_entries",
        level="system", type="int", default=256,
        section="Query router caches", label="Pocket join graph cache entries",
        description="Maximum number of entries per query-router replica.",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_pocket_join_graph_ttl_seconds",
        level="system", type="int", default=300,
        section="Query router caches", label="Pocket join graph cache lifetime",
        description="Time after which an entry can no longer be reused.",
        unit="seconds",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_aggregate_object_index_max_entries",
        level="system", type="int", default=256,
        section="Query router caches", label="Aggregate object index cache entries",
        description="Maximum number of entries per query-router replica.",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_aggregate_object_index_ttl_seconds",
        level="system", type="int", default=300,
        section="Query router caches", label="Aggregate object index cache lifetime",
        description="Time after which an entry can no longer be reused.",
        unit="seconds",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_collation_proof_max_entries",
        level="system", type="int", default=256,
        section="Query router caches", label="Collation proof cache entries",
        description="Maximum number of entries per query-router replica.",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="query.cache_collation_proof_ttl_seconds",
        level="system", type="int", default=60,
        section="Query router caches", label="Collation proof cache lifetime",
        description="Time after which an entry can no longer be reused.",
        unit="seconds",
        ui_group=_GRP_RESULT,
        validator=_validate_positive_int, restart_required=True,
    ),
    SettingDef(
        key="result.cache_max_bytes",
        level="system", type="int", default=64 * 1024 * 1024,
        section="Query router caches", label="Result cache budget",
        description="Maximum accounted bytes of cached responses and their keys per query-router replica.",
        ui_group=_GRP_RESULT, unit="bytes", validator=_validate_positive_int, restart_required=True,
    ),

    # System-wide query ceilings (model may override; see model section)
    SettingDef(
        key="result.max_rows",
        level="system", type="int", default=100_000,
        section="Result limits",
        description="Hard cap on rows returned by a single query.",
        validator=_validate_positive_int,
        label="Maximum rows per query",
        ui_group=_GRP_RESULT, ui_control="number", unit="rows",
        ui_help="System-wide row cap for one query. Results above the cap are refused. Models may override.",
        restart_required=True,
    ),
    SettingDef(
        key="result.max_source_bytes",
        level="system", type="int", default=256 * 1024 * 1024,
        section="Result limits",
        description=(
            "Hard cap on the in-memory size of one source result while it is "
            "read (Bug-10603). Reading stops and the query is refused once the "
            "result passes this size, so a single large result cannot exhaust "
            "the query router's memory."
        ),
        validator=_validate_positive_int,
        label="Maximum source result size",
        ui_group=_GRP_RESULT, ui_control="number", unit="bytes",
        ui_help="Largest source result a single query may hold in memory. Larger results are refused while they are read; add filters or raise this value.",
        restart_required=True,
    ),

    # Operational serving kill-switch (spec: architecture_derived-grain-operational-
    # serving.md §A). This is the master enable for derived-grain EXPRESSION-KEY
    # serving (an inline GROUP BY expression such as DATE_TRUNC answered from an
    # aggregate built at exactly that expression). It DEFAULTS TO ENABLED and is
    # an operator safety valve, NOT a turn-on gate: a serve additionally requires
    # an EXACT proof against the aggregate's built grain manifest. Setting this
    # Bug-13087: source-specific functions in a query are not bound by the
    # model (shared/semantic/standard_sql_functions.py).
    SettingDef(
        key="query.standard_sql_functions_only",
        level="system", type="bool", default=True,
        section="Security",
        description=(
            "When ON (default), a query may call only standard SQL functions: "
            "the ones the SQL parser recognises, the mathematical functions and "
            "a short approved list. A query that calls a source-specific "
            "function (for example pg_sleep, set_config, query_to_xml, dblink, "
            "nextval) is refused at binding for every caller. Such functions "
            "are not governed by the model: one that runs SQL text can read "
            "tables outside the model and outside row security, and one that "
            "changes the session affects later queries on that connection."
        ),
        label="Standard SQL functions only",
        ui_group=_GRP_SECURITY, ui_control="switch",
        ui_help=(
            "Refuse queries that call source-specific functions. Turn off only "
            "when every user of every model may run any function the source "
            "allows: a function that runs SQL text bypasses the model, column "
            "security and row security."
        ),
    ),
    # OFF routes every such query the ordinary way instantly. (Bug-10631: the
    # attribute-relationship relabel it once also governed was removed.)
    SettingDef(
        key="query.derived_expression_serving_enabled",
        level="system", type="bool", default=True,
        section="Derived-grain routing",
        description=(
            "Master enable (kill-switch) for derived-grain expression serving. "
            "Default ON. A query grouped by an inline expression (for example "
            "DATE_TRUNC) is answered from an aggregate only when this is ON AND "
            "the aggregate was built at exactly that expression. Turn OFF to "
            "route every such query the ordinary way immediately."
        ),
        label="Derived expression serving enabled",
        ui_group=_GRP_DERIVED, ui_control="switch",
        ui_help=(
            "When on, a query grouped by an inline expression such as "
            "DATE_TRUNC('month', order_date) can be answered from an aggregate "
            "built at exactly that expression. Turn off as an instant safety "
            "valve to route every such query the ordinary way."
        ),
    ),
    SettingDef(
        key="query.derived_expression_registry_version",
        level="system", type="str", default="v0",
        section="Derived-grain routing",
        description=(
            "Version tag of the function-semantics registry "
            "(derived_expression_semantics.json) in force. Participates in every "
            "derived proof's compatibility hash; a change quarantines / rebuilds "
            "affected artifact-owned derived keys before serving (spec §12, §17)."
        ),
        label="Derived registry version",
        ui_group=_GRP_DERIVED, ui_control="text",
        surfaced=False,
    ),
    # Bug-8615 phase G1. SYSTEM level on purpose: the threshold is the platform's
    # governance policy, not a per-model dial a modeller could raise to 1.0 to
    # silence their own BLOCKED finding. A ``model.``-prefixed key that lives at
    # system scope.
    SettingDef(
        key="model.join_population_row_effect_threshold",
        level="system", type="float",
        default=JOIN_POPULATION_ROW_EFFECT_THRESHOLD_DEFAULT,
        section="Aggregates",
        description=(
            "System row-effect threshold for deploy-time join governance. A "
            "measured, unresolved UNDECLARED effect above this value is BLOCKED; "
            "a filtering ENRICHMENT_ONLY effect is treated the same way. "
            "0.01 = 1% of rows. preserve_base_rows and unmeasured checks never "
            "block."
        ),
        validator=_validate_join_population_threshold,
        label="Join population deploy threshold",
        ui_group=_GRP_AGG, ui_control="number", unit="fraction of rows",
        ui_help=(
            "How much row loss or duplication a join may cause before an "
            "undeclared join is escalated from a warning to a blocking finding. "
            "0.01 means one percent of rows."
        ),
        surfaced=False,
    ),
    SettingDef(
        key="model.join_population_probe_budget_seconds",
        level="system", type="float",
        default=JOIN_POPULATION_PROBE_BUDGET_SECONDS_DEFAULT,
        section="Aggregates",
        description=(
            "Wall-clock budget for classifying ONE model's joins at deploy. "
            "Deploy is a synchronous request; once this is spent the remaining "
            "joins are recorded as unmeasured (the model's status reports "
            "evaluated=false) rather than holding the deploy open. 0 disables "
            "the bound."
        ),
        validator=_validate_join_population_budget,
        label="Join population probe budget",
        ui_group=_GRP_AGG, ui_control="number", unit="seconds",
        ui_help=(
            "How long the deploy-time join check may spend querying the source "
            "for one model before it stops and reports the rest as unchecked."
        ),
        surfaced=False,
    ),

    # Rate limiting
    SettingDef(
        key="rate_limit.enabled",
        level="system", type="bool", default=False,
        section="Rate limiting",
        description="Whether the gateway enforces the per-tenant ceiling for JDBC and XMLA data queries.",
        label="Enforce tenant query rate limits",
        ui_group=_GRP_RATE, ui_control="switch",
        ui_help="When on, JDBC and XMLA data queries share the requests-per-minute ceiling for each tenant. The gateway applies a change after it restarts.",
        restart_required=True,
    ),
    SettingDef(
        key="rate_limit.per_minute",
        level="system", type="int", default=120,
        section="Rate limiting",
        description="Maximum client data queries per tenant per minute across JDBC and XMLA gateway addresses.",
        validator=_validate_positive_int,
        label="Requests per tenant per minute",
        ui_group=_GRP_RATE, ui_control="number", unit="requests / minute",
        ui_help="One allowance per tenant for client data queries across JDBC and all XMLA addresses. Sign-in and metadata discovery use separate paths. XMLA returns HTTP 429 with Retry-After. JDBC returns a query error with the retry delay. The gateway applies a change after it restarts.",
        restart_required=True,
    ),
    SettingDef(
        key="rate_limit.login_per_minute",
        level="system", type="int", default=10,
        section="Rate limiting",
        description="Maximum failed web and XMLA password sign-ins per client address per minute (0 disables this limit).",
        validator=_validate_non_negative_int,
        label="Login attempts per client per minute",
        ui_group=_GRP_RATE, ui_control="number", unit="attempts / minute",
        ui_help="Limits failed web and XMLA password sign-ins per client address, independently of tenant query limits. Set to 0 to disable this ceiling. The gateway applies a change after it restarts.",
        restart_required=True,
    ),
    SettingDef(
        key="rate_limit.retry_after_seconds",
        level="system", type="int", default=60,
        section="Rate limiting",
        description="Retry-After value sent with 429 responses.",
        validator=_validate_positive_int,
        label="Retry-After delay",
        ui_group=_GRP_RATE, ui_control="number", unit="seconds",
        ui_help="Value returned to clients telling them how long to wait after a rate-limit rejection.",
        restart_required=True,
    ),
    # Bug-7231: ad-hoc KPI evaluation runs a live source query on every wizard
    # preview keystroke — expensive and unsaved. This per-USER ceiling caps that
    # storm independently of the coarse per-tenant ingress limit above. 0
    # disables the cap. Enforced via the bounded/shared action-quota engine.
    SettingDef(
        key="rate_limit.adhoc_kpi_per_minute",
        level="system", type="int", default=30,
        section="Rate limiting",
        description="Maximum ad-hoc KPI preview evaluations per user per minute (0 disables).",
        validator=_validate_non_negative_int,
        label="Ad-hoc KPI previews per user per minute",
        ui_group=_GRP_RATE, ui_control="number", unit="previews / minute",
        ui_help="Caps the live KPI wizard preview per user. Each preview runs a real query against the source, so an unbounded preview loop can storm the source database. 0 turns the cap off.",
    ),
    # Bug-7249: the public glossary share-link endpoints are unauthenticated
    # (the token in the URL is the credential) and model-service attaches its
    # platform limiter in login-only mode, so they get their own per-client cap.
    SettingDef(
        key="rate_limit.public_glossary_per_minute",
        level="system", type="int", default=60,
        section="Rate limiting",
        description="Maximum public glossary share-link requests per client address per minute (0 disables).",
        validator=_validate_non_negative_int,
        label="Public glossary requests per client per minute",
        ui_group=_GRP_RATE, ui_control="number", unit="requests / minute",
        ui_help="Caps reads of a shared glossary link (page and CSV/XLSX/PDF downloads) per client address. These links need no sign-in, so the cap stops one caller from overloading the service through a share link. 0 turns the cap off.",
    ),

    # Bug-6324: notification test-send abuse controls. "Send a test alert" is
    # a modeler-level action that puts arbitrary recipient addresses behind the
    # PLATFORM's verified SMTP identity. Unbounded, that is an open relay: a
    # single compromised modeler account can burn the sending reputation every
    # tenant depends on. These ceilings are per project and per hour.
    SettingDef(
        key="notifications.test_send_per_hour",
        level="system", type="int", default=10,
        section="Rate limiting",
        description=(
            "Maximum notification test-sends per project per hour. 0 disables "
            "test-sends entirely."
        ),
        validator=_validate_non_negative_int,
        label="Notification test-sends per project per hour",
        ui_group=_GRP_RATE, ui_control="number", unit="sends / hour",
        ui_help=(
            "Test alerts are delivered through the platform's own SMTP sender. "
            "This ceiling stops one project from using it as an open relay and "
            "damaging deliverability for every tenant. Set to 0 to switch test "
            "sends off."
        ),
    ),
    SettingDef(
        key="notifications.test_send_per_hour_tenant",
        level="system", type="int", default=30,
        section="Rate limiting",
        description=(
            "Maximum notification test-sends per TENANT per hour. 0 disables "
            "the tenant ceiling (the per-project one still applies)."
        ),
        validator=_validate_non_negative_int,
        label="Notification test-sends per tenant per hour",
        ui_group=_GRP_RATE, ui_control="number", unit="sends / hour",
        ui_help=(
            "A per-project ceiling alone does not bound the harm: an admin who "
            "can create projects can multiply it. This bounds the tenant."
        ),
    ),
    SettingDef(
        key="notifications.test_send_per_hour_platform",
        level="system", type="int", default=200,
        section="Rate limiting",
        description=(
            "Maximum notification test-sends across the WHOLE platform per "
            "hour. 0 disables the platform ceiling."
        ),
        validator=_validate_non_negative_int,
        label="Notification test-sends per platform per hour",
        ui_group=_GRP_RATE, ui_control="number", unit="sends / hour",
        ui_help=(
            "The damage being bounded -- SMTP sender reputation -- is shared by "
            "every tenant, so the last ceiling has to be platform-wide. Note "
            "that with the default in-memory limiter store these counts are "
            "per replica; point RATE_LIMIT_STORAGE_URI at a shared store to "
            "enforce one ceiling across all of them."
        ),
    ),
    SettingDef(
        key="notifications.test_max_recipients",
        level="system", type="int", default=5,
        section="Rate limiting",
        description="Maximum recipient addresses accepted in one test-send.",
        validator=_validate_positive_int,
        label="Recipients per notification test-send",
        ui_group=_GRP_RATE, ui_control="number", unit="recipients",
    ),
    SettingDef(
        key="notifications.recipient_domain_allowlist",
        level="system", type="str", default="",
        section="Rate limiting",
        description=(
            "Comma-separated email domains that notification test-sends may "
            "target. Empty means any domain is accepted."
        ),
        label="Allowed notification recipient domains",
        ui_group=_GRP_RATE, ui_control="text",
        ui_help=(
            "Leave empty unless you want to confine test alerts to your own "
            "domains (e.g. example.com,corp.example.com). Matching is on the "
            "part after the @, case-insensitive, and includes subdomains."
        ),
    ),

    # Bug-7745: gateway query byte ceiling + rate limit (DoS / exfiltration defence)
    SettingDef(
        key="gateway.query_byte_ceiling",
        level="system", type="int", default=50 * 1024 * 1024,
        section="Gateway security",
        description="Maximum response payload bytes per query on the public gateway path, the most bytes a JDBC catalogue statement may return, and the most the open JDBC portals of one connection may hold together. 0 disables.",
        validator=_validate_non_negative_int,
        label="Query byte ceiling",
        ui_group=_GRP_SECURITY, ui_control="number", unit="bytes",
        ui_help="Hard cap on the response payload size (bytes) for a single query through the gateway. Queries whose response exceeds this ceiling are rejected fail-closed. 0 disables the ceiling.",
        restart_required=True,
    ),
    SettingDef(
        key="gateway.xmla_transport_response_byte_limit",
        level="system", type="int", default=32 * 1024 * 1024,
        section="Gateway security",
        description="Maximum encoded XMLA HTTP response bytes for the downstream transport. Default 32 MiB for the Cloud Run frontend; the smaller of this and the positive query byte ceiling applies.",
        validator=_validate_positive_int,
        label="XMLA transport response limit",
        ui_group=_GRP_SECURITY, ui_control="number", unit="bytes",
        ui_help="Set no higher than the smallest downstream HTTP response limit. The Cloud Run frontend supports 32 MiB for non-streamed responses.",
        restart_required=True,
    ),
    SettingDef(
        key="gateway.query_rate_limit_per_minute",
        level="system", type="int", default=120,
        section="Gateway security",
        description="Per-tenant rate and burst limit for execute and drill-through calls from the gateway to the query router. 0 disables.",
        validator=_validate_non_negative_int,
        label="Gateway query rate limit",
        ui_group=_GRP_RATE, ui_control="number", unit="queries / minute",
        ui_help="Limits execute and drill-through calls to the query router, including those generated by the gateway to answer a client query. The rate and burst allowance apply per gateway replica. Set to 0 to disable this limit. The gateway applies a change after it restarts.",
        restart_required=True,
    ),
    # Bug-8108: JDBC extended-protocol portal row-buffer cap
    SettingDef(
        key="gateway.jdbc_portal_row_buffer_cap",
        level="system", type="int", default=50_000,
        section="Gateway security",
        description="Maximum rows the JDBC extended-protocol portals of one connection buffer together in gateway memory before Describe/Execute pages them out, and the most rows any JDBC catalogue statement may return. 0 disables.",
        validator=_validate_non_negative_int,
        label="JDBC portal row buffer cap",
        ui_group=_GRP_SECURITY, ui_control="number", unit="rows",
        ui_help="Hard cap on the number of rows the JDBC Bind/Describe/Execute portals of one connection hold together in gateway memory, including cursors kept open across a transaction. PortalSuspended only bounds how many rows are sent per Execute call, not how much is buffered before that. A result set that does not fit, including a catalogue (metadata) statement on any protocol path, is rejected fail-closed with SQLSTATE 54000. 0 disables the cap.",
        restart_required=True,
    ),

    SettingDef(
        key="gateway.jdbc_catalogue_statement_timeout_seconds",
        level="system", type="int", default=10,
        section="Gateway timeouts",
        description="Longest time one JDBC catalogue statement (a client's metadata question answered by the gateway itself) may run before it is cancelled with SQLSTATE 57014.",
        validator=_validate_positive_int,
        label="JDBC catalogue statement timeout",
        ui_group=_GRP_NETWORK, ui_control="number", unit="seconds",
        ui_help="Bounds each metadata statement a SQL client sends, such as a table or column listing, so one slow statement cannot hold the gateway. Such statements normally finish in milliseconds. The gateway applies a change after it restarts.",
        surfaced=False,
        restart_required=True,
    ),

    # Bootstrap (read-only display, sourced from .env)
    SettingDef(
        key="meta.bootstrap_env_view",
        level="system", type="dict", default={},
        section="Bootstrap (read-only)",
        env_var="(see .env)",
        description="Read-only mirror of bootstrap env vars, populated at request time.",
        sensitive_display=True,
        label="Bootstrap .env mirror",
        ui_group=_GRP_BOOTSTRAP, ui_control="dict",
    ),

    # -----------------------------------------------------------------
    # LEGACY / OPERATIONAL — kept in the registry so existing call sites
    # continue to resolve, but ``surfaced=False`` keeps them out of the
    # primary System Configuration UI per the 2026-04 restructure.
    #
    #   - xmla.*              → editing UI lives in the model toolbox
    #                           (Endpoints tool); the global default is
    #                           still consumed by the gateway.
    #   - llm.provider_endpoints / llm.anthropic_api_version /
    #     llm.model_name_suggestions → folded into per-row
    #     LLMProviderConfig (project level); kept here as fallback for
    #     legacy call sites that haven't migrated yet.
    #   - source_db.* / agg_target.* / spark.thrift_*
    #     → connection definition lives on per-project ProjectConnection
    #     rows; these system defaults still fill blank fields when a
    #     connection record omits them.
    #   - pocket.* and predictive.* operational defaults retained here
    #     so call sites that read them at system level still work; the
    #     model-level rows with the same key strings take precedence
    #     when set, via resolver fallback.
    # -----------------------------------------------------------------
    SettingDef(
        key="xmla.session_ttl_seconds",
        level="system", type="int", default=10800,
        section="XMLA (legacy)", restart_required=True,
        description="XMLA session TTL (default 3 hours).",
        validator=_validate_positive_int,
        surfaced=False,
    ),
    SettingDef(
        key="xmla.session_store_path",
        level="system", type="str", default="/tmp/xmla_sessions.json",
        section="XMLA (legacy)", restart_required=True,
        description="Filesystem path for the XMLA session cache file.",
        surfaced=False,
    ),
    SettingDef(
        key="xmla.metadata_created_at",
        level="system", type="iso_datetime", default="2026-01-01T00:00:00",
        section="XMLA (legacy)",
        description="Static creation timestamp emitted in XMLA metadata responses.",
        validator=_validate_iso_datetime,
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="xmla.metadata_modified_at",
        level="system", type="iso_datetime", default="2026-03-30T00:00:00",
        section="XMLA (legacy)",
        description="Static modification timestamp emitted in XMLA metadata responses.",
        validator=_validate_iso_datetime,
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="xmla.datasource_url_fallback",
        level="system", type="str",
        default="",
        section="XMLA (legacy)", restart_required=True,
        description="Fallback datasource URL when the request has no host. Empty uses the public XMLA endpoint.",
        validator=_validate_optional_url,
        surfaced=False,
    ),
    SettingDef(
        key="xmla.windows_auth.enabled",
        level="system", type="bool", default=False,
        section="Authentication",
        description=(
            "Offer Windows sign-in (Negotiate and NTLM) on the XMLA endpoint "
            "next to Basic, for Power BI Desktop's Analysis Services connection."
        ),
        label="XMLA Windows sign-in",
        ui_group=_GRP_SECURITY, ui_control="switch",
        ui_help=(
            "When on, the XMLA endpoint also offers Windows sign-in. Kerberos "
            "needs the gateway's service principal keytab (KRB5_KTNAME) and LDAP; "
            "the token fallback is switched on per tenant. Excel and other "
            "clients with a user name and password keep using Basic."
        ),
        restart_required=True,
    ),
    SettingDef(
        key="llm.provider_endpoints",
        level="system", type="dict",
        default={
            "openai": "https://api.openai.com/v1",
            "anthropic": "https://api.anthropic.com",
            "deepseek": "https://api.deepseek.com/v1",
            "glm": "https://api.z.ai/api/paas/v4",
            "ollama": "http://localhost:11434/v1",
        },
        section="LLM (legacy)",
        description="Per-provider base-URL fallback. Per-project LLMProviderConfig rows override.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="llm.anthropic_api_version",
        level="system", type="str", default="2023-06-01",
        section="LLM (legacy)",
        description="Default 'anthropic-version' header. Per-row LLMProviderConfig.config may override.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="llm.anthropic_thinking_budget",
        level="system", type="int", default=4000,
        section="LLM (legacy)",
        description=(
            "Default Anthropic extended-thinking budget in tokens (R6/F15), "
            "used only for models that still take budget_tokens (Claude "
            "Haiku 4.5, Sonnet/Opus 4.5 and older); newer models use adaptive "
            "thinking and the per-row 'effort' config key instead. Independent "
            "of max_tokens so lowering the output cap never degrades planner "
            "reasoning. Per-row LLMProviderConfig.config may override via "
            "'thinking_budget'. Clamped below max_tokens only to satisfy the "
            "API's budget_tokens < max_tokens constraint."
        ),
        validator=_validate_positive_int,
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="llm.prompt_cache_enabled",
        level="system", type="bool", default=True,
        section="LLM", restart_required=True,
        description=(
            "R1 (F1) — master switch for Anthropic prompt-cache breakpoints on "
            "the stable planner/judge system prefix. The cache marker never "
            "changes the rendered prompt text (byte-identical with or without "
            "it), so this is a cost/latency lever, not a correctness one. "
            "Default ON. Turn OFF as an operator safety valve if a misplaced "
            "breakpoint is billing at full price; queries behave identically "
            "either way. Surfaced so the valve is flippable through the system "
            "settings API without a deploy (the write API rejects non-surfaced "
            "keys); consuming services read it from their startup snapshot, so "
            "a flip takes effect on the next agent-service restart "
            "(restart_required). No System Configuration UI tab renders the "
            "'LLM' group yet — flip via the settings API (see the "
            "configuration reference)."
        ),
        label="LLM prompt caching",
        ui_group="LLM", ui_control="switch",
        ui_help=(
            "When on, the stable part of the AI agent's prompt is served from "
            "the provider's cache on repeat calls, cutting cost and latency. "
            "Answers are identical either way. Turn off only as a safety "
            "valve if provider billing looks wrong. Takes effect after the "
            "agent service restarts."
        ),
    ),
    SettingDef(
        key="llm.model_name_suggestions",
        level="system", type="dict",
        default={
            "openai": ["gpt-4o"],
            "google": ["gemini-1.5-pro"],
            "anthropic": ["claude-opus-5"],
            "deepseek": ["deepseek-flash", "deepseek-v4-pro"],
            "glm": ["glm-4.5-flash", "glm-4.5", "glm-5-turbo", "glm-5.1"],
            "ollama": ["llama3"],
        },
        section="LLM (legacy)",
        description="Default model-name suggestions used when a user adds a provider.",
        surfaced=False,
    ),
    SettingDef(
        key="pocket.enabled",
        level="system", type="bool", default=True,
        section="Pocket tables (legacy)",
        description="Master pocket-table flag. Model rows override via 'pocket.model_enabled'.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="pocket.auto_create_enabled",
        level="system", type="bool", default=False,
        section="Pocket tables (legacy)",
        description="Allow optimizer auto-create at the system fallback. Per-model row overrides.",
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="pocket.max_rows",
        level="system", type="int", default=5_000,
        section="Pocket tables (legacy)",
        description="System fallback for the max-row pocket threshold. Per-model row overrides.",
        validator=_validate_positive_int,
        surfaced=False,
    ),
    SettingDef(
        key="pocket.min_served_hits_24h",
        level="system", type="int", default=3,
        section="Pocket tables",
        description="Minimum pocket-served queries in 24 hours that protect an expired pocket from eviction.",
        validator=_validate_positive_int,
        surfaced=False,
    ),
    SettingDef(
        key="pocket.min_demand",
        level="system", type="int", default=3,
        section="Pocket tables (legacy)",
        description="System fallback for minimum source-query demand within the optimizer window. Per-model row overrides.",
        validator=_validate_positive_int,
        surfaced=False,
    ),
    SettingDef(
        key="pocket.max_ndv_ratio",
        level="system", type="float", default=0.20,
        section="Pocket tables (legacy)",
        description="System fallback for the max distinct-value ratio. Per-model row overrides.",
        validator=_validate_ratio,
        surfaced=False,
    ),
    SettingDef(
        key="pocket.ttl_days",
        level="system", type="int", default=14,
        section="Pocket tables (legacy)",
        description="System fallback for the unused-pocket TTL. Per-model row overrides.",
        validator=_validate_positive_int,
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="pocket.refresh_every_hours",
        level="system", type="int", default=6,
        section="Pocket tables (legacy)",
        description="Default schedule-based pocket refresh interval. Aggregates use their refresh schedule (default 'aggregate.default_cron') instead.",
        validator=_validate_positive_int,
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="pocket.serve_overdue_grace_hours",
        level="system", type="int", default=6,
        section="Pocket tables",
        description=(
            "Hours after the first missed refresh before a pocket is reported as overdue. "
            "Set 0 to report it as soon as a scheduled refresh is missed. "
            "Serving eligibility follows the stored result and the requested freshness."
        ),
        validator=_validate_non_negative_int,
        surfaced=True,
        restart_required=True,
    ),
    SettingDef(
        key="aggregate.serve_overdue_grace_hours",
        level="system", type="int", default=6,
        section="Aggregates",
        description=(
            "Hours after the first missed refresh before an aggregate is reported as overdue. "
            "Set 0 to report it as soon as a scheduled refresh is missed. "
            "Serving eligibility follows the stored result and the requested freshness."
        ),
        validator=_validate_non_negative_int,
        surfaced=True,
        restart_required=True,
    ),
    SettingDef(
        key="pocket.invalidating_recovery_hours",
        level="system", type="int", default=6,
        section="Pocket tables (legacy)",
        description="F-005-10: a crash/timeout mid-refresh strands a pocket in 'invalidating' (the matcher excludes it and the sweep skipped it). The refresh sweep re-picks an 'invalidating' pocket once it has been stuck longer than this many hours, so it recovers on the next scheduled run instead of needing a manual 'Refresh now'.",
        validator=_validate_positive_int,
        surfaced=False,
        restart_required=True,
    ),
    SettingDef(
        key="pocket.allowed_refresh_policies",
        level="system", type="list[str]",
        default=["schedule", "manual", "event"],
        section="Pocket tables (legacy)",
        description="Allowed pocket refresh policies. 'schedule' = cron sweep; 'manual' = Refresh now; 'event' = re-materialise when the source schema for the model drifts (F-005-21, detected by the scheduler drift sweep). Aggregates use the model-level 'aggregate.allowed_refresh_policies' key.",
        validator=_validate_refresh_policy_list,
        surfaced=False,
    ),
    SettingDef(
        key="named_query.analytics_sustained_fallback_count",
        level="system", type="int", default=3,
        section="Named queries",
        description=(
            "Minimum number of attributed live-fallback observations in the "
            "analytics window before a costly fallback pattern is considered "
            "sustained. The recommendation remains to repair, refresh, or "
            "adjust Named Query materialisation; it never builds an aggregate "
            "copy."
        ),
        validator=_validate_positive_int,
        label="Named Query sustained fallback count",
        ui_group=_GRP_LIMITS, ui_control="number", unit="fallbacks",
        ui_help=(
            "How many attributed live fallbacks are required before health "
            "analytics recommends repairing or refreshing the Named Query."
        ),
        surfaced=True,
    ),
    SettingDef(
        key="named_query.max_rows",
        level="system", type="int", default=100_000,
        section="Limits",
        description=(
            "Maximum rows a materialised Named Query result table may hold. "
            "Enforced at refresh against the ACTUAL materialised cardinality: "
            "an oversized result is dropped and the artifact marked failed "
            "(ROW_CAP_EXCEEDED) — reject, never truncate. A per-Named-Query "
            "``row_cap`` override applies when present."
        ),
        validator=_validate_positive_int,
        label="Named Query max rows",
        ui_group=_GRP_LIMITS, ui_control="number", unit="rows",
        ui_help="A materialised Named Query that exceeds this row count is dropped and marked failed instead of being served.",
        surfaced=True,
    ),
    SettingDef(
        key="named_query.max_columns",
        level="system", type="int", default=200,
        section="Limits",
        description=(
            "Maximum output columns a Named Query definition may project. "
            "Enforced at create/validate time against the bound select list — "
            "reject, never truncate. A per-Named-Query ``column_cap`` override "
            "applies when present."
        ),
        validator=_validate_positive_int,
        label="Named Query max columns",
        ui_group=_GRP_LIMITS, ui_control="number", unit="columns",
        ui_help="A Named Query definition whose projection exceeds this width is rejected at authoring time.",
        surfaced=True,
    ),
    SettingDef(
        key="named_query.serve_overdue_grace_hours",
        level="system", type="int", default=6,
        section="Named queries",
        description=(
            "Hours after the first missed refresh before a materialised Named Query is reported as overdue. "
            "Set 0 to report it as soon as a scheduled refresh is missed. "
            "Serving eligibility follows the stored result and the requested freshness."
        ),
        validator=_validate_non_negative_int,
        label="Named Query overdue grace",
        ui_group=_GRP_LIMITS, ui_control="number", unit="hours",
        ui_help="Hours after the first missed refresh before a materialised Named Query is reported as overdue.",
        surfaced=True,
        restart_required=True,
    ),
    SettingDef(
        key="named_query.invalidating_recovery_hours",
        level="system", type="int", default=6,
        section="Named queries",
        description=(
            "Stuck-refresh recovery: a crash/timeout mid-materialisation "
            "strands a Named Query artifact in 'invalidating' (never served, "
            "and skipped by refreshes). A manual refresh re-picks an "
            "'invalidating' artifact once it has been stuck longer than this "
            "many hours, so it recovers without operator intervention."
        ),
        validator=_validate_positive_int,
        label="Named Query invalidating recovery",
        ui_group=_GRP_LIMITS, ui_control="number", unit="hours",
        ui_help="How long an 'invalidating' Named Query is left alone before a new manual refresh is allowed to re-pick it.",
        surfaced=True,
        restart_required=True,
    ),
    SettingDef(
        key="quantile_routing.proof_mode",
        level="system", type="str", default="off",
        section="Quantile routing",
        description="System switch for stored quantile coverage. Both this switch and "
                    "quantile_routing.model_proof_mode must be `enforce`. The stricter "
                    "setting wins. If either is `off` or the reserved `shadow`, explicit "
                    "ordered-set percentile queries use the source and eligible `MEDIAN` "
                    "queries can read the stored median without coverage.",
        validator=_validate_quantile_proof_mode,
        surfaced=False,
        restart_required=True,
    ),


    SettingDef(
        key="predictive.evaluation_window_days",
        level="system", type="int", default=7,
        section="Predictive (legacy)", restart_required=True,
        description="System fallback for the predictive feedback evaluation window. Per-model row overrides.",
        validator=_validate_positive_int,
        surfaced=False,
    ),
    SettingDef(
        key="predictive.validation_min_hits",
        level="system", type="int", default=3,
        section="Predictive (legacy)", restart_required=True,
        description="System fallback for the predictive validation hit threshold. Per-model row overrides.",
        validator=_validate_positive_int,
        surfaced=False,
    ),
    SettingDef(
        key="source_db.fallback_host",
        level="system", type="str", default="localhost",
        section="Source database (legacy)",
        description="Internal storage host fallback; never used by external source connections.",
        surfaced=False,
    ),
    SettingDef(
        key="source_db.fallback_port",
        level="system", type="int", default=5432,
        section="Source database (legacy)",
        description="Internal storage port fallback; never used by external source connections.",
        validator=_validate_positive_int,
        surfaced=False,
    ),
    SettingDef(
        key="source_db.fallback_database",
        level="system", type="str", default="postgres",
        section="Source database (legacy)",
        description="Internal storage database fallback; never used by external source connections.",
        surfaced=False,
    ),
    SettingDef(
        key="agg_target.default_schema",
        level="system", type="str", default="aggregates",
        section="Aggregate target (legacy)",
        description="Default schema where aggregate tables are created when a target does not specify one.",
        surfaced=False,
    ),
    SettingDef(
        key="agg_target.default_dataset",
        level="system", type="str", default="default",
        section="Aggregate target (legacy)",
        description="Default BigQuery dataset for aggregate output.",
        surfaced=False,
    ),
    SettingDef(
        key="agg_target.default_database",
        level="system", type="str", default="public",
        section="Aggregate target (legacy)",
        description="Default database for aggregate output.",
        surfaced=False,
    ),
    SettingDef(
        key="spark.thrift_port",
        level="system", type="int", default=10000,
        section="Spark Thrift (legacy)",
        description="Default Spark Thrift server port when a connection record omits one.",
        validator=_validate_positive_int,
        surfaced=False,
    ),
    SettingDef(
        key="spark.thrift_database",
        level="system", type="str", default="default",
        section="Spark Thrift (legacy)",
        description="Default Spark Thrift database when a connection record omits one.",
        surfaced=False,
    ),
    SettingDef(
        key="spark.thrift_auth_mode",
        level="system", type="str", default="NOSASL",
        section="Spark Thrift (legacy)",
        description="Default Spark Thrift auth mode (NOSASL, NONE, KERBEROS).",
        surfaced=False,
    ),
]


# ---------------------------------------------------------------------------
# TENANT — tenant-wide policies and presentation defaults.
# Connections and LLM configurations live at PROJECT level. Conversation
# retention is project-only (no tenant fallback); the policies below apply to
# all projects/models in a tenant and therefore have no narrower home.
# ---------------------------------------------------------------------------

_GRP_AUDIT = "Audit logging"
_GRP_BRANDING = "Branding"
_GRP_CALENDAR = "Calendars"


def _validate_audit_level(value: Any) -> None:
    allowed = {"off", "critical", "warn", "info"}
    if value not in allowed:
        raise ValueError(f"audit log level must be one of {sorted(allowed)}, got {value!r}")


def _validate_retention_days(value: Any) -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"retention days must be an integer, got {value!r}")
    if value < 0:
        raise ValueError(f"retention days must be >= 0 (0 = indefinite), got {value!r}")
    if value != 0 and value < 30:
        raise ValueError(f"minimum retention is 30 days (got {value!r}), or 0 for indefinite")


def _validate_version_retention_count(value: Any) -> None:
    # F-013-17: 0 means keep all (default — behaviour unchanged until an admin
    # opts in). A non-zero value must keep at least 2 so the deployed version
    # and the newest save can never both be pruned away.
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"version retention count must be an integer, got {value!r}")
    if value < 0:
        raise ValueError(f"version retention count must be >= 0 (0 = keep all), got {value!r}")
    if value != 0 and value < 2:
        raise ValueError(
            f"minimum version retention is 2 (got {value!r}), or 0 to keep all versions"
        )


_TENANT_SETTINGS: list[SettingDef] = [
    SettingDef(
        key="calendar.fiscal_year_label_format",
        level="tenant", type="dict", default={"format": DEFAULT_FISCAL_YEAR_LABEL_FORMAT},
        section="Calendars",
        description=(
            "Caption format for fiscal and NRF retail year members. The numeric "
            "year key remains unchanged; January-start and ISO calendars always "
            "use the plain integer caption."
        ),
        validator=validate_fiscal_year_label_format,
        label="Fiscal year label format",
        ui_group=_GRP_CALENDAR, ui_control="dict",
        ui_choices=[{"format": token} for token in FISCAL_YEAR_LABEL_FORMATS],
        ui_help=(
            "Choose start_year (default), span_short (2025-26), span_long "
            "(2025-2026), span_fy (FY25-26), or end_year (FY2026). Rebuild "
            "existing calendars before the caption column is available."
        ),
    ),
    # The default "split" distinguishes a narrower buildable population
    # from an unprovable model. "legacy" keeps join_population_mismatch.
    # A STRING TOKEN, not a bool, and tenant-level, not system-level. Both are
    # deliberate and both were defects in the original implementation:
    #   * system-level could not be resolved at all from the query-router,
    #     which holds only a tenant session (``get_setting`` skips the system
    #     branch unless a system session is supplied, so the flag was
    #     permanently stuck at its default in production);
    #   * a bool goes through ``coerce`` -> ``bool(value)``, so ANY non-null
    #     stored value flips it on. A token compared against an exact literal
    #     fails safe on anything it does not recognise — the same pattern
    #     ``quantile_routing.proof_mode`` uses for the same reason.
    SettingDef(
        key="query.population_mismatch_reason_mode",
        level="tenant", type="str", default="split",
        section="Aggregates",
        description=(
            "Miss-reason vocabulary for aggregate row-population refusals: "
            "'legacy' (one join_population_mismatch code) or 'split' "
            "(buildable vs terminal sub-codes)."
        ),
        label="Population mismatch reason mode",
        ui_group=_GRP_AGG, ui_control="select",
        ui_choices=["legacy", "split"],
        validator=_validate_population_reason_mode,
        ui_help=(
            "When 'split' (default), the router emits "
            "population_plan_mismatch (a narrower aggregate could fix it) or "
            "population_unprovable_model (no aggregate can serve — a cyclic join "
            "component or unresolvable anchor). Any unrecognised value is treated "
            "as 'legacy'. 'legacy' logs one join_population_mismatch for every "
            "population refusal."
        ),
        surfaced=False,
    ),
    SettingDef(
        key="audit.log_level",
        level="tenant", type="str", default="info",
        section="Audit logging",
        description="Controls which actions are recorded in the audit log.",
        validator=_validate_audit_level,
        label="Audit log level",
        ui_group=_GRP_AUDIT, ui_control="select",
        ui_choices=["off", "critical", "warn", "info"],
        ui_help=(
            "off = optional events disabled; required audit events still appear. "
            "critical = auth failures, security changes, destructive "
            "actions only; warn = adds deploy/undeploy, user changes, settings changes; "
            "info = all CRUD, query execution, connection changes."
        ),
    ),
    SettingDef(
        key="audit.retention_days",
        level="tenant", type="int", default=365,
        section="Audit logging",
        description="How many days to keep audit events before automatic purge. 0 disables purging (keep indefinitely).",
        validator=_validate_retention_days,
        label="Audit retention",
        ui_group=_GRP_AUDIT, ui_control="number", unit="days",
        ui_help="Minimum 30 days, or 0 for indefinite retention. Default is 365 days.",
    ),
    SettingDef(
        key="query_log.retention_days",
        level="tenant", type="int", default=90,
        section="Audit logging",
        description="How many days to keep query logs before automatic purge. 0 disables purging (keep indefinitely).",
        validator=_validate_retention_days,
        label="Query log retention",
        ui_group=_GRP_AUDIT, ui_control="number", unit="days",
        ui_help="Minimum 30 days, or 0 for indefinite retention. Default is 90 days.",
    ),
    SettingDef(
        # F-013-17: bound unbounded version growth. Every Save copies the
        # whole v2 snapshot (glossary, source stats, lifecycle events) into a
        # new JSONB row, so a model edited heavily for months accumulates
        # hundreds of heavyweight rows. This caps how many versions to keep
        # per model. Default 0 = keep all, so existing tenants are unaffected
        # until an admin opts in. When set, the newest N versions plus the
        # currently-deployed version are always retained; older versions are
        # pruned on the next Save.
        key="versions.retention_count",
        level="tenant", type="int", default=0,
        section="Model versions",
        description="How many saved versions to keep per model (0 = keep all).",
        validator=_validate_version_retention_count,
        label="Version retention count",
        ui_group=_GRP_VERSIONS, ui_control="number", unit="versions",
        ui_help=(
            "0 = keep every saved version (default). A value of N keeps the "
            "newest N versions per model plus the currently-deployed version; "
            "older ones are pruned automatically when you Save. Minimum 2."
        ),
    ),

    # Branding
    SettingDef(
        key="branding.logo_url",
        level="tenant", type="str", default="",
        section="Branding",
        description="URL for the tenant logo displayed in the navigation bar.",
        validator=_validate_optional_url,
        label="Logo URL",
        ui_group=_GRP_BRANDING, ui_control="url",
        ui_help="Full URL to the tenant logo image (PNG/SVG recommended).",
    ),
    SettingDef(
        key="branding.primary_color",
        level="tenant", type="str", default="#006C35",
        section="Branding",
        description="Primary theme colour (hex).",
        label="Primary colour", validator=validate_branding_color,
        ui_group=_GRP_BRANDING, ui_control="text",
        ui_help="Hex colour code for buttons, links, and active states.",
    ),
    SettingDef(
        key="branding.secondary_color",
        level="tenant", type="str", default="#D4AF37",
        section="Branding",
        description="Secondary theme colour (hex).",
        label="Secondary colour", validator=validate_branding_color,
        ui_group=_GRP_BRANDING, ui_control="text",
        ui_help="Hex colour code for accents and highlights.",
    ),
    SettingDef(
        key="branding.font_family",
        level="tenant", type="str", default="Inter, sans-serif",
        section="Branding",
        description="CSS font-family for UI text.",
        label="Font family",
        ui_group=_GRP_BRANDING, ui_control="text",
        ui_help="CSS font-family value (e.g. 'Inter, sans-serif').",
    ),
    SettingDef(
        key="branding.app_title",
        level="tenant", type="str", default="Tessallite",
        section="Branding",
        description="Application title displayed in the browser tab and header.",
        label="Application title",
        ui_group=_GRP_BRANDING, ui_control="text",
        ui_help="Name shown in the navigation bar and browser tab title.",
    ),
    SettingDef(
        key="xmla.windows_auth.delegating_accounts",
        level="tenant", type="list[str]", default=[],
        section="Authentication",
        description=(
            "Windows principals (user@REALM) allowed to send EffectiveUserName "
            "on the XMLA endpoint, such as the on-premises data gateway's "
            "service account."
        ),
        label="XMLA delegating accounts",
        ui_group=_GRP_SECURITY, ui_control="text",
        ui_help=(
            "Comma-separated Kerberos principals. A query that names another "
            "user in EffectiveUserName runs as that user only when it is signed "
            "in as one of these accounts; from any other account it is refused."
        ),
    ),
    SettingDef(
        key="xmla.windows_auth.ntlm_token_fallback",
        level="tenant", type="bool", default=False,
        section="Authentication",
        description=(
            "Accept NTLM sign-in on the XMLA endpoint with the user's e-mail and "
            "a personal access token, for machines outside the Windows domain."
        ),
        label="XMLA NTLM sign-in with access tokens",
        ui_group=_GRP_SECURITY, ui_control="switch",
        ui_help=(
            "When on, access tokens created from now on also work for NTLM "
            "sign-in (Power BI Desktop, alternate credentials: e-mail as user "
            "name, token as password). Tokens created while it was off do not."
        ),
    ),
    SettingDef(
        key="xmla.windows_auth.ntlm_password_sign_in",
        level="tenant", type="bool", default=False,
        section="Authentication",
        description=(
            "Accept NTLM sign-in on the XMLA endpoint with the e-mail and "
            "password of a local account, for DAX Studio, Tabular Editor and "
            "Power BI Desktop outside the Windows domain."
        ),
        label="XMLA NTLM sign-in with passwords",
        ui_group=_GRP_SECURITY, ui_control="switch",
        ui_help=(
            "When on, a local account's password works for NTLM sign-in after "
            "the user's next password sign-in or password change. Turning it "
            "off deletes the stored NTLM password hashes."
        ),
    ),
]


# ---------------------------------------------------------------------------
# PROJECT — mostly empty. Per-project agent fields live on
# ProjectAgentConfig (edited via the drawer's bespoke agent tabs); per-project
# connections and LLM bundles live on ProjectConnection and LLMProviderConfig
# (edited via the Connections and LLM Configurations tabs). Only project-level
# *primitive* settings without a dedicated table behind them live here.
# ---------------------------------------------------------------------------

# Regional settings (owner, 2026-10-02): currency, time zone and country form
# one group. Each is set per model; a model with no value takes its project's
# value, and a project with no value takes the built-in default. The same key
# lives at project level (with the built-in default) and model level (default
# None = inherit), so the resolver walks model -> project -> default.
_REGIONAL_SETTINGS: tuple[tuple[str, str, Callable[[Any], None], str, str], ...] = (
    (
        "locale.currency", DEFAULT_CURRENCY, _validate_currency, "Currency",
        "ISO 4217 code (USD, EUR, GBP, ...) of the amounts in the model. "
        "Money values show this currency's symbol in the web app and in Excel.",
    ),
    (
        "locale.timezone", DEFAULT_TIMEZONE, _validate_timezone, "Time zone",
        "IANA time zone (GMT, Europe/London, America/New_York, ...) of the model.",
    ),
    (
        "locale.country", DEFAULT_COUNTRY, _validate_country, "Country",
        "ISO 3166-1 two-letter code (US, GB, DE, ...) of the model's local country. "
        "Descriptive only: it records the country and changes no query, date or number.",
    ),
)


def _regional_setting(
    key: str, default: str, validator: Callable[[Any], None], label: str,
    help_text: str, level: Level,
) -> SettingDef:
    if level == "project":
        return SettingDef(
            key=key, level="project", type="str", default=default,
            section="Regional settings",
            description=(
                f"Project default for each model's {label.lower()}. {help_text} "
                f"A model with its own value uses that instead. Built-in default: {default}."
            ),
            validator=validator,
            label=f"Default {label.lower()}",
            ui_group=_GRP_REGIONAL, ui_control="text",
            ui_help=f"{help_text} Models without their own value use this. Blank = {default}.",
        )
    return SettingDef(
        key=key, level="model", type="str", default=None,
        section="Regional settings",
        description=(
            f"The model's {label.lower()}. {help_text} Leave unset to use the "
            f"project default (built-in default: {default})."
        ),
        validator=lambda v, _check=validator: None if v is None else _check(v),
        label=label,
        ui_group=_GRP_REGIONAL, ui_control="text",
        ui_help=f"{help_text} Blank = the project default.",
    )


_PROJECT_SETTINGS: list[SettingDef] = [
    *(
        SettingDef(
            key=f"metadata.authority.{prop}",
            level="project", type="str", default="tessallite",
            section=_GRP_METADATA_AUTHORITY,
            description=(
                f"The system that owns each object's {prop}. When a catalog owns it, "
                "Tessallite stops pushing it to that catalog and shows the value read "
                "back from the catalog."
            ),
            validator=_validate_metadata_authority,
            label=f"{prop.capitalize()} authority",
            ui_group=_GRP_METADATA_AUTHORITY, ui_control="select",
            ui_choices=list(METADATA_AUTHORITIES),
        )
        for prop in METADATA_AUTHORITY_PROPERTIES
    ),
    *(_regional_setting(*r, level="project") for r in _REGIONAL_SETTINGS),
    # Placeholder — kept as a list for symmetry with the other levels.
    # Will be populated again only if a new project-level *primitive* setting
    # appears that doesn't have a dedicated table behind it.
    SettingDef(
        key="agent.__placeholder__",
        level="project", type="str", default="",
        section="(internal)",
        description="Internal placeholder; not surfaced.",
        surfaced=False,
        label="(placeholder)",
    ),
    SettingDef(
        key="agent.judge_context_mode",
        level="project", type="str", default="distilled",
        section="Agent judge",
        description=(
            "R2 (F2) — PER-PROJECT escape hatch for the judge evidence pack "
            "(spec section 7). 'distilled' (default) sends the judge a "
            "distilled evidence pack that keeps ALL evidential context (model "
            "layer, glossary/alias, retrieved grounding cards, plan, rows, "
            "rubric, history) but strips non-evidential planner boilerplate "
            "(TASK examples, OUTPUT FORMAT schemas, expression rules). 'full' "
            "reverts THIS project's judge to receiving the entire planner "
            "system prompt verbatim — a deploy-free revert if a judge-quality "
            "regression is observed in the project's judge-block-rate KPI. "
            "Distillation never judges on LESS: on any assembly failure it "
            "falls back to full."
        ),
        validator=_validate_judge_context_mode,
        surfaced=False,
    ),
]


# ---------------------------------------------------------------------------
# MODEL — Settings tabs (Aggregates · AI Optimizer · Pocket · Predictive ·
# Limits · Regional). Endpoints (XMLA, Spark Thrift) and Source/Target
# pickers live in the model toolbox, NOT in Settings.
# ---------------------------------------------------------------------------

_MODEL_SETTINGS: list[SettingDef] = [
    # Aggregates (3)
    SettingDef(
        key="aggregate.default_cron",
        level="model", type="cron", default="0 2 * * *",
        section="Aggregates",
        description="Default cron used when a new aggregate on this model is created without a schedule.",
        validator=_validate_refresh_cron,
        label="Default aggregate schedule",
        ui_group=_GRP_AGG, ui_control="cron",
        ui_help="Schedule picked for new aggregates on this model when you don't pick one.",
    ),
    SettingDef(
        key="aggregate.batch_insert_size",
        level="model", type="int", default=20_000,
        section="Aggregates",
        description="Number of rows per INSERT batch during cross-database aggregate materialization.",
        validator=_validate_positive_int,
        label="Cross-database batch insert size",
        ui_group=_GRP_AGG, ui_control="number", unit="rows",
        ui_help=(
            "When source and target databases differ, rows are transferred in batches "
            "of this size. Larger values are faster but use more memory."
        ),
    ),

    # Idle retirement (4)
    SettingDef(
        key="scheduler.idle_retire_days",
        level="model", type="int", default=400,
        section="Aggregates",
        description=(
            "Days without a valid query hit before an unprotected aggregate is "
            "retired; only aggregates at least this old are considered. Use is read "
            "from the query log, so use older than query_log.retention_days is not "
            "seen; an aggregate retired while its queries still run is proposed "
            "again from their misses. 0 = disabled."
        ),
        validator=_validate_non_negative_int,
        label="Idle retirement window",
        ui_group=_GRP_AGG, ui_control="number", unit="days",
        ui_help=(
            "Unprotected aggregates that no query valid for the deployed model used in "
            "this many days are retired automatically. Protected aggregates, which "
            "include the ones you create by hand, are never retired this way; remove "
            "the protection on an aggregate's card to include it. Use is read from the "
            "query log, so use older than Query log retention is not seen: an aggregate "
            "retired while its queries still run is built again when they miss it. Set "
            "to 0 to disable."
        ),
    ),
    SettingDef(
        key="scheduler.retired_purge_days",
        level="model", type="int", default=0,
        section="Aggregates",
        description=(
            "Minimum retirement age for an additional table cleanup pass. "
            "0 disables the additional pass."
        ),
        validator=_validate_non_negative_int,
        label="Additional retired-table cleanup age",
        ui_group=_GRP_AGG, ui_control="number", unit="days",
        ui_help=(
            "Tessallite drops summary tables at retirement and retries failed drops "
            "on each sweep. This setting controls an additional cleanup pass for "
            "tables retired for at least this many days. Set to 0 to disable that pass."
        ),
    ),
    SettingDef(
        key="scheduler.retired_definition_retention_days",
        level="model", type="int", default=30,
        section="Aggregates",
        description=(
            "Days a retired aggregate definition is kept before the daily "
            "sweep deletes it, once its physical table has been dropped. "
            "0 = keep forever."
        ),
        validator=_validate_non_negative_int,
        label="Retired definition retention",
        ui_group=_GRP_AGG, ui_control="number", unit="days",
        ui_help=(
            "Retired aggregates keep their definition, columns and refresh "
            "history for this many days so you can see what was built and why "
            "it was retired. After that the daily sweep deletes them, but only "
            "once the physical table has been dropped. Query history keeps the "
            "fact that a query was served by an aggregate. Set to 0 to keep "
            "retired definitions indefinitely."
        ),
    ),

    # AI optimizer (5)
    SettingDef(
        key="ai_scheduler.cron",
        level="model", type="cron", default="0 5 * * *",
        section="AI optimizer",
        description="Cron at which the AI optimizer is invoked for this model.",
        validator=_validate_cron,
        label="AI optimizer schedule",
        ui_group=_GRP_AI_SCHED, ui_control="cron",
        ui_help="When the AI optimizer should evaluate this model.",
    ),
    SettingDef(
        key="ai_scheduler.lookback_hours",
        level="model", type="int", default=168,
        section="AI optimizer",
        description="Hours of telemetry history considered by the optimizer.",
        validator=_validate_positive_int,
        label="Telemetry lookback window",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="hours",
        ui_help="How far back the optimizer looks when analysing query telemetry.",
    ),
    SettingDef(
        key="ai_scheduler.max_creates_per_run",
        level="model", type="int", default=3,
        section="AI optimizer",
        description="Maximum aggregates the optimizer may create per run.",
        validator=_validate_positive_int,
        label="Max creations per run",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="aggregates",
        ui_help="Ceiling on aggregates the optimizer may create in a single run.",
    ),
    SettingDef(
        key="ai_scheduler.confidence_threshold",
        level="model", type="float", default=0.5,
        section="AI optimizer",
        description="Minimum confidence below which a recommendation is dropped.",
        validator=_validate_ratio,
        label="Minimum confidence threshold",
        ui_group=_GRP_AI_SCHED, ui_control="slider", unit="ratio (0-1)",
        ui_help="Optimizer recommendations below this confidence are ignored.",
    ),
    SettingDef(
        key="ai_scheduler.auto_create_cap_per_sweep",
        level="model", type="int", default=1,
        section="AI optimizer",
        description="Hard cap on aggregates auto-created per optimizer run.",
        validator=_validate_positive_int,
        label="Auto-create cap per run",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="aggregates",
    ),
    SettingDef(
        key="ai_scheduler.prompt_excluded_measures",
        level="model", type="list[str]", default=[],
        section="AI optimizer",
        description=(
            "Measure names hidden from the AI optimiser prompt (e.g. ordinal "
            "helper measures like sort_order or week_no that are not worth "
            "materialising). Empty by default."
        ),
        label="Measures excluded from AI prompt",
        ui_group=_GRP_AI_SCHED, ui_control="text", unit="names",
        ui_help=(
            "Comma- or JSON-list of measure names the AI optimiser should "
            "ignore when recommending aggregates."
        ),
    ),
    SettingDef(
        key="ai_scheduler.daily_token_budget",
        level="model", type="int", default=0,
        section="AI optimizer",
        description=(
            "Ceiling on LLM tokens the AI optimiser may spend on this model per "
            "UTC day. Admission reserves the prompt plus the provider "
            "configuration's maximum output (only the prompt when no output "
            "limit is set, the default); completed runs record actual "
            "input+output tokens for audit. A run whose reservation would "
            "exceed it stops BEFORE the provider call. 0 means no limit. "
            "Separate from the conversational agent's budget: an advisor loop "
            "must not be able to consume the chat allowance, or vice versa."
        ),
        validator=_validate_non_negative_int,
        label="AI optimiser daily token budget",
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="tokens",
        ui_help=(
            "Stops the AI optimiser before a call whose prompt plus configured "
            "maximum output would exceed this model's daily reservation. "
            "Actual provider usage is recorded on completed runs. Leave at 0 "
            "for no limit."
        ),
    ),

    # Aggregate optimizer (architecture_aggregate-optimizer.md). No price ranks
    # anything: an aggregate's value is recency-weighted demand times the
    # measured route time it saves. Money is shown only from a rate the
    # customer sets on a unit Tessallite measures.
    SettingDef(
        key="optimizer.low_cardinality_limit_tiny",
        level="model", type="int", default=20,
        section="AI optimizer",
        description='Distinct values at or below which a dimension is tiny. Tiny dimensions join combined aggregates first and are removed last.',
        validator=_validate_positive_int,
        label='Tiny dimension limit',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="values",
        ui_help='Dimensions with this many distinct values or fewer are combined first and kept longest.',
    ),
    SettingDef(
        key="optimizer.low_cardinality_limit_default",
        level="model", type="int", default=1000,
        section="AI optimizer",
        description='Distinct values at or below which a dimension may join a combined aggregate with other low-cardinality dimensions.',
        validator=_validate_positive_int,
        label='Low-cardinality dimension limit',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="values",
        ui_help='Dimensions with this many distinct values or fewer can be combined into one aggregate.',
    ),
    SettingDef(
        key="optimizer.high_cardinality_limit",
        level="model", type="int", default=10000,
        section="AI optimizer",
        description='Distinct values above which a dimension is used in an aggregate only when recorded queries ask for it.',
        validator=_validate_positive_int,
        label='High-cardinality dimension limit',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="values",
        ui_help='Dimensions above this many distinct values are aggregated only on demand.',
    ),
    SettingDef(
        key="optimizer.joint_cardinality_cap",
        level="model", type="int", default=100000,
        section="AI optimizer",
        description='Largest product of member distinct counts for one combined aggregate of low-cardinality dimensions.',
        validator=_validate_positive_int,
        label='Combined aggregate cap',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="combinations",
        ui_help='A combined aggregate stops growing once its dimensions could form this many combinations.',
    ),
    SettingDef(
        key="optimizer.small_aggregate_rows",
        level="model", type="int", default=10000,
        section="AI optimizer",
        description="Rows below which an aggregate's query time is treated as constant, so a smaller aggregate is not valued as faster.",
        validator=_validate_positive_int,
        label='Small aggregate rows',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="rows",
        ui_help='Below this size every aggregate answers equally fast, so the optimizer does not build smaller copies.',
    ),
    SettingDef(
        key="optimizer.demand_half_life_days",
        level="model", type="float", default=30.0,
        section="AI optimizer",
        description='Age in days at which a recorded query counts half as much as one run today. Queries older than four half-lives are not read.',
        validator=_validate_positive_float,
        label='Demand half-life',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="days",
        ui_help='How quickly old queries stop counting toward which aggregates to build.',
    ),
    SettingDef(
        key="optimizer.max_changes_per_run",
        level="model", type="int", default=2,
        section="AI optimizer",
        description='Largest number of replacements (merges and splits) one optimizer sweep makes for a model. 0 turns replacement off.',
        validator=_validate_non_negative_int,
        label='Replacements per sweep',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="changes",
        ui_help='How many aggregates one sweep may merge or split. 0 turns replacement off.',
    ),
    SettingDef(
        key="optimizer.replacement_margin_default",
        level="model", type="float", default=0.2,
        section="AI optimizer",
        description="Margin a new or replacing aggregate must improve by until three of the model's builds have been measured; then the margin tunes itself from predicted against measured savings.",
        validator=_validate_ratio,
        label='Starting replacement margin',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="share",
    ),
    SettingDef(
        key="optimizer.replacement_margin_min",
        level="model", type="float", default=0.05,
        section="AI optimizer",
        description='Lowest value the self-tuning replacement margin may take.',
        validator=_validate_ratio,
        label='Replacement margin floor',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="share",
    ),
    SettingDef(
        key="optimizer.replacement_margin_max",
        level="model", type="float", default=1.0,
        section="AI optimizer",
        description='Highest value the self-tuning replacement margin may take.',
        validator=_validate_positive_float,
        label='Replacement margin ceiling',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="share",
    ),
    SettingDef(
        key="optimizer.baseline_runs",
        level="model", type="int", default=20,
        section="AI optimizer",
        description="Most recent runs of each query, on the route that served it before the build, whose median is the baseline a built aggregate's delivered saving is measured against.",
        validator=_validate_positive_int,
        label='Baseline runs',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="runs",
    ),
    SettingDef(
        key="optimizer.replacement_gain_floor",
        level="model", type="float", default=0.05,
        section="AI optimizer",
        description="True improvement a change must deliver after correcting for how far the optimizer's past predictions overstated or understated measured savings.",
        validator=_validate_ratio,
        label='Replacement gain floor',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="share",
    ),
    SettingDef(
        key="optimizer.cost_rate_unit",
        level="model", type="str", default='none',
        section="AI optimizer",
        description="Unit of the rate this model's source costs you: tb_scanned (per terabyte scanned), source_hour (per hour of source query time) or none (no money is shown). Display only; never ranks aggregates.",
        validator=_validate_cost_rate_unit,
        label='Source cost unit',
        ui_group=_GRP_AI_SCHED, ui_control="select",
        ui_choices=['none', 'tb_scanned', 'source_hour'],
        ui_help='How your source is billed. Leave none to show savings without money.',
    ),
    SettingDef(
        key="optimizer.cost_rate",
        level="model", type="float", default=0.0,
        section="AI optimizer",
        description="What one unit of the source cost unit costs you, in your currency. Used only to show an aggregate's measured saving as money.",
        validator=_validate_non_negative_float,
        label='Source cost rate',
        ui_group=_GRP_AI_SCHED, ui_control="number", unit="per unit",
        ui_help='Your own rate; Tessallite ships no vendor prices.',
    ),

    # Join population governance (Bug-8615, phase G1) — deploy-time only.
    SettingDef(
        key="model.join_population_validation",
        level="model", type="str", default="on",
        section="Aggregates",
        description=(
            "Whether each of this model's joins is classified at DEPLOY time as "
            "neutral / filtering / multiplying against the real source data. "
            "'on' = measure and record the per-join verdict and the model's "
            "OK/WARNING/BLOCKED rollup (default); 'off' = do not touch the "
            "source, which clears the previous verdicts and leaves the model's "
            "join population status UNEVALUATED rather than stale. Unmeasured "
            "rows never block; measured G5 policy blockers do."
        ),
        validator=_validate_join_population_mode,
        label="Join population validation",
        ui_group=_GRP_AGG, ui_control="select",
        ui_choices=["on", "off"],
        ui_help=(
            "Checks, when you deploy, whether any join in this model drops or "
            "duplicates rows. It reports what it finds; it never changes results. "
            "Measured policy blockers stop a deployment before publish state "
            "changes."
        ),
        surfaced=False,
    ),

    # Pocket tables (7)
    SettingDef(
        key="pocket.model_enabled",
        level="model", type="bool", default=True,
        section="Pocket tables",
        description="Enable pocket matching/creation for this model.",
        label="Pocket tables on this model",
        ui_group=_GRP_POCKET, ui_control="switch",
        ui_help="Turn pocket-table matching and creation on or off for this single model.",
    ),
    SettingDef(
        key="pocket.auto_create_enabled",
        level="model", type="bool", default=False,
        section="Pocket tables",
        description="Allow the optimizer to auto-create pocket tables on this model.",
        label="Auto-create pocket tables",
        ui_group=_GRP_POCKET, ui_control="switch",
        ui_help="When on, the optimizer may create new pocket tables on this model on its own.",
    ),
    SettingDef(
        key="quantile_routing.model_proof_mode",
        level="model", type="str", default="off",
        section="Quantile routing",
        description="Set both this model switch and quantile_routing.proof_mode to "
                    "`enforce` to require coverage for every stored quantile request, "
                    "including `MEDIAN`. Queries whose stored values cannot be proved "
                    "use the source. New optional quantile columns store the median only.",
        validator=_validate_quantile_proof_mode,
        surfaced=False,
    ),
    SettingDef(
        key="pocket.max_rows",
        level="model", type="int", default=5_000,
        section="Pocket tables",
        description="Maximum row count allowed for a pocket table candidate on this model.",
        validator=_validate_positive_int,
        label="Maximum pocket row count",
        ui_group=_GRP_POCKET, ui_control="number", unit="rows",
        ui_help="Candidates larger than this never become pocket tables on this model.",
    ),
    SettingDef(
        key="pocket.min_served_hits_24h",
        level="model", type="int", default=3,
        section="Pocket tables",
        description="Minimum pocket-served queries in 24 hours that protect an expired pocket from eviction.",
        validator=_validate_positive_int,
        label="Minimum served hits to retain a pocket",
        ui_group=_GRP_POCKET, ui_control="number", unit="queries / 24 hours",
        ui_help="Retention uses served queries, independently of source-query demand for new pockets.",
    ),
    SettingDef(
        key="pocket.min_demand",
        level="model", type="int", default=3,
        section="Pocket tables",
        description="Minimum eligible source-query observations within the optimizer demand window.",
        validator=_validate_positive_int,
        label="Minimum pocket demand",
        ui_group=_GRP_POCKET, ui_control="number", unit="queries",
        ui_help="A candidate must cover this many source queries in the configured optimizer window.",
    ),
    SettingDef(
        key="pocket.max_creates_per_sweep",
        level="model", type="int", default=1,
        section="Pocket tables", validator=_validate_non_negative_int,
        description="Maximum automatic pocket build attempts for a model per optimizer sweep, across all persona scopes.",
        label="Maximum pocket builds per sweep", ui_group=_GRP_POCKET, ui_control="number",
        ui_help="Set to 0 to pause automatic pocket creation.",
    ),
    SettingDef(
        key="pocket.max_per_model",
        level="model", type="int", default=50,
        section="Pocket tables", validator=_validate_positive_int,
        description="Maximum active pocket count; manual pockets remain protected.",
        label="Maximum pockets per model", ui_group=_GRP_POCKET, ui_control="number",
    ),
    SettingDef(
        key="pocket.max_model_share",
        level="model", type="float", default=0.5,
        section="Pocket tables", validator=_validate_ratio,
        description="Maximum copied model share when the model exceeds the pocket row limit.",
        label="Maximum model share", ui_group=_GRP_POCKET, ui_control="number",
    ),
    SettingDef(
        key="pocket.target_id",
        level="model", type="str", default="",
        section="Pocket tables",
        description="Connected query target for automatic pockets; empty uses the model target.",
        label="Pocket query target", ui_group=_GRP_POCKET, ui_control="select",
        ui_help="Choose a connected target for pocket storage, or inherit the model query target.",
    ),
    SettingDef(
        key="pocket.max_ndv_ratio",
        level="model", type="float", default=0.20,
        section="Pocket tables",
        description="Relax predicates on columns whose distinct-value ratio exceeds this threshold.",
        validator=_validate_ratio,
        label="Max distinct-value ratio",
        ui_group=_GRP_POCKET, ui_control="slider", unit="ratio (0-1)",
        ui_help="High-cardinality columns are relaxed to avoid creating one pocket per value.",
    ),
    SettingDef(
        key="pocket.ttl_days",
        level="model", type="int", default=14,
        section="Pocket tables",
        description="Time-to-live in days before eviction when unused on this model.",
        validator=_validate_positive_int,
        label="Unused-pocket time-to-live",
        ui_group=_GRP_POCKET, ui_control="number", unit="days",
        ui_help="Unused pocket tables are evicted after this many days on this model.",
    ),

    # Predictive aggregates (3)
    SettingDef(
        key="predictive.evaluation_window_days",
        level="model", type="int", default=7,
        section="Predictive aggregates",
        description="Window over which predictive aggregate hits are counted for validation.",
        validator=_validate_positive_int,
        label="Predictive evaluation window",
        ui_group=_GRP_PREDICTIVE, ui_control="number", unit="days",
        ui_help="Lookback window used when counting real-query hits for predictive aggregate validation.",
    ),
    SettingDef(
        key="predictive.validation_min_hits",
        level="model", type="int", default=3,
        section="Predictive aggregates",
        description="Minimum hits within the evaluation window for a predictive aggregate to be marked validated.",
        validator=_validate_positive_int,
        label="Predictive validation hit threshold",
        ui_group=_GRP_PREDICTIVE, ui_control="number", unit="hits",
        ui_help="A predicted aggregate is marked validated once it gets this many real-query hits inside the window.",
    ),

    # Per-model limits (3) — same key strings as their system counterparts;
    # resolver picks model value first, then falls back to system.
    SettingDef(
        key="query.statement_timeout_seconds",
        level="model", type="int", default=None,
        section="Limits",
        description=(
            "Per-model override for the statement timeout. Leave unset "
            "(None) for no model-level cap — the system-wide value applies."
        ),
        validator=lambda v: None if v is None else _validate_positive_int(v),
        label="Query timeout (model override)",
        ui_group=_GRP_LIMITS, ui_control="number", unit="seconds",
        ui_help="Override the system-wide statement timeout for queries on this model. Default = no model-level limit.",
    ),
    SettingDef(
        key="result.max_rows",
        level="model", type="int", default=None,
        section="Limits",
        description=(
            "Per-model override for the maximum rows returned by a single query "
            "on this model. Leave unset (None) for no model-level cap — the "
            "system-wide value applies."
        ),
        validator=lambda v: None if v is None else _validate_positive_int(v),
        label="Max rows per query (model override)",
        ui_group=_GRP_LIMITS, ui_control="number", unit="rows",
        ui_help="Override the system-wide row cap for queries on this model. Default = no model-level limit.",
    ),


    # Regional settings (3): currency, time zone, country. Unset = project default.
    *(_regional_setting(*r, level="model") for r in _REGIONAL_SETTINGS),
]


# ---------------------------------------------------------------------------
# Registry — flat dict keyed by (level, key)
# ---------------------------------------------------------------------------

REGISTRY: dict[tuple[Level, str], SettingDef] = {}

for _defs, _level in (
    (_SYSTEM_SETTINGS, "system"),
    (_TENANT_SETTINGS, "tenant"),
    (_PROJECT_SETTINGS, "project"),
    (_MODEL_SETTINGS, "model"),
):
    for _d in _defs:
        if _d.level != _level:
            raise RuntimeError(
                f"Setting {_d.key!r} declared at level {_d.level!r} but registered in {_level!r} list"
            )
        REGISTRY[(_level, _d.key)] = _d


def get_def(key: str, level: Level) -> SettingDef:
    try:
        return REGISTRY[(level, key)]
    except KeyError as exc:
        raise KeyError(f"unknown setting at level {level!r}: {key!r}") from exc


def default_for_key(key: str) -> Any:
    """Return the first non-None default from model through system level."""
    for level in ("model", "project", "tenant", "system"):
        definition = REGISTRY.get((level, key))
        if definition is not None and definition.default is not None:
            return definition.default
    return None


def all_for_level(level: Level) -> list[SettingDef]:
    return [d for (lvl, _k), d in REGISTRY.items() if lvl == level]


def all_keys_for_level(level: Level) -> list[str]:
    return [d.key for d in all_for_level(level)]


def has_key(key: str, level: Level) -> bool:
    return (level, key) in REGISTRY


# The services that read each restart-only system setting at start, by key or
# key prefix; the first match applies. A key without a match waits for every
# service that reads settings.
_RESTART_SERVICES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("aggregate.serve_overdue_grace_hours", ("model-service", "query-router")),
    ("gateway.", ("gateway",)),
    ("llm.", ("agent-service", "model-service", "optimizer")),
    ("named_query.invalidating_recovery_hours", ("scheduler",)),
    ("named_query.serve_overdue_grace_hours", ("query-router",)),
    ("optimizer.", ("optimizer",)),
    ("pocket.serve_overdue_grace_hours", ("query-router",)),
    ("query.connect_timeout_seconds", ("agent-service", "model-service", "optimizer", "query-router", "scheduler")),
    ("query.statement_timeout_seconds", ("agent-service", "model-service", "optimizer", "query-router", "scheduler")),
    ("query.", ("query-router",)),
    ("query_router.", ("query-router",)),
    # The other services apply rate limits live.
    ("rate_limit.", ("gateway",)),
    ("result.cache_max_bytes", ("query-router",)),
    ("result.", ("gateway", "model-service", "query-router")),
    ("scheduler.optimizer_sweep_hour", ("optimizer",)),
    ("scheduler.predictive_feedback_hour", ("optimizer",)),
    ("scheduler.", ("scheduler",)),
    ("xmla.windows_auth.enabled", ("gateway", "model-service")),
)
_SETTING_SERVICES = ("agent-service", "gateway", "model-service", "optimizer", "query-router", "scheduler")


def restart_services(key: str) -> tuple[str, ...]:
    """The services that must start again before a restart-only setting applies."""
    return next(
        (services for prefix, services in _RESTART_SERVICES if key.startswith(prefix)),
        _SETTING_SERVICES,
    )


def surfaced_for_level(level: Level) -> list[SettingDef]:
    """Return only the settings that should be visible on the level's primary
    configuration UI (``surfaced=True``). Operational levers
    (``surfaced=False``) are excluded.
    """
    return [d for d in all_for_level(level) if d.surfaced]


def coerce(value: Any, definition: SettingDef) -> Any:
    """Coerce a stored or incoming value to the registry-declared type.

    JSONB returns native Python types, but UI/API inputs may arrive as
    strings. Coercion runs before the validator on writes and before
    return on reads.
    """
    if value is None:
        return None
    t = definition.type
    if t == "int":
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError(f"expected a whole number for {definition.key}")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"expected a whole number for {definition.key}") from exc
    if t == "float":
        if isinstance(value, bool):
            raise ValueError(f"expected float, got bool for {definition.key}")
        return float(value)
    if t == "bool":
        # An unknown word is refused: reading it as false would silently turn a
        # protection off.
        word = str(value).strip().lower()
        if word in ("true", "1", "yes", "on"):
            return True
        if word in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"expected true or false for {definition.key}")
    if t in ("str", "cron", "iso_datetime"):
        text = str(value)
        if definition.validator in (_validate_cron_hour_spec, _validate_cron_minute_spec):
            return ",".join(part.strip() for part in text.split(","))
        return text
    if t == "list[str]":
        if definition.validator is _validate_model_prefixes:
            # A null or numeric prefix must not silently become a model name.
            _validate_model_prefixes(value)
        if isinstance(value, list):
            return [str(x) for x in value]
        if isinstance(value, str):
            return [s.strip() for s in value.split(",") if s.strip()]
        raise ValueError(f"cannot coerce {value!r} to list[str]")
    if t == "dict":
        if isinstance(value, dict):
            return value
        raise ValueError(f"cannot coerce {value!r} to dict")
    raise ValueError(f"unknown type {t!r}")


def validate(value: Any, definition: SettingDef) -> None:
    """Run the registered validator. Coerce first."""
    if value is None:
        return  # null = unset, falls through in the resolver
    coerced = coerce(value, definition)
    if definition.validator is not None:
        definition.validator(coerced)
