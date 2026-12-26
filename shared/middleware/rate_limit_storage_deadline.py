"""Carry one counter operation's deadline through the synchronous drivers."""

from __future__ import annotations

import errno
import ipaddress
import json
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from functools import cache
from importlib import import_module

from limits.storage import MongoDBStorage, Storage

_deadline: ContextVar[float | None] = ContextVar("rate_limit_storage_deadline", default=None)
_RESOLVER_SCRIPT = """\
import json
import socket
import sys

try:
    addresses = socket.getaddrinfo(sys.argv[1], *map(int, sys.argv[2:]))
except socket.gaierror as error:
    print(json.dumps([error.args, []]))
else:
    print(json.dumps([None, addresses]))
"""


@contextmanager
def storage_operation_deadline(storage: Storage, deadline: float) -> Iterator[None]:
    token = _deadline.set(deadline)
    try:
        # PyMongo 4.2+ tracks a shared budget across commands and retries.
        mongo_timeout = None
        if isinstance(storage, MongoDBStorage):
            _install_mongo_resolver()
            mongo_timeout = getattr(storage.lib, "timeout", None)
        remaining = _remaining(deadline)
        budget = mongo_timeout(remaining) if mongo_timeout else nullcontext()
        with budget:
            yield
    finally:
        _deadline.reset(token)


class _StorageDeadlineExceeded(Exception):
    """An expired charge must leave driver retry and failover loops."""

    def __init__(self) -> None:
        super().__init__("Rate-limit storage operation deadline exceeded")


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _StorageDeadlineExceeded()
    return remaining


def _getaddrinfo(host: str, port: int, family: int, kind: int, proto: int = 0, flags: int = 0):
    deadline = _deadline.get()
    if deadline is None:
        return socket.getaddrinfo(host, port, family, kind, proto, flags)

    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        _remaining(deadline)
        return socket.getaddrinfo(host, port, family, kind, proto, flags | socket.AI_NUMERICHOST)

    # The system resolver can block without a timeout. A child preserves the
    # system's lookup rules and can be killed and reaped before the worker exits.
    _remaining(deadline)
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _RESOLVER_SCRIPT,
         host, str(port), str(family), str(kind), str(proto), str(flags)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as resolver:
        try:
            output, _ = resolver.communicate(timeout=_remaining(deadline))
        except (subprocess.TimeoutExpired, _StorageDeadlineExceeded):
            resolver.kill()
            raise _StorageDeadlineExceeded() from None
    _remaining(deadline)
    if resolver.returncode:
        raise OSError("Rate-limit storage hostname lookup failed")
    error, addresses = json.loads(output)
    if error is not None:
        raise socket.gaierror(*error)
    return [(family, kind, proto, name, tuple(address)) for family, kind, proto, name, address in addresses]


def _connect_timeout(timeout: float | None, deadline: float | None) -> float | None:
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        # The driver's connector catches OSError to close the socket it just made.
        raise OSError(errno.ETIMEDOUT, "Rate-limit storage operation deadline exceeded")
    return remaining if timeout is None else min(timeout, remaining)


class _DeadlineSocket:
    """Bound driver I/O even when each individual read returns promptly."""

    def __init__(self, sock: socket.socket):
        self._socket = sock
        self._aborted = False

    def __getattr__(self, name):
        return getattr(self._socket, name)

    def _abort(self) -> None:
        self._aborted = True
        with suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()

    def settimeout(self, timeout: float | None) -> None:
        # The parser may restore its timeout as the deadline exception unwinds.
        if not self._aborted:
            self._socket.settimeout(timeout)

    def _io(self, method, *args):
        deadline = _deadline.get()
        if deadline is None:
            return method(*args)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._abort()
            raise _StorageDeadlineExceeded()

        # Preserve the driver's shorter idle timeout and nonblocking polls.
        timeout = self._socket.gettimeout()
        cap_timeout = timeout is None or remaining < timeout
        if cap_timeout:
            self._socket.settimeout(remaining)
        try:
            result = method(*args)
        except TimeoutError:
            if cap_timeout or time.monotonic() >= deadline:
                self._abort()
                raise _StorageDeadlineExceeded() from None
            raise
        finally:
            if cap_timeout:
                self.settimeout(timeout)

        if time.monotonic() >= deadline:
            self._abort()
            raise _StorageDeadlineExceeded()
        return result

    def connect(self, *args):
        return self._io(self._socket.connect, *args)

    def recv(self, *args):
        return self._io(self._socket.recv, *args)

    def recv_into(self, *args):
        return self._io(self._socket.recv_into, *args)

    def sendall(self, *args):
        return self._io(self._socket.sendall, *args)


