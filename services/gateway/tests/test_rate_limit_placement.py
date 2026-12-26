"""Client query admission through the real gateway protocol handlers."""
from __future__ import annotations

import asyncio
import json
import socket
import struct
import threading
import xml.etree.ElementTree as ET
from collections import Counter, OrderedDict
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from bson import BSON
from jose import jwt

from modely_excel_support import FactRouter, install_modely, parse_dataset
from shared.config import bootstrap
from shared.config.settings import get_settings
from shared.middleware import rate_limit_storage_deadline
from shared.middleware.internal_bypass import has_gateway_query_admission
from shared.middleware.rate_limiter import build_limiter
from src import router_client
from src.dax import auth_basic, xmla_server
from src.jdbc import server as jdbc


def _tenant_token(tenant: str) -> str:
    settings = get_settings()
    return jwt.encode(
        {"sub": "reader@example.com", "tenant_id": tenant},
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )


def _soap(body: str) -> str:
    return f"<Envelope><Body>{body}</Body></Envelope>"


def _jdbc_message(kind: bytes, payload: bytes = b"") -> bytes:
    return kind + struct.pack("!I", len(payload) + 4) + payload


_DISCOVER = _soap("<Discover><RequestType>DISCOVER_SCHEMA_ROWSETS</RequestType></Discover>")
_HANDSHAKE = _soap("<Execute><Command><Statement/></Command></Execute>")
_QUERY = _soap(
    '<Execute><Command><Statement>EVALUATE ROW("Result", [Revenue])</Statement></Command>'
    "<Properties><PropertyList><Catalog>sales</Catalog></PropertyList></Properties></Execute>"
)


@pytest.fixture
def tenant_query_allowance(monkeypatch):
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.enabled", True)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.per_minute", 1)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.retry_after_seconds", 17)
    monkeypatch.setattr(get_settings(), "RATE_LIMIT_STORAGE_URI", "")
    limiter = build_limiter()
    monkeypatch.setattr(router_client, "_query_ingress_limiter", limiter)
    monkeypatch.setattr(xmla_server, "validate_session_upstream", AsyncMock())
    return limiter


@pytest.fixture
def query_limit(monkeypatch, tenant_query_allowance):
    monkeypatch.setattr(xmla_server, "_resolve_model_id", AsyncMock(return_value=("m1", "p1", None, None)))
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="sales"))
    monkeypatch.setattr(xmla_server, "_tabular_table_name", AsyncMock(return_value="Sales"))
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(return_value=(
        [{"id": "measure", "name": "Revenue", "default_agg": "sum"}], [], [],
    )))
    monkeypatch.setattr(xmla_server, "execute_query", AsyncMock(return_value={"rows": [{"__b0": 7}]}))
    return tenant_query_allowance


def _assert_query_result(response: httpx.Response) -> None:
    assert response.status_code == 200, response.text
    rows = ET.fromstring(response.content).findall(".//{urn:schemas-microsoft-com:xml-analysis:rowset}row")
    assert [[cell.text for cell in row] for row in rows] == [["7"]], response.text


