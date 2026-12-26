"""In-memory XMLA session cache with periodic disk flush.

Holds each session's sign-in token, the tenant and immutable account ID that
owns it and the state the client defined in it (calculated members, private
views) in memory for fast lookups. On mutation the cache is marked dirty; a
background task flushes to disk every 60 seconds for crash recovery. At
gateway startup ``start()`` loads any existing disk file to restore sessions
across container restarts, and rewrites it at once when recovery removed
something from it (a plaintext token, an expired or unverifiable session).
If recovery or the required rewrite fails, the gateway refuses startup
and leaves the original file intact for retry.

Design choices:

- **In-memory primary, disk secondary.** Reads never hit disk after
  startup. Writes only touch disk on the periodic flush, reducing I/O
  from O(requests) to O(1/minute).
- **Dirty flag** — the flush is a no-op when nothing changed.
- **Single-writer asyncio lock** guards the in-memory dict and orders flushes.
- **Atomic write via tempfile + rename** on flush to prevent
  half-written files if the process is killed mid-save.
- **Fernet encryption** on the crash-recovery file (same key as
  credential encryption). Without a usable key the file is written without
  any token, and a token is read back only from an encrypted file, so a
  bearer token is never stored as plaintext on disk.
- **Sign-in and session state are separate.** A refused or expired token is
  dropped on its own; the session keeps its owner and the state the client
  defined, for the same principal's next sign-in. The session itself ends
  only with EndSession, its time-to-live, or the per-user session limit.
- **Bounded per user.** A new session beyond
  ``gateway.xmla_sessions_per_user_limit`` for one principal replaces that
  principal's least recently used session.
- **File permissions chmod'd to 0600** as defense-in-depth.
- **One idle-expiry rule.** Every operation that meets a session idle past
  the TTL ends it with its state; the flush sweeps the rest.

Deployment constraint (F-002-11)
--------------------------------
This store is **process-local**: the in-memory ``_cache`` and the per-instance
disk flush file belong to one gateway process. The gateway is deployed as a
single instance (one Cloud Run / VM gateway), so sessions resolve consistently.
Running two or more gateway replicas behind a load balancer would diverge:
session A created on replica 1 would not resolve on replica 2, and the flush
files would race. A shared session store (platform Postgres or Redis) is
required before the XMLA endpoint can be horizontally scaled — that needs new
infrastructure and is FLAGGED as infra-needs in
``docs/questions/questions_gateway-access-governance-infra.md``, not added here.
The blocking disk I/O on the periodic flush and shutdown flush is offloaded to
a worker thread (``asyncio.to_thread``) so it never stalls the event loop.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import tempfile
import time
from typing import Any, Callable, Optional

from cryptography.fernet import InvalidToken, MultiFernet

from shared.config.bootstrap import system_snapshot_get
from src.auth.base import tenant_account_owner, verify_jwt_token

logger = logging.getLogger(__name__)

_FLUSH_INTERVAL_SECONDS = 60

_lock = asyncio.Lock()
_cache: dict[str, dict] = {}
_loaded = False
_dirty = False
_flush_task: asyncio.Task | None = None


def _session_ttl_seconds() -> int:
    return int(system_snapshot_get("xmla.session_ttl_seconds"))


def _cache_path() -> str:
    env = os.environ.get("XMLA_SESSION_CACHE_PATH")
    if env:
        return env
    return str(system_snapshot_get("xmla.session_store_path"))


def _get_fernet() -> MultiFernet | None:
    """Return the rotation-aware credential Fernet, or None if unconfigured.

    Encrypts under the current key and decrypts under the current or any
    previous key (F-014-03), so the crash-recovery file survives a key
    rotation window instead of being discarded on key mismatch.
    """
    try:
        from shared.config.settings import get_settings
        from shared.security.credential_crypto import get_credential_fernet
        key = get_settings().CREDENTIAL_ENCRYPTION_KEY
        if key and key != "CHANGE_ME_generate_with_fernet":
            return get_credential_fernet()
    except Exception:
        pass
    return None


def _load_from_disk() -> None:
    """Load an absent file as empty and sanitise successfully decoded sessions.

    Startup and lazy access both retry failed reads on the next call. Only
    publish the recovered cache and mark changes after inspecting the file.
    """
    global _loaded
    path = _cache_path()
    try:
        try:
            cache_file = open(path, "rb")
        except FileNotFoundError:
            _cache.clear()
            _loaded = True
            return
        with cache_file:
            raw = cache_file.read()
    except OSError:
        raise RuntimeError(
            f"Cannot read XMLA session file {path}. Restore read access and retry."
        ) from None

    encrypted = bool(raw) and raw.lstrip()[:1] not in (b"{", b"[")
    if encrypted:
        fernet = _get_fernet()
        try:
            if fernet is None:
                raise InvalidToken
            raw = fernet.decrypt(raw)
        except InvalidToken:
            raise RuntimeError(
                f"Cannot decrypt XMLA session file {path} with the configured keys. "
                "Restore the current or previous encryption key and retry."
            ) from None
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        raise RuntimeError(
            f"Cannot parse XMLA session file {path}. Restore valid session data and retry."
        ) from None

    cleaned = {}
    if isinstance(data, dict):
        now = time.time()
        ttl = _session_ttl_seconds()
        for sid, entry in data.items():
            if not isinstance(entry, dict):
                continue
            try:
                live = now - float(entry.get("last_used_at", 0)) < ttl
            except (TypeError, ValueError, OverflowError):
                continue
            if not live:
                continue
            owner = _recover_owner(entry)
            if owner is None:
                continue
            recovered = {key: value for key, value in entry.items() if key != "principal"}
            recovered["account_owner"] = list(owner)
            if not encrypted:
                # A signed plaintext token can prove ownership but never signs in.
                recovered.pop("token", None)
            cleaned[sid] = recovered
    _cache.clear()
    _cache.update(cleaned)
    if cleaned != data:
        _mark_dirty()
    _loaded = True


def _save_to_disk() -> bool:
    path = _cache_path()
    now = time.time()
    live = {
        sid: entry
        for sid, entry in _cache.items()
        if (now - float(entry.get("last_used_at", 0))) < _session_ttl_seconds()
    }
    _cache.clear()
    _cache.update(live)
    try:
        dirpath = os.path.dirname(path) or "."
        os.makedirs(dirpath, exist_ok=True)
        fernet = _get_fernet()
        if fernet:
            payload = fernet.encrypt(json.dumps(_cache).encode("utf-8"))
        else:
            # Without a key no bearer token reaches the disk: the sessions
            # keep their owner and state, and sign in again after a restart.
            payload = json.dumps({
                sid: {key: value for key, value in entry.items() if key != "token"}
                for sid, entry in _cache.items()
            }).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".xmla_sessions.", dir=dirpath)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception as exc:
        logger.warning("Failed to persist xmla session cache to %s: %s", path, exc)
        return False
    return True


def _mark_dirty() -> None:
    global _dirty
    _dirty = True


async def _periodic_flush() -> None:
    """Background loop: flush to disk every interval when dirty."""
    while True:
        await asyncio.sleep(_FLUSH_INTERVAL_SECONDS)
        await flush_now()


def _ensure_flush_task() -> None:
    """Start the background flush task on the running loop if it has none."""
    global _flush_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _flush_task is None or _flush_task.done() or _flush_task.get_loop() is not loop:
        _flush_task = loop.create_task(_periodic_flush())


def _ensure_loaded() -> None:
    if not _loaded:
        _load_from_disk()
    _ensure_flush_task()


async def _flush_locked() -> None:
    """Write the cache when it changed. Caller holds ``_lock``.

    F-002-11: the blocking write runs in a worker thread so it never stalls
    the event loop that also serves XMLA requests.
    """
    global _dirty
    if _dirty and await asyncio.to_thread(_save_to_disk):
        _dirty = False


async def start() -> None:
    """Recover the session file at gateway startup, then start the periodic flush.

    A failed read or decryption refuses startup without authorising a write.
    A retry reads the file again. After successful recovery, removal of plaintext
    tokens, expired sessions and unverifiable owners must reach disk before
    serving. If that write fails, a retry persists the already cleaned cache.
    """
    async with _lock:
        if not _loaded:
            _load_from_disk()
        await _flush_locked()
        if _dirty:
            raise RuntimeError(
                f"The XMLA session file {_cache_path()} could not be rewritten at "
                "gateway startup and may still hold a sign-in token in plaintext. "
                "Make its folder writable, or delete the file, then start the "
                "gateway again.")
        _ensure_flush_task()


def _live_entry(session_id: str, now: float) -> dict | None:
    """Return the session's entry, ending it first when it is idle past the TTL.

    Caller holds ``_lock``. Idle expiry ends the session and the state the
    client defined in it, whichever operation meets it first.
    """
    entry = _cache.get(session_id)
    if entry is None:
        return None
    if now - float(entry.get("last_used_at", 0)) >= _session_ttl_seconds():
        del _cache[session_id]
        _mark_dirty()
        return None
    return entry


async def get(session_id: str) -> Optional[str]:
    """Return the cached token for ``session_id``, or None."""
    if not session_id:
        return None
    async with _lock:
        _ensure_loaded()
        now = time.time()
        entry = _live_entry(session_id, now)
        if entry is None:
            return None
        if not entry.get("token"):
            # Signed out: only a new sign-in of its owner resumes it.
            return None
        entry["last_used_at"] = now
        _mark_dirty()
        return entry.get("token")


def _recover_owner(entry: dict) -> tuple[str, str] | None:
    """Read current ownership or verify the original token of a legacy session."""
    if "account_owner" in entry:
        recorded = entry["account_owner"]
        if isinstance(recorded, list) and len(recorded) == 2:
            return tenant_account_owner(*recorded)
        return None

    token = entry.get("token")
    if not isinstance(token, str):
        return None
    try:
        identity = verify_jwt_token(token, verify_expiration=False)
    except ValueError:
        return None
    if "principal" in entry and entry["principal"] != [identity.tenant_id, identity.sub]:
        return None
    return identity.account_owner


def _sessions_per_user_limit() -> int:
    return int(system_snapshot_get("gateway.xmla_sessions_per_user_limit"))


def _make_room_for(principal: tuple[str, str]) -> None:
    """Drop the principal's least recently used sessions above its limit.

    Caller holds ``_lock`` and is about to add one session for ``principal``.
    """
    owned = sorted(
        (float(entry.get("last_used_at", 0)), sid)
        for sid, entry in _cache.items()
        if tuple(entry["account_owner"]) == principal
    )
    for _last_used, sid in owned[: max(0, len(owned) - _sessions_per_user_limit() + 1)]:
        _cache.pop(sid, None)


async def put(session_id: str, token: str, *, principal: tuple[str, str]) -> bool:
    """Refresh a session atomically, retaining its authenticated principal.

    Admission supplies the already authenticated tenant and account ID. A session
    belongs to the principal that first signed in to it; False leaves another
    principal's session, its token and declarations untouched.
    """
    if not session_id or not token:
        return False
    async with _lock:
        _ensure_loaded()
        now = time.time()
        previous = _live_entry(session_id, now)
        if previous is not None and tuple(previous["account_owner"]) != principal:
            return False
        if previous is None:
            _make_room_for(principal)
        # Keep what a live session has accumulated besides its token (state).
        entry = _cache.setdefault(session_id, {})
        entry["token"] = token
        entry["account_owner"] = list(principal)
        entry["last_used_at"] = now
        _mark_dirty()
        return True


async def drop_token(session_id: str, token: str) -> None:
    """Forget the session's sign-in when ``token`` is the one it holds.

    A refused or expired token ends the sign-in only: the session keeps its
    owner and the state the client defined in it, and its owner's next
    sign-in on the same session resumes them. The rejected token must match
    the token the session currently holds.
    """
    if not session_id or not token:
        return
    async with _lock:
        _ensure_loaded()
        entry = _live_entry(session_id, time.time())
        if entry is not None and entry.get("token") == token:
            del entry["token"]
            _mark_dirty()


async def get_state(session_id: str, key: str) -> Any:
    """Return the JSON value stored under ``key`` for a live session, or None."""
    if not session_id:
        return None
    async with _lock:
        _ensure_loaded()
        entry = _live_entry(session_id, time.time())
        if entry is None:
            return None
        return copy.deepcopy((entry.get("state") or {}).get(key))


async def set_state(session_id: str, key: str, value: Any) -> bool:
    """Store a JSON value under ``key`` for a live session.

    The value lives and expires with the session and is flushed with it.
    Returns False when the session does not exist.
    """
    if not session_id:
        return False
    async with _lock:
        _ensure_loaded()
        entry = _live_entry(session_id, time.time())
        if entry is None:
            return False
        entry.setdefault("state", {})[key] = copy.deepcopy(value)
        _mark_dirty()
        return True


async def update_state(session_id: str, key: str, update: Callable[[Any], Any]) -> bool:
    """Replace the JSON value under ``key`` with ``update(current)`` atomically.

    ``update`` receives a copy of the stored value (None when absent) and runs
    under the session lock, so two statements of one session cannot lose each
    other's change or pass a limit together. An exception from ``update``
    leaves the value unchanged and propagates. False when the session does not
    exist or has expired.
    """
    if not session_id:
        return False
    async with _lock:
        _ensure_loaded()
        entry = _live_entry(session_id, time.time())
        if entry is None:
            return False
        value = update(copy.deepcopy((entry.get("state") or {}).get(key)))
        entry.setdefault("state", {})[key] = value
        _mark_dirty()
        return True


async def set_state_entry(
    session_id: str, key: str, name: str, value: Any, *, max_entries: int = 0,
) -> bool:
    """Replace one entry of a session's JSON mapping atomically.

    Separate CREATE SESSION CUBE commands may arrive together. Updating their
    common mapping by get/modify/set would let one command erase the other.
    The existing session lock owns this mutation, expiration and persistence.
    """
    if not session_id:
        return False
    async with _lock:
        _ensure_loaded()
        entry = _live_entry(session_id, time.time())
        if entry is None:
            return False
        mapping = entry.setdefault("state", {}).setdefault(key, {})
        if max_entries > 0 and name not in mapping and len(mapping) >= max_entries:
            raise OverflowError(max_entries)
        mapping[name] = copy.deepcopy(value)
        _mark_dirty()
        return True


async def delete_state_entry(session_id: str, key: str, name: str) -> bool:
    """Remove one entry of a session's JSON mapping; False when it was absent."""
    if not session_id:
        return False
    async with _lock:
        _ensure_loaded()
        entry = _live_entry(session_id, time.time())
        if entry is None:
            return False
        mapping = (entry.get("state") or {}).get(key) or {}
        if name not in mapping:
            return False
        del mapping[name]
        _mark_dirty()
        return True


