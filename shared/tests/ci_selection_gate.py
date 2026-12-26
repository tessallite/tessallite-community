"""Apply the existing execution backstop to each Python CI invocation."""
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit, urlunsplit

import pytest


def _route_worker_databases() -> None:
    """Route every disposable PostgreSQL URL before conftests import settings.

    The CI runner creates these databases in its job-owned containers. This
    preserves the existing tenant-schema fixtures while giving their catalog,
    runtime, migration and math-source connections a worker-private database.
    """
    if os.environ.get("TESSALLITE_CI_WORKER_DATABASES") != "1":
        return
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    if not worker:
        return  # xdist controller never opens a test database
    if not re.fullmatch(r"gw[0-9]+", worker):
        raise RuntimeError("Unexpected pytest-xdist worker ID")
    for key, value in tuple(os.environ.items()):
        if not value.startswith("postgresql"):
            continue
        parsed = urlsplit(value)
        if parsed.hostname not in {"postgres", "math-source"}:
            continue
        database = parsed.path.lstrip("/")
        if not database:
            raise RuntimeError(f"Disposable PostgreSQL URL {key} has no database")
        suffix = f"_{worker}"
        if not database.endswith(suffix):
            os.environ[key] = urlunsplit(parsed._replace(path=f"/{database}{suffix}"))


_route_worker_databases()


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    """Keep file placement except where worker-private databases permit case placement."""
    if config.getoption("dist") != "loadfile" or os.environ.get("TESSALLITE_CI_WORKER_DATABASES") != "1":
        return None

    from xdist.scheduler.loadfile import LoadFileScheduling

    profiles = Path(__file__).resolve().parents[3] / "scripts" / "ci-profiles.json"
    files = json.loads(profiles.read_text())["pytest_split_files"]
    # Shared uses the repository root, services use their own pytest roots.
    if config.rootpath == profiles.parent.parent:
        split_files = {f"tessallite/{path}" for path in files["shared"]}
    else:
        split_files = set(files.get(config.rootpath.name, ()))

    class WorkerIsolatedFileScheduling(LoadFileScheduling):
        def _split_scope(self, nodeid):
            if nodeid.split("::", 1)[0] in split_files:
                return nodeid
            return super()._split_scope(nodeid)

    return WorkerIsolatedFileScheduling(config, log)


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from suite_gate import SuiteGate  # noqa: E402


def _require_promised_database() -> None:
    """Refuse a CI job whose PostgreSQL URL is missing (Bug-18947).

    Most database tests skip themselves when the URL is unset, which is right
    on a developer's machine. In a job that provides the database, the same
    skip would hide every one of them behind the unit tests that still pass.
    """
    promised = os.environ.get("TESSALLITE_CI_REAL_PG") == "1" or "TESSALLITE_CI_WORKER_DATABASES" in os.environ
    if promised and not os.environ.get("TESSALLITE_VERSIONING_DB_URL", "").strip():
        raise pytest.UsageError(
            "This CI job promises a PostgreSQL database, but TESSALLITE_VERSIONING_DB_URL is not set; "
            "its database tests would silently skip."
        )


def pytest_configure(config):
    _require_promised_database()
    # A worker usage error can reach the controller as an empty collection.
    # Check file arguments here so the failing selection survives in CI logs.
    if not hasattr(config, "workerinput") and not config.option.pyargs:
        for argument in config.args:
            path = str(argument).partition("::")[0]
            if not (config.invocation_params.dir / path).exists():
                raise pytest.UsageError(f"Missing CI test path: {path}")

    config.pluginmanager.register(
        SuiteGate("ci-selected", Path(__file__).resolve().parents[3], report_selection=True),
        "tessallite-ci-selection-gate",
    )


@pytest.hookimpl(trylast=True)
def pytest_terminal_summary(terminalreporter, config):
    """Keep short tracebacks and exception notes after warnings in CI log tails."""
    if config.option.tbstyle != "short":
        return
    for outcome in ("failed", "error"):
        for report in terminalreporter.getreports(outcome):
            terminalreporter.write_line(f"{report.nodeid} ({getattr(report, 'when', 'collection')})")
            terminalreporter.write_line(report.longreprtext)