@pytest.mark.parametrize("prefix", ["", "/api/v1"])
@pytest.mark.parametrize("endpoint", [
    "/xmla", "/xmla/", "/xmla/msmdpump.dll", "/msmdpump.dll", "/xmla/acme",
])
async def test_xmla_addresses_charge_queries_after_basic_sign_in(monkeypatch, query_limit, prefix, endpoint):
    from src.main import app

    token = _tenant_token("acme")
    monkeypatch.setattr(auth_basic, "login_for_token", AsyncMock(return_value=token))
    monkeypatch.setattr(auth_basic, "login_discover", AsyncMock(return_value=token))
    monkeypatch.setattr(auth_basic, "validate_session_upstream", AsyncMock())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        path = prefix + endpoint
        auth = ("reader@example.com", "password")

        for body in (_HANDSHAKE, _DISCOVER):
            response = await client.post(path, content=body, auth=auth)
            assert response.status_code == 200
            assert "Fault" not in response.text

        _assert_query_result(await client.post(path, content=_QUERY, auth=auth))
        response = await client.post("/api/v1/xmla/", content=_QUERY, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "17"
        assert "Query rate limit exceeded" in response.text

        response = await client.post(path, content=_DISCOVER, auth=auth)
        assert response.status_code == 200
        assert "Fault" not in response.text


@pytest.mark.parametrize("extended", [False, True], ids=["simple", "extended"])
async def test_jdbc_and_xmla_share_the_tenant_query_allowance(monkeypatch, query_limit, extended):
    from src.main import app

    storage = query_limit.limiter.storage
    monkeypatch.setattr(query_limit.limiter, "storage", Mock(wraps=storage))
    execute_jdbc = AsyncMock(return_value={
        "columns": [{"name": "revenue", "type": "int4"}],
        "rows": [{"revenue": 7}],
    })
    monkeypatch.setattr(jdbc, "execute_query", execute_jdbc)
    connection = jdbc.PGWireServer()
    connection._tenant_slug = "acme"
    connection._jwt_token = _tenant_token("acme")
    connection._model_id = "m1"
    sql = "SELECT revenue FROM sales"

    if extended:
        reader = asyncio.StreamReader()
        reader.feed_data(b"".join((
            _jdbc_message(b"P", b"\x00" + sql.encode() + b"\x00\x00\x00"),
            _jdbc_message(b"B", b"\x00" * 8),  # Unnamed portal, no parameters or format codes.
            _jdbc_message(b"D", b"P\x00"),
            _jdbc_message(b"D", b"P\x00"),
            _jdbc_message(b"E", b"\x00" * 5),
            _jdbc_message(b"S"),
            _jdbc_message(b"X"),
        )))
        reader.feed_eof()
        writer = Mock(drain=AsyncMock())
        await connection._query_loop(reader, writer)
        frames = [call.args[0] for call in writer.write.call_args_list]
        errors = [frame for frame in frames if frame.startswith(b"E")]
        assert not errors, errors
        assert [frame[:1] for frame in frames] == [b"1", b"2", b"T", b"T", b"D", b"C", b"Z"]
        assert frames[2] == frames[3]
        assert frames[4].endswith(b"7")
        _, _, error = await connection._execute_for_extended(sql)
        assert error is not None and "Try again in 17 seconds" in error[0]
    else:
        writer = Mock(drain=AsyncMock())
        await connection._handle_query(sql, writer)
        frames = [call.args[0] for call in writer.write.call_args_list]
        assert any(frame.startswith(b"D") and frame.endswith(b"7") for frame in frames)
        writer.reset_mock()
        await connection._handle_query(sql, writer)
        frames = [call.args[0] for call in writer.write.call_args_list]
        assert any(frame.startswith(b"E") and b"Try again in 17 seconds" in frame for frame in frames)

    execute_jdbc.assert_awaited_once()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        blocked = await client.post("/api/v1/xmla/", content=_QUERY, headers={
            "Authorization": f"Bearer {connection._jwt_token}",
        })
        assert blocked.status_code == 429
        _assert_query_result(await client.post("/api/v1/xmla/", content=_QUERY, headers={
            "Authorization": f"Bearer {_tenant_token('another-tenant')}",
        }))


@pytest.mark.parametrize("protocol", ["jdbc-simple", "jdbc-extended", "xmla"])
@pytest.mark.parametrize("storage_failure", ["error", "late-exhaustion", "late-allowance"])
async def test_query_admission_requires_a_timely_storage_verdict(
    monkeypatch, query_limit, protocol, storage_failure,
):
    from src.main import app

    loop = asyncio.get_running_loop()
    started, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    storage = query_limit.limiter.storage
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(router_client, "_query_ingress_storage_slots", slots)

    def stalled_increment(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise AssertionError("Test did not release the query counter store")
        try:
            return storage.incr(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(finished.set)

    remote_storage = Mock(wraps=storage)
    monkeypatch.setattr(query_limit.limiter, "storage", remote_storage)
    jdbc_execute = AsyncMock(return_value={
        "columns": [{"name": "revenue", "type": "int4"}],
        "rows": [{"revenue": 7}],
    })
    monkeypatch.setattr(jdbc, "execute_query", jdbc_execute)
    connection = jdbc.PGWireServer()
    connection._tenant_slug = "acme"
    connection._jwt_token = _tenant_token("acme")
    connection._model_id = "m1"
    sql = "SELECT revenue FROM sales"
    auth = {"Authorization": f"Bearer {connection._jwt_token}"}

    if storage_failure == "late-exhaustion":
        await router_client.check_gateway_query_ingress("acme")
        remote_storage.incr.side_effect = stalled_increment
        monkeypatch.setattr(router_client, "_QUERY_INGRESS_STORAGE_TIMEOUT_SECONDS", 0.1)
    elif storage_failure == "late-allowance":
        remote_storage.incr.side_effect = stalled_increment
        storage_timeout = 5.0
        monkeypatch.setattr(router_client, "_QUERY_INGRESS_STORAGE_TIMEOUT_SECONDS", storage_timeout)
        loop_thread = threading.current_thread()
        start = loop.time()

        def storage_clock():
            if release.is_set():
                return start + storage_timeout + 1
            if threading.current_thread() is loop_thread:
                # Let the request arm its timeout before the store returns.
                # Advance only the storage clock so the timeout callback stays pending.
                loop.call_soon(release.set)
            return start

        monkeypatch.setattr(router_client, "time", SimpleNamespace(monotonic=storage_clock))
    else:
        remote_storage.incr.side_effect = OSError("Query counter store unavailable")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        async def assert_retryable_refusal():
            message = "Query admission is temporarily unavailable. Retry shortly."
            if protocol == "xmla":
                result = await client.post("/xmla", content=_QUERY, headers=auth)
                assert result.status_code == 503, result.text
                assert result.headers["Retry-After"] == "1"
                fault = ET.fromstring(result.content).find(".//{*}Fault")
                assert fault is not None and fault.findtext("{*}faultstring") == message
            elif protocol == "jdbc-extended":
                _, rows, error = await connection._execute_for_extended(sql)
                assert rows is None and error == (message, "57P03")
            else:
                writer = Mock(drain=AsyncMock())
                await connection._handle_query(sql, writer)
                frames = [call.args[0] for call in writer.write.call_args_list]
                assert any(
                    frame.startswith(b"E") and b"C57P03\x00" in frame
                    and message.encode() in frame for frame in frames
                ), frames

        if storage_failure == "error":
            await assert_retryable_refusal()
        else:
            query = asyncio.create_task(assert_retryable_refusal())
            try:
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.wait_for(query, 2)
                assert finished.is_set() == (storage_failure == "late-allowance")
            finally:
                release.set()
                await asyncio.wait_for(finished.wait(), 2)
                await asyncio.wait_for(slots.acquire(), 2)
                slots.release()

    jdbc_execute.assert_not_awaited()
    xmla_server.execute_query.assert_not_awaited()


async def _serve_mongodb_counter(reader, writer, hits):
    while header := await reader.read(16):
        header += await reader.readexactly(16 - len(header))
        length, request_id, _, opcode = struct.unpack("<iiii", header)
        message = await reader.readexactly(length - 16)
        if opcode == 2004:  # OP_QUERY handshake
            command = BSON(message[message.index(b"\x00", 4) + 9:]).decode()
            reply_opcode, reply_prefix = 1, struct.pack("<iqii", 0, 0, 0, 1)
        else:
            assert opcode == 2013  # OP_MSG
            command = BSON(message[5:]).decode()
            reply_opcode, reply_prefix = 2013, b"\x00" * 5
        reply = {"ok": 1}
        if "ismaster" in command or "hello" in command:
            reply.update(ismaster=True, minWireVersion=0, maxWireVersion=21)
        elif "findAndModify" in command:
            key = command["query"]["_id"]
            hits[key] += 1
            reply["value"] = {"count": hits[key]}
        else:
            assert "createIndexes" in command
        body = reply_prefix + BSON.encode(reply)
        writer.write(struct.pack("<iiii", 16 + len(body), 0, request_id, reply_opcode) + body)
        await writer.drain()


@pytest.mark.parametrize("scheme,stall", [
    (scheme, stall)
    for scheme in ("redis", "memcached")
    for stall in ("silent", "incomplete", "lookup")
] + [("mongodb", "lookup")])
async def test_unresponsive_query_store_workers_recover_for_both_protocols(
    monkeypatch, query_limit, scheme, stall,
):
    from src.main import app

    slots = asyncio.Semaphore(router_client._QUERY_INGRESS_STORAGE_WORKERS)
    monkeypatch.setattr(router_client, "_query_ingress_storage_slots", slots)
    connections = set()
    stalled = asyncio.Queue()
    disconnected = asyncio.Queue()
    responsive = False
    hits = Counter()
    reply_prefix = b":" if scheme == "redis" else b""

    async def serve_counter(reader, writer):
        connections.add(writer)
        try:
            if scheme == "mongodb":
                await _serve_mongodb_counter(reader, writer, hits)
                return
            while line := await reader.readline():
                if scheme == "redis":
                    args = []
                    for _ in range(int(line[1:])):
                        size = int((await reader.readline())[1:])
                        args.append((await reader.readexactly(size + 2))[:-2])
                    if args[0].upper() != b"EVALSHA":
                        writer.write(b"+OK\r\n")
                        await writer.drain()
                        continue
                    key, amount = args[3], args[5]
                else:
                    command, key, amount = line.split()
                    assert command == b"incr"
                if not responsive and stall != "lookup":
                    stalled.put_nowait(None)
                    if stall == "incomplete":
                        writer.write(reply_prefix + b"1")
                        while not reader.at_eof():
                            # Keep delivering parts of the reply within the driver's idle timeout.
                            try:
                                await asyncio.wait_for(reader.read(), 0.1)
                                break
                            except TimeoutError:
                                writer.write(b"0")
                                await writer.drain()
                    else:
                        await reader.read()
                    disconnected.put_nowait(None)
                    return
                hits[key] += int(amount)
                writer.write(reply_prefix + f"{hits[key]}\r\n".encode())
                await writer.drain()
        finally:
            connections.remove(writer)
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async def serve_lookup(reader, writer):
        connections.add(writer)
        try:
            if responsive:
                writer.write(b"1")
                await writer.drain()
            else:
                stalled.put_nowait(None)
                await reader.read()
                disconnected.put_nowait(None)
        finally:
            connections.remove(writer)
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve_counter, "127.0.0.1", 0)
    lookup_server = None
    checks = []
    mongo_storage = None
    try:
        port = server.sockets[0].getsockname()[1]
        host = "127.0.0.1"
        if stall == "lookup":
            host = "query-store.test"
            lookup_server = await asyncio.start_server(serve_lookup, "127.0.0.1", 0)
            lookup_address = lookup_server.sockets[0].getsockname()
            getaddrinfo = socket.getaddrinfo

            def lookup(name, port, family=0, type=0, proto=0, flags=0):
                if name == host:
                    # PyMongo's topology monitor must see the server so the worker
                    # proceeds to its own connection checkout and hostname lookup.
                    if scheme != "mongodb" or rate_limit_storage_deadline._deadline.get() is not None:
                        with socket.create_connection(lookup_address) as control:
                            control.recv(1)
                    name = "127.0.0.1"
                return getaddrinfo(name, port, family, type, proto, flags)

            # The gate is reachable from either the driver or its resolver process.
            monkeypatch.setattr(socket, "getaddrinfo", lookup)
            child_lookup = f"""\
import socket
import sys

if sys.argv[1] == {host!r}:
    with socket.create_connection({lookup_address!r}) as control:
        control.recv(1)
    sys.argv[1] = "127.0.0.1"
"""
            monkeypatch.setattr(
                rate_limit_storage_deadline, "_RESOLVER_SCRIPT",
                child_lookup + rate_limit_storage_deadline._RESOLVER_SCRIPT,
            )
        uri = f"{scheme}://{host}:{port}"
        if scheme == "redis":
            # Existing URI settings must not restore long waits or replay a charge.
            uri += "/1?protocol=2&socket_connect_timeout=30&socket_timeout=30&retry_on_timeout=true"
        elif scheme == "mongodb":
            uri += f"/?maxConnecting={router_client._QUERY_INGRESS_STORAGE_WORKERS}"
        monkeypatch.setattr(get_settings(), "RATE_LIMIT_STORAGE_URI", uri)
        limiter = build_limiter()
        monkeypatch.setattr(router_client, "_query_ingress_limiter", limiter)
        if scheme == "mongodb":
            mongo_storage = limiter.limiter.storage
        workers = router_client._QUERY_INGRESS_STORAGE_WORKERS
        if mongo_storage is not None:
            # Let limits create its lazy client before the other workers
            # check out connections from the same pool.
            checks.append(asyncio.create_task(router_client.check_gateway_query_ingress("stalled-0")))
            await asyncio.wait_for(stalled.get(), 2)
        first_worker = len(checks)
        checks.extend(
            asyncio.create_task(router_client.check_gateway_query_ingress(f"stalled-{index}"))
            for index in range(first_worker, workers)
        )
        for _ in range(first_worker, workers):
            await asyncio.wait_for(stalled.get(), 2)
        assert slots.locked()

        # All workers recover while the selected phase remains stalled.
        await asyncio.wait_for(asyncio.gather(*(slots.acquire() for _ in checks)), 2)
        failures = await asyncio.gather(*checks, return_exceptions=True)
        assert all(isinstance(failure, router_client.GatewayQueryAdmissionUnavailable) for failure in failures)
        for _ in checks:
            await asyncio.wait_for(disconnected.get(), 2)
        assert stalled.empty()
        responsive = True
        for _ in checks:
            slots.release()

        monkeypatch.setattr(jdbc, "execute_query", AsyncMock(return_value={
            "columns": [{"name": "revenue", "type": "int4"}],
            "rows": [{"revenue": 7}],
        }))
        connection = jdbc.PGWireServer()
        connection._tenant_slug = "acme"
        connection._jwt_token = _tenant_token("acme")
        connection._model_id = "m1"
        _, rows, error = await connection._execute_for_extended("SELECT revenue FROM sales")
        assert error is None
        assert rows == [["7"]]

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
            exhausted = await client.post("/xmla", content=_QUERY, headers={
                "Authorization": f"Bearer {connection._jwt_token}",
            })
            assert exhausted.status_code == 429
            assert exhausted.headers["Retry-After"] == "17"
            _assert_query_result(await client.post("/xmla", content=_QUERY, headers={
                "Authorization": f"Bearer {_tenant_token('another-tenant')}",
            }))
        assert sorted(hits.values()) == [1, 2]
    finally:
        server.close()
        if lookup_server is not None:
            lookup_server.close()
        for writer in connections.copy():
            writer.close()
        await asyncio.gather(*checks, return_exceptions=True)
        if mongo_storage is not None and mongo_storage._storage is not None:
            await asyncio.to_thread(mongo_storage._storage.close)
        await server.wait_closed()
        if lookup_server is not None:
            await lookup_server.wait_closed()


@pytest.mark.parametrize("extended", [False, True], ids=["simple", "extended"])
async def test_full_admission_workers_refuse_jdbc_and_xmla_queries(monkeypatch, query_limit, extended):
    from src.main import app

    await router_client.check_gateway_query_ingress("acme")
    loop = asyncio.get_running_loop()
    started = asyncio.Queue()
    release = threading.Event()
    storage = query_limit.limiter.storage

    def held_increment(*args, **kwargs):
        loop.call_soon_threadsafe(started.put_nowait, None)
        if not release.wait(5):
            raise AssertionError("Test did not release the query counter store")
        return storage.incr(*args, **kwargs)

    remote_storage = Mock(wraps=storage)
    remote_storage.incr.side_effect = held_increment
    monkeypatch.setattr(query_limit.limiter, "storage", remote_storage)
    worker_count = router_client._QUERY_INGRESS_STORAGE_WORKERS
    slots = asyncio.Semaphore(worker_count)
    monkeypatch.setattr(router_client, "_query_ingress_storage_slots", slots)

    jdbc_execute = AsyncMock()
    monkeypatch.setattr(jdbc, "execute_query", jdbc_execute)
    connection = jdbc.PGWireServer()
    connection._tenant_slug = "acme"
    connection._jwt_token = _tenant_token("acme")
    connection._model_id = "m1"
    sql = "SELECT revenue FROM sales"
    auth = {"Authorization": f"Bearer {connection._jwt_token}"}
    checks = [
        asyncio.create_task(router_client.check_gateway_query_ingress(f"other-tenant-{index}"))
        for index in range(worker_count)
    ]
    try:
        for _ in checks:
            await asyncio.wait_for(started.get(), 2)
        monkeypatch.setattr(router_client, "_QUERY_INGRESS_ADMISSION_TIMEOUT_SECONDS", 0.1)

        writer = Mock(drain=AsyncMock())
        jdbc_query = connection._execute_for_extended(sql) if extended else connection._handle_query(sql, writer)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
            jdbc_result, response = await asyncio.gather(jdbc_query, client.post("/xmla", content=_QUERY, headers=auth))

        assert response.status_code == 503
        assert response.headers["Retry-After"] == "1"
        if extended:
            _, rows, error = jdbc_result
            assert rows is None
            assert error == ("Query admission is temporarily unavailable. Retry shortly.", "57P03")
        else:
            frames = [call.args[0] for call in writer.write.call_args_list]
            assert any(frame.startswith(b"E") and b"C57P03\x00" in frame for frame in frames)
        jdbc_execute.assert_not_awaited()
        xmla_server.execute_query.assert_not_awaited()
        assert remote_storage.incr.call_count == worker_count
    finally:
        release.set()
        await asyncio.gather(*checks)
        for _ in checks:
            await asyncio.wait_for(slots.acquire(), 2)
        for _ in checks:
            slots.release()


@pytest.mark.parametrize("protocol", ["jdbc", "xmla"])
async def test_late_admission_worker_still_checks_the_tenant_allowance(monkeypatch, query_limit, protocol):
    from src.main import app

    await router_client.check_gateway_query_ingress("acme")
    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock_offset = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + clock_offset)
    slots = asyncio.Semaphore(0)
    acquire = slots.acquire
    waiting, checking = asyncio.Event(), asyncio.Event()
    finish_check = threading.Event()

    async def acquire_slot():
        waiting.set()
        await acquire()

    storage = query_limit.limiter.storage

    def check_allowance(*args, **kwargs):
        loop.call_soon_threadsafe(checking.set)
        if not finish_check.wait(5):
            raise AssertionError("Test did not release the query counter store")
        return storage.incr(*args, **kwargs)

    monkeypatch.setattr(slots, "acquire", acquire_slot)
    monkeypatch.setattr(router_client, "_query_ingress_storage_slots", slots)
    remote_storage = Mock(wraps=storage)
    remote_storage.incr.side_effect = check_allowance
    monkeypatch.setattr(query_limit.limiter, "storage", remote_storage)
    jdbc_execute = AsyncMock(return_value={
        "columns": [{"name": "revenue", "type": "int4"}],
        "rows": [{"revenue": 7}],
    })
    monkeypatch.setattr(jdbc, "execute_query", jdbc_execute)

    token = _tenant_token("acme")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        if protocol == "jdbc":
            connection = jdbc.PGWireServer()
            connection._tenant_slug = "acme"
            connection._jwt_token = token
            connection._model_id = "m1"
            request = connection._execute_for_extended("SELECT revenue FROM sales")
        else:
            request = client.post("/xmla", content=_QUERY, headers={"Authorization": f"Bearer {token}"})

        query = asyncio.create_task(request)
        capacity_granted = False
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            # Grant capacity late, then let storage respond after the admission deadline.
            clock_offset = 0.75
            slots.release()
            capacity_granted = True
            await asyncio.wait_for(checking.wait(), 2)
            clock_offset = 1.25
            elapsed = loop.create_future()
            loop.call_later(0, elapsed.set_result, None)
            await elapsed
            finish_check.set()
            result = await asyncio.wait_for(query, 2)

            if protocol == "jdbc":
                _, rows, error = result
                assert error == ("Query rate limit exceeded. Try again in 17 seconds.", "53400")
                assert rows is None
            else:
                assert result.status_code == 429
                assert result.headers["Retry-After"] == "17"
            jdbc_execute.assert_not_awaited()
            xmla_server.execute_query.assert_not_awaited()
        finally:
            finish_check.set()
            if not query.done():
                query.cancel()
                await asyncio.gather(query, return_exceptions=True)
            if capacity_granted:
                await asyncio.wait_for(acquire(), 2)


async def test_jdbc_can_cancel_a_query_while_it_waits_for_admission(monkeypatch):
    connection = jdbc.PGWireServer()
    connection._tenant_slug = "acme"
    connection._jwt_token = _tenant_token("acme")
    connection._model_id = "m1"
    waiting_for_admission = asyncio.Event()

    async def wait_for_admission(_tenant_id):
        waiting_for_admission.set()
        await asyncio.Future()

    monkeypatch.setattr(jdbc, "check_gateway_query_ingress", wait_for_admission)
    execute_query = AsyncMock()
    monkeypatch.setattr(jdbc, "execute_query", execute_query)
    cancel = asyncio.StreamReader()
    cancel.feed_data(struct.pack(
        "!IIII", 16, jdbc.proto.CANCEL_REQUEST_CODE, connection._pid, connection._cancel_secret,
    ))

    query = asyncio.create_task(connection._execute_for_extended("SELECT revenue FROM sales"))
    try:
        await asyncio.wait_for(waiting_for_admission.wait(), 2)
        await jdbc.PGWireServer()._run(cancel, Mock())
        _, rows, error = await asyncio.wait_for(asyncio.shield(query), 2)
        assert rows is None
        assert error == ("Query cancelled by client request.", "57014")
        execute_query.assert_not_awaited()
    finally:
        if not query.done():
            query.cancel()
            await query


async def test_nested_mdx_execution_uses_one_client_query_slot(monkeypatch, tenant_query_allowance):
    from src.main import app

    router = FactRouter([
        {"country_code": "DE", "channel_name": "Web", "base_amount": 4},
        {"country_code": "DE", "channel_name": "Shop", "base_amount": 8},
        {"country_code": "GB", "channel_name": "Web", "base_amount": 7},
    ])
    install_modely(monkeypatch, router)
    monkeypatch.setattr(xmla_server, "execute_query", router_client.execute_query)
    monkeypatch.setattr(router_client, "_query_rate_limit_per_minute", lambda: 10)
    monkeypatch.setattr(router_client, "_gw_rate_buckets", OrderedDict())
    mdx = _soap(
        "<Execute><Command><Statement>SELECT {[Measures].[base_amount]} ON 0, "
        "CrossJoin(Filter([Dimensions].[country_code].[country_code].Members, "
        "[Measures].[base_amount] &gt; 10), [Dimensions].[channel_name].Members) ON 1 "
        "FROM [modely]</Statement></Command>"
        "<Properties><PropertyList><Catalog>modely</Catalog><Format>Multidimensional</Format>"
        "<AxisFormat>TupleFormat</AxisFormat></PropertyList></Properties></Execute>"
    )
    headers = {
        "Authorization": f"Bearer {_tenant_token('acme')}",
        "Accept-Encoding": "identity",
    }

    async def router_transport(request):
        assert request.url.path == "/api/v1/execute"
        assert request.headers["Authorization"] == headers["Authorization"]
        if not has_gateway_query_admission(request.headers):
            return httpx.Response(429, json={"detail": "Independent query allowance exhausted."})
        body = json.loads(request.content)
        result = await router(sql=body["raw_query"], grouping_sets=body.get("grouping_sets"))
        return httpx.Response(200, json=result)

    async_client = httpx.AsyncClient
    async with async_client(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        monkeypatch.setattr(
            router_client.httpx, "AsyncClient",
            lambda **kwargs: async_client(transport=httpx.MockTransport(router_transport), **kwargs),
        )
        response = await client.post("/xmla", content=mdx, headers=headers)
        assert response.status_code == 200, response.text
        data = parse_dataset(response.text)
        assert data.fault is None, data.fault
        assert sorted(float(value) for value in data.cells.values()) == [4, 8]
        # The filter's member population, the cells, and the channel level's
        # members (an axis without NON EMPTY shows members with no data).
        assert len(router.sql) == 3

        blocked = await client.post("/xmla", content=mdx, headers=headers)
        assert blocked.status_code == 429
        assert "Query rate limit exceeded" in blocked.text
