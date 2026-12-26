"""Development XMLA captures stay private, complete and within configured bounds."""
import logging
import multiprocessing
import os
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.dax import xmla_capture


@pytest.fixture(autouse=True)
def capture_environment(monkeypatch):
    monkeypatch.delenv("DEBUG_XMLA_CAPTURE_DIR", raising=False)
    monkeypatch.setenv("TESSALLITE_DEV_UNLIMITED", "true")
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES", "16384")
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES", "32768")


def test_capture_is_off_without_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("DEBUG_XMLA_CAPTURE_DIR", raising=False)
    xmla_capture.capture("request", b"<x/>")
    assert list(tmp_path.iterdir()) == []


def test_capture_writes_whole_body_and_flags_control_bytes(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(tmp_path))
    body = b"<Statement>[modely" + b"\x12" + b"]</Statement>" + b"a" * 9000
    with caplog.at_level(logging.WARNING, logger="src.dax.xmla_capture"):
        xmla_capture.capture("request", body, "S1")
    files = list(tmp_path.iterdir())
    assert len(files) == 1 and files[0].name.endswith("-request.xml")
    assert files[0].read_bytes() == body
    assert "illegal control bytes at [18]" in caplog.text


def test_clean_body_logs_no_warning(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(tmp_path))
    with caplog.at_level(logging.WARNING, logger="src.dax.xmla_capture"):
        xmla_capture.capture("response", b"<a>\t\r\n</a>")
    assert caplog.text == ""


def test_a_soap_fault_is_captured_as_a_response(tmp_path, monkeypatch):
    """A fault is a final response; an uncaptured fault hid a refused DROP (Bug-11501)."""
    from src.dax.xmla_server import _soap_fault

    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(tmp_path))
    _soap_fault("The session cube [x] does not exist in this session.", "Client")
    files = list(tmp_path.iterdir())
    assert len(files) == 1 and files[0].name.endswith("-response.xml")
    assert b"does not exist in this session" in files[0].read_bytes()


@pytest.mark.parametrize("development", [None, "", "false", "0"])
def test_capture_refuses_a_directory_outside_development(tmp_path, monkeypatch, development):
    """Bug-11800: setting a directory alone must never enable production capture."""
    if development is None:
        monkeypatch.delenv("TESSALLITE_DEV_UNLIMITED", raising=False)
    else:
        monkeypatch.setenv("TESSALLITE_DEV_UNLIMITED", development)
    path = tmp_path / "captures"
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(path))
    xmla_capture.capture("request", b"<x/>")
    assert not path.exists()


@pytest.mark.parametrize("existing", [False, True])
def test_capture_permissions_are_private_even_with_a_permissive_umask(tmp_path, monkeypatch, existing):
    path = tmp_path / "captures"
    if existing:
        path.mkdir(mode=0o777)
        path.chmod(0o777)
        old = path / "000001-000001-response.xml"
        old.write_bytes(b"<old/>")
        old.chmod(0o644)
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(path))
    previous_umask = os.umask(0)
    try:
        xmla_capture.capture("response", b"<new/>")
    finally:
        os.umask(previous_umask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    files = list(path.iterdir())
    assert len(files) == (2 if existing else 1)
    assert all(stat.S_IMODE(file.stat().st_mode) == 0o600 for file in files)


@pytest.mark.parametrize("file_limit,total_limit", [
    (None, "10"), ("10", None), ("invalid", "10"), ("10", "invalid"),
    ("0", "10"), ("10", "0"), ("-1", "10"), ("11", "10"),
])
def test_capture_requires_positive_consistent_byte_limits(tmp_path, monkeypatch, file_limit, total_limit):
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(tmp_path / "captures"))
    for key, value in {
        "DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES": file_limit,
        "DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES": total_limit,
    }.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    xmla_capture.capture("request", b"<x/>")
    assert list(tmp_path.iterdir()) == []


def test_an_oversized_body_is_skipped_whole_without_evicting_captures(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES", "4")
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES", "8")
    xmla_capture.capture("request", b"<a/>")
    xmla_capture.capture("response", b"<oversized/>")
    assert [file.read_bytes() for file in tmp_path.iterdir()] == [b"<a/>"]


def test_capture_rotates_oldest_bodies_to_stay_within_the_total_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES", "4")
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES", "8")
    for body in (b"<a/>", b"<b/>", b"<c/>"):
        xmla_capture.capture("response", body)
    files = list(tmp_path.iterdir())
    assert {file.read_bytes() for file in files} == {b"<b/>", b"<c/>"}
    assert sum(file.stat().st_size for file in files) <= 8


def test_capture_reconciles_older_files_with_lower_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(tmp_path))
    old = tmp_path / "000001-000001-response.xml"
    old.write_bytes(b"<oversized/>")
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES", "4")
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES", "8")
    xmla_capture.capture("response", b"<a/>")
    assert not old.exists()
    assert [file.read_bytes() for file in tmp_path.iterdir()] == [b"<a/>"]


def test_capture_does_not_follow_a_directory_symlink(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    path = tmp_path / "captures"
    path.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(path))
    xmla_capture.capture("request", b"<x/>")
    assert list(target.iterdir()) == []
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_capture_io_failure_does_not_break_a_query(tmp_path, monkeypatch):
    path = tmp_path / "not-a-directory"
    path.write_bytes(b"existing")
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(path))
    xmla_capture.capture("request", b"<x/>")
    assert path.read_bytes() == b"existing"


def test_capture_remains_bounded_with_concurrent_writers(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES", "4")
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES", "8")
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: xmla_capture.capture("response", b"<x/>"), range(40)))
    files = list(tmp_path.iterdir())
    assert 1 <= len(files) <= 2
    assert all(file.read_bytes() == b"<x/>" for file in files)
    assert sum(file.stat().st_size for file in files) <= 8


def _capture_in_process(start):
    start.wait(timeout=10)
    for _ in range(20):
        xmla_capture.capture("response", b"<x/>")


def test_capture_directory_budget_is_shared_by_gateway_processes(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES", "4")
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES", "8")
    context = multiprocessing.get_context("fork")
    start = context.Event()
    processes = [context.Process(target=_capture_in_process, args=(start,)) for _ in range(4)]
    try:
        for process in processes:
            process.start()
        start.set()
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
    files = list(tmp_path.iterdir())
    assert 1 <= len(files) <= 2
    assert all(file.read_bytes() == b"<x/>" for file in files)
    assert sum(file.stat().st_size for file in files) <= 8


@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_capture_refuses_linked_capture_files(tmp_path, monkeypatch, link_kind):
    path = tmp_path / "captures"
    path.mkdir()
    target = tmp_path / "target"
    target.write_bytes(b"unrelated")
    target.chmod(0o644)
    link = path / "000001-000001-response.xml"
    if link_kind == "symlink":
        link.symlink_to(target)
    else:
        link.hardlink_to(target)
    monkeypatch.setenv("DEBUG_XMLA_CAPTURE_DIR", str(path))
    xmla_capture.capture("response", b"<new/>")
    assert list(path.iterdir()) == [link]
    assert target.read_bytes() == b"unrelated"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
