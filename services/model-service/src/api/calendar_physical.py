"""Calendar Generate's physical build, run outside the model definition lock.

Bug-13236, owner design 2026-11-07: Generate checks its request under the model
definition lock, ends that transaction, builds the calendar table on the source
in two steps (DDL, then an idempotent DML fill keyed on ``date_key``), and only
then attaches the result to the model under the lock, after re-checking that
what it built is still what the model needs. ``_generate_calendar`` raises
``CalendarBuildRequired`` from the check phase; ``run_with_calendar_build``
performs the build and repeats the request with the built plan.

Table naming (owner): when the account can drop the existing table, the same
name is reused; when the source refuses the drop, Generate answers 409
``CALENDAR_DROP_NOT_PERMITTED`` with a suggested name ``<table>_<4 hex>``.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import date
from typing import Any, TypeVar
from uuid import uuid4

from fastapi import HTTPException, status

from shared.error_sanitizer import SourceFault, classify_source_error
from shared.semantic.calendar_build import CalendarBuild
from shared.source_executor import TRANSACTIONAL_CONNECTORS

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class CalendarPlan:
    """What one Generate builds on the source, decided under the model lock."""

    qualified_name: str
    dialect: str
    calendar_type: str
    fiscal_year_start_month: int
    start_date: date
    end_date: date
    #: The table exists on the source when the check ran.
    physical_exists: bool
    #: The existing table has another shape and is dropped before the build.
    replace: bool
    build: CalendarBuild | None
    #: Append-only plans never overwrite the source or attach new metadata.
    extension: str | None = None
    #: Results the check phase of a caller (Update, Bind) recorded against the
    #: table as it was before the build, reused by its attach phase.
    carried: dict = field(default_factory=dict, compare=False)

    def same_build(self, other: "CalendarPlan") -> bool:
        """The attach phase still needs exactly the table that was built."""
        return (
            self.qualified_name, self.dialect, self.calendar_type,
            self.fiscal_year_start_month, self.start_date, self.end_date,
            self.carried.get("retail_week_pattern"), self.carried.get("year_label_format"),
        ) == (
            other.qualified_name, other.dialect, other.calendar_type,
            other.fiscal_year_start_month, other.start_date, other.end_date,
            other.carried.get("retail_week_pattern"), other.carried.get("year_label_format"),
        )


class CalendarBuildRequired(Exception):
    """Raised by the check phase; carries the plan to build with no lock held."""

    def __init__(self, plan: CalendarPlan, connection: Any) -> None:
        super().__init__(plan.qualified_name)
        self.plan = plan
        self.connection = connection


class CalendarWriteCommitted(Exception):
    """Source cleanup failed after the calendar write committed."""


def _committed_write_error(plan: CalendarPlan, code: str) -> HTTPException:
    return HTTPException(status_code=502, detail={
        "code": code,
        "message": (
            f"The calendar write to '{plan.qualified_name}' committed before source cleanup failed. "
            "Check the source calendar before retrying."
        ),
    })


def suggested_table_name(qualified_name: str) -> str:
    """``<calendar table>_<4 hex>`` (owner), keeping any schema qualifier."""
    head, _, table = qualified_name.rpartition(".")
    renamed = f"{table}_{uuid4().hex[:4]}"
    return f"{head}.{renamed}" if head else renamed


ExecuteScript = Callable[[str], Awaitable[None]]


async def build_calendar_table(plan: CalendarPlan, execute: ExecuteScript) -> None:
    """Build ``plan`` on the source. ``execute`` runs one script there.

    Run transactional rebuilds atomically. Clean up new tables after failed
    non-transactional fills. Extensions can only insert missing date keys.
    """
    if plan.extension is not None:
        try:
            await execute(plan.extension)
        except CalendarWriteCommitted as exc:
            raise _committed_write_error(plan, "CALENDAR_EXTENSION_FAILED") from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail={
                "code": "CALENDAR_EXTENSION_FAILED",
                "message": (
                    f"Could not extend '{plan.qualified_name}'. Some missing dates may have "
                    "been added. Retry the same date range to add any remaining dates."
                ),
            }) from exc
        return

    if plan.build is None:
        raise ValueError("A calendar rebuild requires a build script.")
    if plan.dialect in TRANSACTIONAL_CONNECTORS:
        script = plan.build.fill
        if not plan.physical_exists or plan.replace:
            script = plan.build.create + script
        if plan.replace:
            script = plan.build.drop + script
        try:
            await execute(script)
        except CalendarWriteCommitted as exc:
            raise _committed_write_error(plan, "CALENDAR_BUILD_FAILED") from exc
        except Exception as exc:
            if plan.replace and classify_source_error(exc) is SourceFault.PERMISSION_DENIED:
                raise HTTPException(status_code=409, detail={
                    "code": "CALENDAR_DROP_NOT_PERMITTED",
                    "table_name": plan.qualified_name,
                    "suggested_table_name": suggested_table_name(plan.qualified_name),
                    "message": f"The source account may not rebuild '{plan.qualified_name}'.",
                }) from exc
            raise HTTPException(status_code=502, detail={
                "code": "CALENDAR_BUILD_FAILED",
                "message": (
                    f"Could not finish the rebuild of '{plan.qualified_name}'. The source runs "
                    "the complete rebuild in one transaction. Check whether it committed "
                    "before retrying. The model was not changed."
                ),
            }) from exc
        return

    if plan.physical_exists:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "code": "CALENDAR_REBUILD_REQUIRES_ROLLBACK",
            "table_name": plan.qualified_name,
            "suggested_table_name": suggested_table_name(plan.qualified_name),
            "message": (
                f"The source cannot roll back replacement of '{plan.qualified_name}'. "
                "Generate under a new table name and deploy its binding before "
                "retiring the existing table."
            ),
        })
    created_here = False
    try:
        await execute(plan.build.create)
        created_here = True
        await execute(plan.build.fill)
    except BaseException as exc:
        removed = created_here and await asyncio.shield(_drop_partial(plan, execute))
        if isinstance(exc, Exception):
            if removed:
                outcome = "The table created by this attempt was removed."
            elif created_here:
                outcome = "The partially filled table may still exist."
            else:
                outcome = "The source did not confirm creation. Check whether the table exists."

            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "code": "CALENDAR_BUILD_FAILED",
                    "message": (
                        f"Building calendar table '{plan.qualified_name}' failed on the "
                        f"source. {outcome} The model was not changed."
                    ),
                },
            ) from exc
        raise


async def _drop_partial(plan: CalendarPlan, execute: ExecuteScript) -> bool:
    try:
        await execute(plan.build.drop)
        return True
    except Exception:
        logger.exception("Could not drop partial calendar %s", plan.qualified_name)
        return False


async def run_with_calendar_build(
    attempt: Callable[["CalendarPlan | None"], Awaitable[T]],
    execute_for: Callable[[CalendarBuildRequired], ExecuteScript],
    *,
    guard: Callable[[CalendarBuildRequired], AbstractAsyncContextManager[None]],
) -> T:
    """Run ``attempt``; when it asks for a build, build and run it again.

    The first attempt checks the request under the model lock and raises
    ``CalendarBuildRequired`` before it writes anything; its transaction has
    ended when the guard runs. The guard protects publication through
    the build, any source cleanup, and the second attempt, which re-checks and
    attaches under the model lock.
    """
    try:
        return await attempt(None)
    except CalendarBuildRequired as needed:
        async with guard(needed):
            await build_calendar_table(needed.plan, execute_for(needed))
            return await attempt(needed.plan)


def refuse_changed_plan(built: CalendarPlan, current: CalendarPlan) -> None:
    if not built.same_build(current):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "code": "CALENDAR_CHANGED_DURING_BUILD",
            "message": (
                f"Calendar table '{built.qualified_name}' was built, but the calendar "
                "changed while it was being built, so it was not attached. Run "
                "Generate again; it reuses the table."
            ),
        })


__all__ = [
    "CalendarBuildRequired",
    "CalendarPlan",
    "CalendarWriteCommitted",
    "build_calendar_table",
    "refuse_changed_plan",
    "run_with_calendar_build",
    "suggested_table_name",
]
