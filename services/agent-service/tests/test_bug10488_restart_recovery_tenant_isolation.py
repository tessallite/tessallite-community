"""Bug-10488: Core restart recovery isolates each tenant. One unreachable
tenant database is logged and skipped; the other tenants are still recovered
and the agent service starts instead of crash-looping every Core child."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import uuid

import pytest

from shared.agent import turn_ownership
from src import core_restart_recovery


class _Scalars:
    def all(self):
        return []


class _Result:
    rowcount = 2

    def scalars(self):
        return _Scalars()


class _Session:
    def __init__(self, statements):
        self.statements = statements

    async def __aenter__(self): return self
    async def __aexit__(self, *_a): return None
    def begin(self): return self
    async def rollback(self): return None

    async def execute(self, statement):
        self.statements.append(statement)
        return _Result()


@pytest.mark.asyncio
async def test_unreachable_tenant_is_skipped_and_others_recover(monkeypatch):
    statements = []

    async def tenants():
        return ["down", "up"]

    async def factory_for(tenant):
        if tenant == "down":
            raise ConnectionRefusedError("tenant database unreachable")
        return lambda: _Session(statements)

    monkeypatch.setattr(turn_ownership, "active_tenant_slugs", tenants)
    monkeypatch.setattr(core_restart_recovery, "get_tenant_session_factory", factory_for)

    counts = await core_restart_recovery.recover(
        datetime.now(timezone.utc) - timedelta(minutes=5))

    assert counts == {"agent_turns_failed": 2, "agent_turns_review_interrupted": 4,
                      "tenants_failed": 1}
    # The reachable tenant: the owner lookup, then its streaming, held and
    # asynchronous review closures.
    assert len(statements) == 4


def test_startup_logging_emits_recovery_reports_under_uvicorn_defaults():
    service_root = Path(__file__).resolve().parents[1]
    tessallite_root = service_root.parents[1]
    project_id = str(uuid.uuid4())
    turn_interrupted = str(uuid.uuid4())
    turn_committed = str(uuid.uuid4())
    turn_disabled = str(uuid.uuid4())
    conversation_id = str(uuid.uuid4())
    payload_sentinel = "CONFIDENTIAL_PAYLOAD_BODY_98765"
    secret_url = "https://" + "dest-user:dest-pass" + "@hooks.example.test/deliver?token=secret-webhook-token"

    script = textwrap.dedent(
        f"""
        import asyncio
        import importlib
        import logging
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        from uuid import UUID

        import uvicorn

        # Apply the pinned Uvicorn default logging configuration before importing src.main.
        uvicorn.Config("src.main:app", host="0.0.0.0", port=8004, workers=1).load()
        import src.main as agent_main
        # Repeated import must not install duplicate handlers.
        importlib.reload(agent_main)

        from fastapi import BackgroundTasks
        from shared.tests.scoped_records import scoped_scalar
        from src.api import conversations
        from src.judge.judge import JudgeOutcome
        from src.pipeline import TurnOutcome

        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
        assert not logging.getLogger("openai").isEnabledFor(logging.INFO)
        logging.getLogger("uvicorn.error").info("uvicorn-control-line")
        logging.getLogger("httpx").info("HTTP Request: POST %s", {secret_url!r})
        logging.getLogger("openai").info("api_key=%s", "sk-secret-value")

        project_id = UUID({project_id!r})
        turn_interrupted = UUID({turn_interrupted!r})
        turn_committed = UUID({turn_committed!r})
        turn_disabled = UUID({turn_disabled!r})
        conversation_id = UUID({conversation_id!r})
        user_id = UUID("11111111-1111-1111-1111-111111111111")

        def make_cfg(mode: str):
            return SimpleNamespace(
                id=UUID("22222222-2222-2222-2222-222222222222"),
                project_id=project_id,
                enabled=True,
                judge_mode=mode,
                judge_enabled=mode != "off",
                judge_llm_config_id=None,
                answer_llm_config_id=None,
                judge_rubric_id=None,
                session_history_depth=5,
                show_thought_process=False,
                show_semantic_query=False,
                show_physical_query=False,
                daily_token_budget=0,
                daily_cost_budget_usd=0,
            )

        def make_turn(tid: UUID):
            return SimpleNamespace(
                id=tid,
                conversation_id=conversation_id,
                turn_index=0,
                user_message="question",
                answer_text={payload_sentinel!r},
                status="ok",
                latency_ms=10,
                llm_plan=None,
                thought_summary=None,
                semantic_query=None,
                routed_sql=None,
                route="source",
                citations=None,
                user_feedback=None,
                judge_verdict=None,
                judge_reasoning=None,
                judge_metrics=None,
                guardrail_actions=None,
                usage_input_tokens=10,
                usage_output_tokens=5,
                rendered_output=None,
            )

        current_user = SimpleNamespace(
            tenant_id="tenant-alpha",
            user_id=user_id,
            raw_token="stub-jwt",
            role="member",
            is_embed=False,
        )
        conv_obj = SimpleNamespace(
            id=conversation_id,
            project_id=project_id,
            persona_id=None,
            last_active_at=None,
            pinned_model_id=None,
            model_personas={{}},
            caller_kind="tenant_user",
            caller_ref=str(user_id),
        )
        outcome = TurnOutcome(
            status="ok",
            plan={{"query": {{"model_id": "m1"}}}},
            answer_text={payload_sentinel!r},
            result_sample=[{{"revenue": 100}}],
            semantic_query=None,
            routed_sql=None,
            route="source",
            rows_returned=1,
            guardrail_actions=[],
            result_row_count=1,
            provider="openai",
        )

        async def exercise() -> None:
            import src.prompt.assembler as assembler

            state = {{"cfg": None, "turn": None}}

            async def fake_tenant_db(_tenant: str):
                db = AsyncMock()
                db.add = MagicMock()
                cfg_result = MagicMock()
                cfg_result.scalar_one_or_none.return_value = state["cfg"]
                cfg_result.scalars.return_value.all.return_value = []
                cfg_result.scalars.return_value.one_or_none.return_value = None
                db.execute = AsyncMock(return_value=cfg_result)
                db.scalar = AsyncMock(side_effect=scoped_scalar(db, default=0))
                db.get = AsyncMock(
                    side_effect=lambda entity, key: (
                        conv_obj if key == conversation_id else state["turn"]
                    )
                )
                db.commit = AsyncMock()
                db.flush = AsyncMock()
                db.refresh = AsyncMock()
                yield db

            conversations.get_tenant_db = fake_tenant_db
            conversations.run_turn = AsyncMock(return_value=outcome)
            conversations._prior_turns_for_judge = AsyncMock(return_value=[])
            conversations.dispatch_event = AsyncMock(return_value=True)
            conversations.run_judge = AsyncMock(
                return_value=JudgeOutcome(verdict="pass", reasoning="ok", metrics={{}})
            )
            assembler.assemble_prompt = AsyncMock(
                return_value=SimpleNamespace(
                    system="system",
                    system_sections=[],
                    grounding_matches=None,
                    date_anchor=None,
                )
            )

            async def send_one(mode: str, tid: UUID, *, run_background: bool) -> None:
                state["cfg"] = make_cfg(mode)
                state["turn"] = make_turn(tid)
                conversations._require_project_access_and_agent = AsyncMock(
                    return_value=state["cfg"]
                )
                conversations.persist_turn = AsyncMock(return_value=state["turn"])
                tasks = BackgroundTasks()
                resp = await conversations.send_message(
                    project_id=project_id,
                    conversation_id=conversation_id,
                    body=conversations.MessageSend(text="question"),
                    background_tasks=tasks,
                    current_user=current_user,
                    idempotency_key=None,
                )
                assert resp.status == "ok"
                if conversations._background_tasks:
                    await asyncio.gather(*list(conversations._background_tasks))
                if run_background:
                    await tasks()

            # 1. Judging disabled emits no review record, while keeping turn notification accounting.
            await send_one("off", turn_disabled, run_background=True)

            # 2. Pending-only async review (abrupt exit before background judge runs).
            await send_one("async", turn_interrupted, run_background=False)

            # 3. Pending-then-committed async review through the background judge handler.
            await send_one("async", turn_committed, run_background=True)

            # 4. Direct dispatch returning skipped pairs pending with skipped, without leaking payload.
            conversations.dispatch_event = AsyncMock(return_value="skipped")
            await conversations._start_webhook(
                tenant_id="tenant-alpha",
                project_id=project_id,
                event_type="turn.completed",
                payload={{
                    "answer_text": {payload_sentinel!r},
                    "destination": {secret_url!r},
                }},
            )
            pending_tasks = list(conversations._background_tasks)
            assert len(pending_tasks) == 1
            await asyncio.gather(*pending_tasks)

        asyncio.run(exercise())
        """
    )

    env = {k: v for k, v in os.environ.items() if not k.startswith("UVICORN_")}
    env["PYTHONPATH"] = f"{service_root}{os.pathsep}{tessallite_root}"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(service_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"

    stderr = result.stderr
    combined = result.stdout + stderr

    assert stderr.count("uvicorn-control-line") == 1, stderr

    interrupted_pending = (
        f"Agent async judge pending tenant=tenant-alpha project={project_id} turn={turn_interrupted}"
    )
    assert stderr.count(interrupted_pending) == 1, stderr
    for disposition in ("committed", "failure_settled", "save_failed", "turn_missing", "config_missing"):
        assert f"Agent async judge {disposition} tenant=tenant-alpha project={project_id} turn={turn_interrupted}" not in stderr

    assert f"Agent async judge pending tenant=tenant-alpha project={project_id} turn={turn_disabled}" not in combined
    assert f"turn={turn_disabled}" not in "\n".join(
        line for line in stderr.splitlines() if "Agent async judge" in line
    )

    committed_pending = (
        f"Agent async judge pending tenant=tenant-alpha project={project_id} turn={turn_committed}"
    )
    committed_done = (
        f"Agent async judge committed tenant=tenant-alpha project={project_id} turn={turn_committed}"
    )
    assert stderr.count(committed_pending) == 1, stderr
    assert stderr.count(committed_done) == 1, stderr

    for tid in (turn_disabled, turn_interrupted, turn_committed):
        matches = re.findall(
            rf"Agent webhook pending id=([0-9a-f-]+) project={re.escape(project_id)} "
            rf"event=turn\.completed tenant=tenant-alpha conversation={re.escape(conversation_id)} "
            rf"turn={re.escape(tid)} candidate=true",
            stderr,
        )
        assert len(matches) == 1, stderr
        assert stderr.count(f"Agent webhook dispatch ended id={matches[0]}") == 1, stderr
        assert f"Agent webhook interrupted id={matches[0]}" not in stderr

    direct_matches = re.findall(
        rf"Agent webhook pending id=([0-9a-f-]+) project={re.escape(project_id)} "
        rf"event=turn\.completed tenant=tenant-alpha candidate=true",
        stderr,
    )
    assert len(direct_matches) == 1, stderr
    assert stderr.count(f"Agent webhook skipped id={direct_matches[0]}") == 1, stderr
    assert f"Agent webhook interrupted id={direct_matches[0]}" not in stderr

    for sensitive in (
        payload_sentinel,
        "dest-user",
        "dest-pass",
        "hooks.example.test",
        "secret-webhook-token",
        "sk-secret-value",
    ):
        assert sensitive not in combined, f"sensitive token leaked: {sensitive}\n{combined}"