class _ResolverSocketModule:
    def __getattr__(self, name):
        return getattr(socket, name)

    @staticmethod
    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        return _getaddrinfo(host, port, family, type, proto, flags)


@cache
def _install_mongo_resolver() -> None:
    # PyMongo's synchronous connector resolves before applying its socket
    # timeout. Keep its address selection, socket setup and TLS hostname intact.
    # Replace the driver's module reference only. Threads outside admission
    # (including topology monitors) still use the standard resolver.
    for module_name in ("pymongo.pool_shared", "pymongo.synchronous.pool", "pymongo.pool"):
        try:
            pool = import_module(module_name)
        except ModuleNotFoundError as error:
            if error.name not in (module_name, "pymongo.synchronous"):
                raise
            continue
        connector = getattr(pool, "_create_connection", None)
        if connector is not None and connector.__module__ == module_name:
            pool.socket = _ResolverSocketModule()
            return
    raise RuntimeError("Could not configure the MongoDB rate-limit storage resolver")


class MemcachedSocketModule(_ResolverSocketModule):
    """Use pymemcache's socket-module hook for connection setup and I/O."""

    @staticmethod
    def socket(*args):
        return _DeadlineSocket(socket.socket(*args))


def redis_deadline_connection(tcp_connection: type, base: type | None = None) -> type:
    """Bound TCP setup while retaining the driver's TLS, Unix and Sentinel support."""

    class DeadlineTCPConnection(tcp_connection):
        def _connect(self):
            deadline = _deadline.get()
            if deadline is None:
                return super()._connect()

            # Redis and Valkey resolve inside their TCP connector. Replace only
            # this layer so TLS still receives the configured hostname for SNI.
            addresses = _getaddrinfo(self.host, self.port, self.socket_type, socket.SOCK_STREAM)
            error = OSError("No addresses found for the rate-limit storage host")
            for family, kind, proto, _, address in addresses:
                _remaining(deadline)
                sock = None
                try:
                    sock = socket.socket(family, kind, proto)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    if self.socket_keepalive:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                        for key, value in self.socket_keepalive_options.items():
                            sock.setsockopt(socket.IPPROTO_TCP, key, value)
                    sock.settimeout(self.socket_connect_timeout)
                    sock.connect(address)
                    sock.settimeout(self.socket_timeout)
                    return sock
                except OSError as exc:
                    error = exc
                    if sock is not None:
                        sock.close()
            _remaining(deadline)
            raise error

    if base is None or base is tcp_connection:
        bases = (DeadlineTCPConnection,)
    elif issubclass(base, tcp_connection):
        # The driver's TLS or Sentinel subclass still takes precedence over TCP.
        bases = (base, DeadlineTCPConnection)
    else:
        bases = (base,)

    class DeadlineConnection(*bases):
        _connecting_until: float | None = None

        @property
        def socket_connect_timeout(self):
            # Redis reads this for each address it tries.
            return _connect_timeout(self._socket_connect_timeout, self._connecting_until)

        @socket_connect_timeout.setter
        def socket_connect_timeout(self, timeout):
            self._socket_connect_timeout = timeout

        @property
        def socket_timeout(self):
            return _connect_timeout(self._socket_timeout, self._connecting_until)

        @socket_timeout.setter
        def socket_timeout(self, timeout):
            self._socket_timeout = timeout

        def _connect(self):
            deadline = _deadline.get()
            if deadline is not None:
                _remaining(deadline)
            self._connecting_until = deadline
            try:
                sock = super()._connect()
            except OSError:
                if deadline is not None and time.monotonic() >= deadline:
                    raise _StorageDeadlineExceeded() from None
                raise
            finally:
                self._connecting_until = None
            try:
                if deadline is not None and time.monotonic() >= deadline:
                    raise _StorageDeadlineExceeded()
                sock.settimeout(self.socket_timeout)
            except (OSError, _StorageDeadlineExceeded):
                sock.close()
                raise
            return _DeadlineSocket(sock)

        def on_connect(self, *args, **kwargs):
            try:
                return super().on_connect(*args, **kwargs)
            except _StorageDeadlineExceeded:
                if self._sock is not None:
                    self.disconnect()
                raise

        def on_connect_check_health(self, *args, **kwargs):
            try:
                return super().on_connect_check_health(*args, **kwargs)
            except _StorageDeadlineExceeded:
                if self._sock is not None:
                    self.disconnect()
                raise

    return DeadlineConnection
