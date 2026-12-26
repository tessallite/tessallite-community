"""Own subprocesses that prepare named-set references for binding."""
from __future__ import annotations

import asyncio
import logging
import os
import pickle
import signal
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from struct import Struct
from typing import TypeVar

from anyio import BrokenWorkerProcess
from anyio.abc import CapacityLimiter
from anyio.to_process import current_default_process_limiter

from shared.semantic.named_set_deadline import deadline_timeout


_Prepared = TypeVar("_Prepared")
_FRAME_LENGTH = Struct("!Q")
_READY = b"\n"
log = logging.getLogger(__name__)

# Each task owns one worker of one request until its children are reaped. A
# worker keeps one per-service process capacity token from admission through
# every replacement child and cleanup. No model or persona data is shared
# between requests or replicas.
_worker_cleanups: set[asyncio.Task[None]] = set()


class PreparationExpired(BaseException):
    """Raised inside the worker when one preparation overruns its window.

    It is a BaseException so preparation code that catches Exception cannot
    keep running past the caller's window.
    """


class PreparationWorker:
    def __init__(self, limiter: CapacityLimiter, borrower: object) -> None:
        self._limiter = limiter
        self._borrower = borrower
        self._launch: asyncio.Task[asyncio.subprocess.Process] | None = None
        self._reaping: asyncio.Task[None] | None = None
        self._reply: asyncio.Task[tuple[bool, object]] | None = None
        self._closed = False

    async def start(self, end: float) -> None:
        """Start a child under this worker's token once any earlier child is reaped."""
        self._discard_child()
        try:
            async with deadline_timeout(end):
                if self._reaping is not None:
                    await asyncio.shield(self._reaping)
                    self._reaping = None
                self._launch = asyncio.create_task(_start_worker())
                # A request can expire before the transport yields a process handle.
                process = await asyncio.shield(self._launch)
                if await process.stdout.readexactly(len(_READY)) != _READY:
                    raise BrokenWorkerProcess("Named-set preparation worker did not become ready")
        except TimeoutError:
            raise  # An expired window is not a broken worker.
        except (OSError, asyncio.IncompleteReadError) as exc:
            raise BrokenWorkerProcess("Named-set preparation worker could not start") from exc

    async def run(self, until: float, prepare: Callable[..., _Prepared], /, *args, **kwargs) -> _Prepared:
        """Run one preparation that the child stops itself at ``until``."""
        # Both ends of the private pipes are owned by Model Service. Only
        # service-selected functions and their plain preparation data cross.
        if self._reply is not None:
            raise BrokenWorkerProcess("Named-set preparation worker has a reply outstanding")
        if (
            self._launch is None
            or not self._launch.done()
            or self._launch.cancelled()
            or self._launch.exception() is not None
        ):
            raise BrokenWorkerProcess("Named-set preparation worker is not running")
        process = self._launch.result()
        if process.returncode is not None:
            raise BrokenWorkerProcess("Named-set preparation worker exited")
        try:
            command = pickle.dumps((until, prepare, args, kwargs), protocol=pickle.HIGHEST_PROTOCOL)
            process.stdin.write(_FRAME_LENGTH.pack(len(command)))
            process.stdin.write(command)
        except (OSError, pickle.PickleError) as exc:
            raise BrokenWorkerProcess("Named-set preparation worker did not accept work") from exc
        # The reply is read to completion even when the caller stops waiting,
        # so the pipe stays aligned for the next preparation.
        self._reply = asyncio.create_task(_read_reply(process))
        try:
            with suppress(OSError):
                await process.stdin.drain()
            success, value = await asyncio.shield(self._reply)
        finally:
            if (
                self._reply.done()
                and not self._reply.cancelled()
                and self._reply.exception() is None
            ):
                self._reply = None
        if not success:
            raise value
        return value

    async def settle(self, end: float) -> bool:
        """Wait until ``end`` for a reply the caller stopped waiting for."""
        if (
            self._launch is None
            or not self._launch.done()
            or self._launch.cancelled()
            or self._launch.exception() is not None
            or self._launch.result().returncode is not None
        ):
            return False
        if self._reply is None:
            return True
        try:
            async with deadline_timeout(end):
                await asyncio.shield(self._reply)
        except (TimeoutError, BrokenWorkerProcess):
            return False
        self._reply = None
        return self._launch.result().returncode is None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._discard_child()
        cleanup = asyncio.create_task(self._release())
        _worker_cleanups.add(cleanup)
        cleanup.add_done_callback(_worker_finished)

    def _discard_child(self) -> None:
        reply, self._reply = self._reply, None
        if reply is not None:
            if reply.done():
                if not reply.cancelled():
                    reply.exception()
                reply = None
            else:
                reply.cancel()
        if self._launch is None:
            return
        launch, self._launch = self._launch, None
        self._reaping = asyncio.create_task(_reap(launch, self._reaping, reply))

    async def _release(self) -> None:
        try:
            if self._reaping is not None:
                await self._reaping
        finally:
            self._limiter.release_on_behalf_of(self._borrower)


