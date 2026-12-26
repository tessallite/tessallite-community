"""One Acme replacement per source database, including child-process refresh."""
from __future__ import annotations

import asyncio
import os
import signal
import socket
from contextlib import ExitStack, asynccontextmanager, suppress

from shared.advisory_key import lock_id

_KEY = lock_id("acme-demo:reseed")
# The empty schema is an interruption witness, not a lease. Never expire it
# based on time: the scheduler may still be publishing a dispatched refresh.
_WITNESS = f"demo_reseed_{_KEY}"


class DemoReseedInterrupted(RuntimeError):
    """Operator verification is required before another destructive run."""


def installer_guard():
    """Use the same admission check on the installer's transactional psql session."""
    return f"""DO $$ BEGIN
        IF NOT pg_try_advisory_xact_lock({_KEY}::bigint) THEN
            RAISE EXCEPTION 'Demo reseed active';
        END IF;
        IF to_regnamespace('{_WITNESS}') IS NOT NULL THEN
            RAISE EXCEPTION 'Demo reseed interrupted';
        END IF;
    END $$;"""


async def require_owner(conn):
    # A new try-lock would silently reacquire a released lock.
    held = await conn.fetchval("""
        SELECT EXISTS (SELECT FROM pg_locks
            WHERE pid = pg_backend_pid() AND locktype = 'advisory' AND granted
              AND mode = 'ExclusiveLock' AND objsubid = 1
              AND classid::bigint = ($1::bigint >> 32)
              AND objid::bigint = ($1::bigint & 4294967295))
    """, _KEY)
    if not held:
        raise RuntimeError("Lost demo reseed ownership")


@asynccontextmanager
async def ownership(*args, **kwargs):
    """Use the same non-pooled asyncpg session for the lock and source writes."""
    import asyncpg

    conn = await asyncpg.connect(*args, **kwargs)
    try:
        if not await conn.fetchval("SELECT pg_try_advisory_lock($1::bigint)", _KEY):
            raise RuntimeError("Demo reseed already running")
        if await conn.fetchval("SELECT to_regnamespace($1) IS NOT NULL", _WITNESS):
            raise DemoReseedInterrupted("Interrupted demo reseed requires an operator check")
        yield conn
        await require_owner(conn)
    finally:
        await conn.close()


def checkpoint(*, remote=False, replace=False):
    """Native child requests permission from the original session before dispatch.

    ``replace`` asks that session to replace the demo data now, once the child
    has retired the models that serve it.
    """
    if "DEMO_OWNER_FD" in os.environ:
        fd = int(os.environ["DEMO_OWNER_FD"])
        os.write(fd, b"S" if replace else b"R" if remote else b"L")
        if os.read(fd, 1) != b"Y":
            raise RuntimeError("Lost demo reseed supervisor")


async def run_owned(conn, *command, replace=None, **options):
    """Only a surviving owner with confirmed child completion can clear the witness.

    *replace* writes the demo data on this session when the child asks for it.
    """
    await require_owner(conn)
    loop = asyncio.get_running_loop()
    lost = loop.create_future()
    dispatched = False
    replacement = replace
    failure = None

    def disconnected(_):
        if not lost.done():
            lost.set_result(None)

    async def serve(channel):
        nonlocal dispatched, replacement, failure
        while stage := await loop.sock_recv(channel, 1):
            if stage not in (b"L", b"R", b"S") or (stage == b"S" and replacement is None):
                raise RuntimeError("Invalid reseed checkpoint")
            await require_owner(conn)
            if stage == b"S":
                operation, replacement = replacement, None
                try:
                    await operation()
                except (Exception, SystemExit) as exc:
                    # Its transaction rolled back. The child stops before import.
                    failure = exc
                    await loop.sock_sendall(channel, b"N")
                    continue
            dispatched |= stage == b"R"
            await loop.sock_sendall(channel, b"Y")
        await asyncio.shield(lost)

    # Keep the Community role's schema privilege check unchanged.
    await conn.execute(f"CREATE SCHEMA {_WITNESS}; REVOKE CREATE ON SCHEMA {_WITNESS} FROM CURRENT_USER")
    conn.add_termination_listener(disconnected)
    try:
        with ExitStack() as stack:
            parent, peer = socket.socketpair()
            stack.enter_context(parent)
            stack.enter_context(peer)
            parent.setblocking(False)
            fd = peer.fileno()
            env = dict(options.pop("env", os.environ), DEMO_OWNER_FD=str(fd))
            child = await asyncio.create_subprocess_exec(
                *command, start_new_session=True, pass_fds=(fd,), env=env, **options)
            peer.close()
            finished = asyncio.create_task(child.wait())
            checks = asyncio.create_task(serve(parent))
            try:
                await asyncio.wait((lost, finished, checks), return_when=asyncio.FIRST_COMPLETED)
                if checks.done():
                    checks.result()
                if lost.done():
                    raise RuntimeError("Lost demo reseed connection")
                status = finished.result()
            except BaseException:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                await finished
                raise
            finally:
                checks.cancel()
                with suppress(asyncio.CancelledError):
                    await checks
        await require_owner(conn)
        if status == 0 or (status > 0 and not dispatched):
            await conn.execute(f"DROP SCHEMA {_WITNESS} RESTRICT")
        if failure is not None:
            raise failure
        if status:
            raise SystemExit(status)
    finally:
        conn.remove_termination_listener(disconnected)


def run_operation(operation):
    async def guarded():
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, task.cancel)
        try:
            return await operation
        except asyncio.CancelledError:
            raise SystemExit("Demo reseed interrupted") from None
        finally:
            for sig in (signal.SIGTERM, signal.SIGHUP):
                loop.remove_signal_handler(sig)

    return asyncio.run(guarded())
