#!/usr/bin/env python3
"""Run process-flow Mode L against a deployed agent HTTP API.

Environment (no credentials printed):
  MODE_L_BASE_URL     frontend or agent base, e.g. https://demo.example
  MODE_L_PROJECT_ID   project UUID
  MODE_L_TOKEN        bearer token (or MODE_L_AUTHORIZATION=\"Bearer …\")
  MODE_L_OUT          output JSON path (default work/agent-eval/mode-l-latest.json)
  MODE_L_VERIFY_TLS   0 to disable TLS verify

Example:

  MODE_L_BASE_URL=https://localhost \\
  MODE_L_PROJECT_ID=… MODE_L_TOKEN=… \\
  python -m src.eval.run_mode_l
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from src.eval.mode_l import HttpxModeLTransport, run_mode_l, write_report


def main() -> int:
    base = os.environ.get("MODE_L_BASE_URL", "").rstrip("/")
    project_id = os.environ.get("MODE_L_PROJECT_ID", "")
    token = os.environ.get("MODE_L_TOKEN", "")
    auth = os.environ.get("MODE_L_AUTHORIZATION") or (
        f"Bearer {token}" if token else ""
    )
    if not base or not project_id or not auth:
        print(
            "MODE_L_BASE_URL, MODE_L_PROJECT_ID, and MODE_L_TOKEN "
            "(or MODE_L_AUTHORIZATION) are required.",
            file=sys.stderr,
        )
        return 2
    out = Path(
        os.environ.get(
            "MODE_L_OUT",
            str(Path("work/agent-eval/mode-l-latest.json")),
        )
    )
    if not out.is_absolute():
        # Prefer repo-root relative when launched from agent-service cwd.
        repo = Path(__file__).resolve().parents[5]
        candidate = repo / out
        out = candidate if (repo / "work").is_dir() else Path.cwd() / out
    verify = os.environ.get("MODE_L_VERIFY_TLS", "1") not in {"0", "false", "False"}
    transport = HttpxModeLTransport(
        base_url=base,
        project_id=project_id,
        authorization=auth,
        verify_tls=verify,
    )
    report = run_mode_l(
        transport,
        deployment={"base_url": base, "verify_tls": verify},
    )
    path = write_report(report, out)
    ran = [s for s in report.scenarios if not s.skipped]
    failed = [s for s in ran if s.error]
    print(
        f"Mode L report: {path} "
        f"(ran={len(ran)} skipped={sum(1 for s in report.scenarios if s.skipped)} "
        f"errors={len(failed)})"
    )
    return 1 if not ran or failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