async def _read_reply(process: asyncio.subprocess.Process) -> tuple[bool, object]:
    try:
        (length,) = _FRAME_LENGTH.unpack(await process.stdout.readexactly(_FRAME_LENGTH.size))
        return pickle.loads(await process.stdout.readexactly(length))
    except (OSError, asyncio.IncompleteReadError, pickle.PickleError) as exc:
        raise BrokenWorkerProcess("Named-set preparation worker did not reply") from exc


async def _reap(
    launch: asyncio.Task[asyncio.subprocess.Process],
    previous: asyncio.Task[None] | None,
    reply: asyncio.Task[tuple[bool, object]] | None = None,
) -> None:
    if previous is not None:
        try:
            await previous
        except Exception:
            log.error("Could not reap named-set preparation worker", exc_info=True)
    if reply is not None:
        with suppress(asyncio.CancelledError, Exception):
            await reply
    try:
        process = await launch
    except OSError:
        return  # The launch failed without a child to reap.
    with suppress(ProcessLookupError):
        process.kill()
    if process.stdin is not None:
        process.stdin.close()
    try:
        with suppress(OSError):
            await process.communicate()
    finally:
        await process.wait()


def _worker_finished(cleanup: asyncio.Task[None]) -> None:
    _worker_cleanups.discard(cleanup)
    if not cleanup.cancelled() and (error := cleanup.exception()) is not None:
        log.error("Could not reap named-set preparation worker", exc_info=error)


async def drain_preparation_workers() -> None:
    loop = asyncio.get_running_loop()
    cleanups = [task for task in _worker_cleanups if task.get_loop() is loop]
    if cleanups:
        await asyncio.wait(cleanups)


async def _start_worker() -> asyncio.subprocess.Process:
    # Include paths installed in-process by embedded and test launchers.
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "src.api.named_set_worker",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )


async def start_preparation_worker(
    admission_end: float, *, launch_limit: float | None,
) -> PreparationWorker:
    limiter = current_default_process_limiter()
    borrower = object()
    worker = None
    try:
        async with deadline_timeout(admission_end):
            await limiter.acquire_on_behalf_of(borrower)
            worker = PreparationWorker(limiter, borrower)
        # Only time spent launching counts against this attempt. Waiting
        # for the token still consumes the shared admission budget.
        startup_end = admission_end if launch_limit is None else min(admission_end, time.time() + launch_limit)
        await worker.start(startup_end)
    except BaseException:
        if worker is not None:
            worker.close()
        raise
    return worker


_armed = False


def _expire(_signum, _frame) -> None:
    # A late timer signal after the preparation returned changes nothing.
    if _armed:
        raise PreparationExpired


def _prepare_until(until: float, prepare: Callable[..., _Prepared], args, kwargs) -> tuple[bool, object]:
    global _armed
    remaining = until - time.time()
    if remaining <= 0:
        return False, TimeoutError("Named-set preparation window elapsed")
    try:
        _armed = True
        signal.setitimer(signal.ITIMER_REAL, remaining)
        try:
            return True, prepare(*args, **kwargs)
        finally:
            _armed = False
            signal.setitimer(signal.ITIMER_REAL, 0)
    except PreparationExpired:
        return False, TimeoutError("Named-set preparation window elapsed")
    except Exception as exc:
        return False, exc


def _serve_preparation() -> None:
    source, replies = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr

    # Load the preparation modules before acknowledging readiness so import
    # time is paid from the startup allowance.
    from shared import saved_query  # noqa: F401
    from src.api import named_set_preparation  # noqa: F401

    signal.signal(signal.SIGALRM, _expire)
    replies.write(_READY)
    replies.flush()
    while header := source.read(_FRAME_LENGTH.size):
        (length,) = _FRAME_LENGTH.unpack(header)
        until, prepare, args, kwargs = pickle.loads(source.read(length))
        # An overrunning preparation ends here and the child stays ready for
        # the next one, so one definition never costs another a worker.
        result = _prepare_until(until, prepare, args, kwargs)
        payload = pickle.dumps(result, protocol=pickle.HIGHEST_PROTOCOL)
        replies.write(_FRAME_LENGTH.pack(len(payload)))
        replies.write(payload)
        replies.flush()


if __name__ == "__main__":
    _serve_preparation()
