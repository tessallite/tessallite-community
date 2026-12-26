"""A PyHive session whose running statement can be stopped (Bug-8400).

A blocking ``execute`` occupies the session's only Thrift connection until the
statement ends, so the server cannot read a cancel or close request before
then. Statements therefore run in PyHive's asynchronous mode: the thread that
started one polls it, and cancels it on the server when another thread closes
the session. Only one thread at a time uses the connection.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import contextmanager
from typing import Any

from pyhive import hive  # type: ignore
from TCLIService import ttypes  # type: ignore

from shared.source_executor import QueryTimeoutError

logger = logging.getLogger(__name__)

# A status request may wait on the server for a running statement
# (hive.server2.long.polling.timeout, 5 s by default) before the polling thread
# can cancel. This stays below the executor's own cleanup limit.
_STOP_WAIT_SECONDS = 8.0
_MAX_POLL_PAUSE_SECONDS = 0.1

_RUNNING_STATES = frozenset({
    ttypes.TOperationState.INITIALIZED_STATE,
    ttypes.TOperationState.PENDING_STATE,
    ttypes.TOperationState.RUNNING_STATE,
})

# A status response carries the server's exception with its class name and stack
# trace; a blocking execute carries the message between them.
_SERVER_EXCEPTION = re.compile(
    r"org\.apache\.hive\.service\.cli\.HiveSQLException: (?P<message>.*?)"
    r"\n\tat org\.apache\.(?:spark\.sql\.hive\.thriftserver|hive\.service)\..*",
    re.DOTALL,
)


def _failure_message(result: Any) -> str:
    if not result.errorMessage:
        state = ttypes.TOperationState._VALUES_TO_NAMES.get(result.operationState, result.operationState)
        return f"The statement ended in state {state}."
    described = _SERVER_EXCEPTION.fullmatch(result.errorMessage)
    return described["message"] if described else result.errorMessage


class _OneThreadAtATime:
    """The Thrift client, with every request made under the session's lock."""

    def __init__(self, client: Any, turn: Any) -> None:
        self._client = client
        self._turn = turn

    def __getattr__(self, name: str) -> Any:
        request = getattr(self._client, name)

        def send(*args: Any, **kwargs: Any) -> Any:
            with self._turn:
                return request(*args, **kwargs)

        return send


class StoppableSparkConnection(hive.Connection):
    """``close`` from another thread first stops the statement that is running."""

    def __init__(self, **kwargs: Any) -> None:
        self.turn = threading.RLock()
        self.stopping = threading.Event()
        self._busy_after_stop = False
        super().__init__(**kwargs)

    @property
    def client(self) -> Any:
        return _OneThreadAtATime(self._client, self.turn)

    def cursor(self, *args: Any, **kwargs: Any) -> "_StoppableCursor":
        return _StoppableCursor(self, *args, **kwargs)

    @contextmanager
    def closing_turn(self):
        """Yield whether the connection is free, after stopping a running statement."""
        free = self.turn.acquire(blocking=False)
        if not free:
            self.stopping.set()
            if not self._busy_after_stop:
                free = self.turn.acquire(timeout=_STOP_WAIT_SECONDS)
                self._busy_after_stop = not free
        try:
            yield free
        finally:
            if free:
                self.turn.release()

    def close(self) -> None:
        with self.closing_turn() as free:
            self.stopping.set()
            if free:
                super().close()
                return
            # The server closes a session whose client connection is dropped.
            logger.warning("[SOURCE_CANCEL] Spark/Hive connection dropped while its request was still running")
            self._transport.close()


class _StoppableCursor(hive.Cursor):
    def execute(self, operation: str, parameters: Any = None, **kwargs: Any) -> None:
        with self._connection.turn:
            if self._connection.stopping.is_set():
                raise QueryTimeoutError("Spark/Hive session was interrupted before the statement.")
            super().execute(operation, parameters, async_=True, **kwargs)
            self._wait_until_finished()

    def _wait_until_finished(self) -> None:
        started = time.monotonic()
        while True:
            result = self.poll(get_progress_update=False)
            if result.operationState not in _RUNNING_STATES:
                break
            # A short statement is seen within a millisecond, a long one costs few requests.
            pause = min(_MAX_POLL_PAUSE_SECONDS, max(0.001, (time.monotonic() - started) / 10))
            if self._connection.stopping.wait(pause):
                self._stop()
        if result.operationState != ttypes.TOperationState.FINISHED_STATE:
            # The error a blocking execute raises for the same failure.
            raise hive.OperationalError(ttypes.TExecuteStatementResp(status=ttypes.TStatus(
                statusCode=ttypes.TStatusCode.ERROR_STATUS,
                sqlState=result.sqlState, errorCode=result.errorCode,
                errorMessage=_failure_message(result),
            )))
        if result.hasResultSet is not None:
            self._operationHandle.hasResultSet = result.hasResultSet

    def _stop(self) -> None:
        try:
            self.cancel()
        except Exception as exc:  # noqa: BLE001 - the session close still follows
            logger.warning("[SOURCE_CANCEL] Spark/Hive statement stop failed (%s)", type(exc).__name__)
        raise QueryTimeoutError("Spark/Hive statement was interrupted.")

    def close(self) -> None:
        with self._connection.closing_turn() as free:
            if free:
                super().close()
