"""Diagnostic capture of complete XMLA request and response bodies.

Off unless ``DEBUG_XMLA_CAPTURE_DIR`` names a dedicated directory and the
gateway has the explicit ``TESSALLITE_DEV_UNLIMITED=true`` development posture.
``DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES`` and ``DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES``
must be positive integers, with the file limit no larger than the total limit.
Set these in the development gateway's environment/.env, never a licensed stack.

Bodies are kept whole or skipped, so wire faults can be compared byte for byte.
On a POSIX filesystem the directory is 0700 and capture files are 0600; oldest
captures are removed to stay within the total limit. The files are the durable
authority: each write reconciles old captures, including after a restart or a
lowered limit. A nonblocking directory lock serialises threads/processes that
share this directory; the OS releases it on exit. Contention skips capture.
This private development directory may contain bodies from multiple tenants;
it is operator-only, never a query result or a source of security decisions.
"""
from __future__ import annotations

import itertools
import logging
import os
import re
import stat
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_seq = itertools.count(1)
# XML 1.0 forbids C0 controls other than tab, newline and carriage return.
_ILLEGAL = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# Read both the original sequence/time names and the process-unique names.
_CAPTURE_NAME = re.compile(r"(?:\d{6,}-\d{6}|\d+-\d+-\d{6,})-(?:request|response)\.xml\Z")


def _write_capture(directory: str, kind: str, body: bytes, file_limit: int, total_limit: int) -> str:
    import fcntl

    path = Path(directory)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(directory_fd, 0o700)
        fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        captures = []
        for name in os.listdir(directory_fd):
            if not _CAPTURE_NAME.fullmatch(name):
                continue
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OSError("capture entry is not a private regular file")
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            if info.st_size > file_limit:
                os.unlink(name, dir_fd=directory_fd)
            else:
                # Count an empty legacy file as one byte to bound file count too.
                captures.append((info.st_mtime_ns, name, max(1, info.st_size)))
        total = sum(size for _, _, size in captures)
        for _, name, size in sorted(captures):
            if total + len(body) <= total_limit:
                break
            os.unlink(name, dir_fd=directory_fd)
            total -= size

        name = f"{time.time_ns()}-{os.getpid()}-{next(_seq):06d}-{kind}.xml"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
        try:
            with os.fdopen(fd, "wb") as output:
                os.fchmod(output.fileno(), 0o600)
                output.write(body)
        except OSError:
            os.unlink(name, dir_fd=directory_fd)
            raise
        return name
    finally:
        os.close(directory_fd)


def capture(kind: str, body: bytes, session_id: str = "") -> None:
    directory = os.environ.get("DEBUG_XMLA_CAPTURE_DIR")
    if not directory:
        return
    if os.environ.get("TESSALLITE_DEV_UNLIMITED", "").strip().lower() not in ("1", "true"):
        logger.warning("xmla capture requires the explicit development posture")
        return
    if os.name != "posix":
        logger.warning("xmla capture requires a POSIX filesystem with private modes and directory locks")
        return
    try:
        file_limit = int(os.environ.get("DEBUG_XMLA_CAPTURE_MAX_FILE_BYTES", "0"))
        total_limit = int(os.environ.get("DEBUG_XMLA_CAPTURE_MAX_TOTAL_BYTES", "0"))
    except ValueError:
        logger.warning("xmla capture requires integer byte limits")
        return
    if not 0 < file_limit <= total_limit:
        logger.warning("xmla capture requires positive byte limits with file <= total")
        return
    if kind not in ("request", "response") or not body:
        return
    if len(body) > file_limit:
        logger.warning("xmla capture skipped a body exceeding its per-file byte limit")
        return
    try:
        name = _write_capture(directory, kind, body, file_limit, total_limit)
        count = 0
        positions = []
        for match in _ILLEGAL.finditer(body):
            count += 1
            if len(positions) < 10:
                positions.append(match.start())
        if count:
            logger.warning(
                "xmla capture %s: %d illegal control bytes at %s (session=%s)",
                name, count, positions, session_id,
            )
    except OSError as exc:
        logger.warning("xmla capture failed: %s", exc)