async def delete(session_id: str) -> None:
    if not session_id:
        return
    async with _lock:
        _ensure_loaded()
        if session_id in _cache:
            _cache.pop(session_id, None)
            _mark_dirty()


async def contains(session_id: str) -> bool:
    """Return True iff the session exists and is not expired.

    Does not refresh ``last_used_at``. Use ``get`` when you want the TTL
    refresh side effect.
    """
    if not session_id:
        return False
    async with _lock:
        _ensure_loaded()
        return _live_entry(session_id, time.time()) is not None


async def size() -> int:
    async with _lock:
        _ensure_loaded()
        return len(_cache)


async def flush_now() -> None:
    """Force an immediate flush."""
    async with _lock:
        await _flush_locked()


async def stop() -> None:
    """End the periodic flush started by ``start`` and write what changed.

    Used at gateway shutdown.
    """
    global _flush_task
    async with _lock:
        # Under the lock the periodic flush is sleeping or waiting for the
        # lock, never in the middle of a write, when it is cancelled.
        task, _flush_task = _flush_task, None
        own = task is not None and task.get_loop() is asyncio.get_running_loop()
        if own:
            task.cancel()
        await _flush_locked()
    if own:
        await asyncio.gather(task, return_exceptions=True)


def _reset_for_tests() -> None:
    """Test helper — clears memory state and forces a reload next
    call. Do not use from production code."""
    global _loaded, _dirty, _flush_task
    _cache.clear()
    _loaded = False
    _dirty = False
    if _flush_task and not _flush_task.done():
        _flush_task.cancel()
    _flush_task = None
