#!/usr/bin/env python3
"""Clockify Control backend bridge for the io.github.abdulrahmanhr.clockify Omarchy plugin.

Every subcommand prints exactly one JSON object on stdout and exits 0 so the
QML layer has a single structured shape to parse; only a command line that
cannot be parsed exits 2, with the usual usage message on stderr as well.
Credentials are never passed via argv; they are read from
~/.config/omarchy/clockify.json (mode 0600), $CLOCKIFY_API_KEY, stdin (for
set-key), or read-only from Clockify Desktop's active access session only after
explicit user opt-in via connect-desktop.
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import csv
import fcntl
import functools
import glob
import hashlib
import http.client
import json
import math
import os
import re
import socket
import ssl
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic

HOST = "api.clockify.me"
API_PATH = "/api/v1"
USER_AGENT_PRODUCT = "omarchy-clockify"
TIMEOUT = 6
DEADLINE = 26
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
PAGE_SIZE = 200
PAGE_LIMIT = 5
MAX_ENTRY_DAYS = 365
INCREMENTAL_SYNC_DAYS = 14
MAX_RECENT_ENTRIES = 500
MAX_TASK_PROJECTS = 40
CACHE_VERSION = 1
QUOTA_WINDOW_SEC = 3600
DEFAULT_HOURLY_LIMIT = 30
# How long a workspace switch / key change / Clear Key waits for an in-flight replay (which holds the
# sync lock across each request it sends) before failing visibly with nothing changed.
TRANSITION_LOCK_TIMEOUT = 20
# How long a user-started write (start/stop/edit/delete/...) waits for the same lock. No watchdog
# kills helper processes (Service.qml has none), so both waits end in a visible error, not a hang.
MUTATION_LOCK_TIMEOUT = 20
SYNC_BUSY_MSG = (
    "Queued changes are still being sent to Clockify — nothing was changed; try again in a moment"
)
ACCOUNT_CHANGED_REPLAY_MSG = (
    "The Clockify account or workspace changed before these queued changes were sent — nothing more was sent"
)
ACCOUNT_CHANGED_WRITE_MSG = (
    "The Clockify account or workspace changed before this request was sent — nothing was sent"
)


class ApiError(Exception):
    """A Clockify call that failed in a way worth showing the user."""

    fields = {}  # more payload fields a subclass gives main() beside the error

    def __init__(self, message, code=0, retry_after=0, ambiguous=False):
        super().__init__(message)
        self.code = code
        self.retry_after = int(retry_after or 0)
        self.ambiguous = bool(ambiguous)


class UsageError(ApiError):
    """The command line could not be parsed (unknown option, bad number, value not allowed)."""

    def __init__(self, message, exit_status=2):
        super().__init__(message)
        self.exit_status = exit_status


class PendingStoreError(ApiError):
    """The local queue file (pending.json) could not be written or removed. Never swallowed: what
    is in that file is what gets synced, so callers must not report success."""


class DamagedQueueError(PendingStoreError):
    """The local queue file can be read but is not a valid queue."""


class WorkspaceSwitchBlocked(ApiError):
    """A workspace switch that would delete unsent changes the user has not confirmed deleting. Its
    fields are what is needed to ask for that confirmation."""

    TOKEN_FIELD = "workspaceSwitchToken"

    def __init__(self, message, target, count, token):
        super().__init__(message, 409)
        self.fields = {"workspaceSwitchBlocked": True, "workspaceSwitchTarget": target,
                       "workspaceSwitchPendingCount": count, self.TOKEN_FIELD: token}


class AccountChangeBlocked(ApiError):
    """The same for a command that changes the credential (set-key, connect-desktop, clear-key)."""

    TOKEN_FIELD = "accountChangeToken"

    def __init__(self, message, command, count, token):
        super().__init__(message, 409)
        self.fields = {"accountChangeBlocked": command, "accountChangePendingCount": count, self.TOKEN_FIELD: token}


class SwitchedWorkspaceNotLoaded(ApiError):
    """The switch to a workspace, or to a new credential's account, was committed, then loading it
    failed with cause. what says both; known are payload fields known about the new account."""

    def __init__(self, cause, what, ws_id, **known):
        super().__init__("%s could not be loaded: %s" % (what, str(cause) or cause.__class__.__name__),
                         getattr(cause, "code", None), retry_after=getattr(cause, "retry_after", 0))
        self.fields = dict({k: v for k, v in known.items() if v}, workspaceSwitched=True, workspaceId=ws_id)


class AutomationSkipped(ApiError):
    """An automatic start or stop meant for another account or workspace than the one in use. Raised
    before anything was sent that changes something, replayed or queued."""

    fields = {"automationSkipped": True}

    def __init__(self):
        super().__init__("The account or workspace changed — the automatic timer change was skipped", 409)


class TimerAlreadyRunning(ApiError):
    """start --only-if-idle found a running timer. entry is it as Clockify returned it, or None for
    a timer that so far runs only in the local queue."""

    def __init__(self, entry=None):
        super().__init__("A timer is already running — Pomodoro left it alone", 409)
        self.entry = entry


class Identity:
    """Authenticated user and active workspace."""

    def __init__(self, user_id, workspace_id, user_name, user_email="", week_start=""):
        self.user_id = user_id
        self.workspace_id = workspace_id
        self.user_name = user_name
        self.user_email = user_email
        self.week_start = week_start


# ----------------------------------------------------------------- config & cache

def _xdg_omarchy_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "omarchy"


def config_path():
    return _xdg_omarchy_dir() / "clockify.json"


def cache_path():
    return _xdg_omarchy_dir() / "clockify-cache.json"


def quota_path():
    return _xdg_omarchy_dir() / "clockify-quota.json"


def pending_path():
    return _xdg_omarchy_dir() / "clockify-pending.json"


def confirmed_ids_path():
    return _xdg_omarchy_dir() / "clockify-confirmed-ids.json"


def transition_manifest_path():
    return _xdg_omarchy_dir() / "clockify-transition.json"


TRANSITION_ARCHIVE_SUFFIX = ".transition-archive"
SET_ASIDE_SUFFIX = ".set-aside"


def set_aside_manifest_path():
    return _xdg_omarchy_dir() / "clockify-set-aside.json"


def set_aside_op_path():
    """Journal of a Discard / Restore of the set-aside queue the user approved: written durably
    before the first step, removed (and that removal fsynced) only after every step is durable."""
    return _xdg_omarchy_dir() / "clockify-set-aside-op.json"


CLEAR_BLOCK_NAME = "clockify-clear-blocked.json"


def clear_block_paths():
    """Copies of the "Clear failed, do not send" marker: the persistent state dir (survives a
    reboot) and the runtime dir (separate from pending.json's directory). Both are written; the
    block is active if either copy is present and valid."""
    paths = [_xdg_omarchy_dir() / CLEAR_BLOCK_NAME]
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and Path(runtime) / CLEAR_BLOCK_NAME not in paths:
        paths.append(Path(runtime) / CLEAR_BLOCK_NAME)
    return paths


def clockify_desktop_leveldb_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "Clockify" / "Local Storage" / "leveldb"


MIB = 1024 * 1024
# Size caps for this helper's own state files (real files are a few hundred bytes to a few hundred
# KiB; the cache holds the loaded entry range). A file above its cap is refused, never read whole.
STATE_FILE_CAPS = {
    "clockify.json": 1 * MIB,
    "clockify-pending.json": 16 * MIB,
    "clockify-cache.json": 32 * MIB,
}
DEFAULT_STATE_FILE_CAP = 1 * MIB
DESKTOP_STORAGE_FILE_CAP = 64 * MIB


class StateFileError(ApiError):
    """A state file exists but is not a regular file, is too large, or cannot be opened. The file
    is left exactly as it is, and it is never treated as missing."""


def _state_cap(path):
    name = Path(path).name
    for suffix in (TRANSITION_ARCHIVE_SUFFIX, SET_ASIDE_SUFFIX):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return STATE_FILE_CAPS.get(name, DEFAULT_STATE_FILE_CAP)


def _open_state_file(path, cap):
    """Open path for a bounded read without blocking or following links (O_NOFOLLOW, O_NONBLOCK, so
    a FIFO or device never hangs the helper), require a regular file within cap bytes. Returns the
    descriptor, or None if the file does not exist. Raises StateFileError otherwise."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == 40 or os.path.islink(path):
            raise StateFileError("%s is a symbolic link; it was not read (replace it with a regular file)" % path, 0) from error
        raise StateFileError("%s cannot be opened (%s); it was left as it is" % (path, error.strerror or error), 0) from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StateFileError("%s is not a regular file; it was not read and was left as it is" % path, 0)
        if info.st_size > cap:
            raise StateFileError("%s is too large (%d bytes, limit %d); it was not read and was left as it is"
                                 % (path, info.st_size, cap), 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_state_bytes(path, cap=None):
    """The one reader of this helper's state files: bytes, or None if the file does not exist.
    Reads at most cap + 1 bytes (the size can change after fstat) and refuses anything over cap,
    not regular, a link, or unreadable with StateFileError. Never returns partial or empty data
    for a file that exists but was refused."""
    cap = _state_cap(path) if cap is None else int(cap)
    fd = _open_state_file(path, cap)
    if fd is None:
        return None
    try:
        chunks, total = [], 0
        while total <= cap:
            try:
                chunk = os.read(fd, min(1 * MIB, cap + 1 - total))
            except OSError as error:
                raise StateFileError("%s cannot be read (%s); it was left as it is" % (path, error.strerror or error), 0) from error
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(fd)
    if total > cap:
        raise StateFileError("%s is too large (over %d bytes); it was not read and was left as it is" % (path, cap), 0)
    return b"".join(chunks)


def _check_state_file(path):
    """Type/size check without reading (raises StateFileError; a missing file is fine)."""
    fd = _open_state_file(path, _state_cap(path))
    if fd is not None:
        os.close(fd)


MANIFEST_READ_CAP = 64 * 1024
_VERSION_RE = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}(?:-[0-9A-Za-z][0-9A-Za-z.]{0,30})?")


@functools.lru_cache(maxsize=None)
def user_agent():
    """The User-Agent header: omarchy-clockify/<version>. The version is read once, on the first
    request, from manifest.json beside this file (resolved, as it can be linked as clockify-ctl);
    without a readable manifest and a plain version string only the product name is sent."""
    try:
        raw = _read_state_bytes(Path(__file__).resolve().parent / "manifest.json", MANIFEST_READ_CAP)
        version = json.loads((raw or b"").decode("utf-8")).get("version")
        if isinstance(version, str) and _VERSION_RE.fullmatch(version):
            return "%s/%s" % (USER_AGENT_PRODUCT, version)
    except (ApiError, OSError, ValueError, AttributeError, RecursionError):
        pass
    return USER_AGENT_PRODUCT


USER_DIRS_READ_CAP = 64 * 1024
_USER_DIRS_DOWNLOAD_RE = re.compile(r'[ \t]*XDG_DOWNLOAD_DIR[ \t]*=[ \t]*"((?:[^"\\]|\\.)*)"(?:[ \t]+#.*|[ \t]*)')


def _user_dirs_download():
    """XDG_DOWNLOAD_DIR from user-dirs.dirs, or None. The file is read as data, never evaluated: only
    "$HOME", "$HOME/..." or an absolute path counts, with backslash escapes as xdg-user-dirs writes
    them; anything else (relative, another expansion, control characters) is ignored. As in
    xdg-user-dirs, the last valid line wins."""
    try:
        path = os.path.realpath(_xdg_omarchy_dir().parent / "user-dirs.dirs")  # may be a dotfiles link
        text = (_read_state_bytes(path, USER_DIRS_READ_CAP) or b"").decode("utf-8")
    except (ApiError, OSError, ValueError):
        return None
    found = None
    for line in text.split("\n"):
        match = _USER_DIRS_DOWNLOAD_RE.fullmatch(line.rstrip("\r"))
        if not match:
            continue
        value, home = match.group(1), ""
        if re.search(r"[\x00-\x1f\x7f]", value):
            continue
        if value == "$HOME" or value.startswith("$HOME/"):
            value, home = value[len("$HOME"):], str(Path.home())
        elif not value.startswith("/"):
            continue
        if re.search(r"[$`]", re.sub(r"\\.", "", value)):
            continue  # an unescaped expansion
        found = Path(home + "/" + re.sub(r"\\(.)", r"\1", value).lstrip("/"))
    return found


def default_download_dir():
    """Where an export without --output goes: $XDG_DOWNLOAD_DIR, else user-dirs.dirs, else
    ~/Downloads. The home directory itself is how xdg-user-dirs marks a disabled folder."""
    fallback = Path.home() / "Downloads"
    env = os.environ.get("XDG_DOWNLOAD_DIR") or ""
    chosen = Path(env) if os.path.isabs(env) else _user_dirs_download()
    if chosen is None or os.path.normpath(chosen) == os.path.normpath(Path.home()):
        return fallback
    return chosen


def _read_json_dict(path):
    """Lenient read for display data and hints: {} if missing, refused, unparseable or not an
    object. Decisions that may delete or overwrite data use the strict readers instead."""
    try:
        raw = _read_state_bytes(path)
    except StateFileError:
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _refuse_unsafe_target(path):
    """Private state is only ever replaced as a regular file owned by this helper: a symbolic link or
    anything that is not a regular file at the target is refused (nothing is written through it)."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise OSError(40, "Refusing to replace %s: it is a symbolic link" % path, str(path))
    if not stat.S_ISREG(info.st_mode):
        raise OSError(22, "Refusing to replace %s: it is not a regular file" % path, str(path))


def _fsync_dir(directory):
    """fsync a directory so renames/unlinks in it are durable. Raises OSError on any failure."""
    dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class WriteNotDurable(OSError):
    """The new file is in place (the rename took effect) but its directory could not be fsynced:
    the write is visible now and may or may not survive a crash."""


def _write_private_json(path, data, indent=2, durable=False):
    """Atomically replace path with a fresh private file. The temporary file is created by mkstemp
    in the same directory (unpredictable name, O_CREAT|O_EXCL, so it never opens an existing file or
    follows a link) with mode 0600 from creation, then renamed over path. A target that is a symbolic
    link or not a regular file is refused. durable=True fsyncs the file and its directory; any
    failure raises OSError (the caller must not treat the write as committed)."""
    path = Path(path)
    text = json.dumps(data, indent=indent, sort_keys=True) + "\n"
    if len(text.encode("utf-8")) > _state_cap(path):
        raise OSError(27, "Refusing to write %s: it would exceed its size limit of %d bytes" % (path, _state_cap(path)), str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    _refuse_unsafe_target(path)
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
            handle.flush()
            if durable:
                os.fsync(handle.fileno())
        _refuse_unsafe_target(path)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    if durable:
        try:
            _fsync_dir(path.parent)
        except OSError as error:
            raise WriteNotDurable(error.errno, "%s was replaced but not flushed to disk (%s)" % (path, error.strerror or error)) from error


ORPHAN_TEMP_MAX_AGE_SEC = 3600
_MKSTEMP_TAIL_RE = re.compile(r"[a-z0-9_]{8}\.tmp")


def _private_json_paths():
    """Every path _write_private_json is called with."""
    return [config_path(), cache_path(), quota_path(), pending_path(), confirmed_ids_path(), transition_manifest_path(),
            set_aside_manifest_path(), set_aside_op_path()] + list(clear_block_paths())


def _orphan_temp_files():
    """Temporary files a killed _write_private_json left behind: exactly "." + a state file's name +
    "." + mkstemp's 8 characters + ".tmp" in that state file's own directory, a regular file (never a
    link, one name only) owned by this user, last written over an hour ago."""
    names = {}
    for path in _private_json_paths():
        names.setdefault(str(path.parent), []).append("." + path.name + ".")
    cutoff = time.time() - ORPHAN_TEMP_MAX_AGE_SEC
    found = []
    for directory, prefixes in names.items():
        try:
            entries = os.listdir(directory)
        except OSError:
            continue
        for entry in entries:
            if not any(entry.startswith(p) and _MKSTEMP_TAIL_RE.fullmatch(entry[len(p):]) for p in prefixes):
                continue
            target = os.path.join(directory, entry)
            try:
                info = os.lstat(target)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid() and info.st_mtime < cutoff:
                found.append(target)
    return found


def sweep_orphan_temp_files():
    """Best effort, never raises: delete temporary files left by a crash (they can hold the API key).
    Without any this costs one directory listing per state directory and takes no lock; otherwise the
    files are listed again under the state lock, so no config or queue write is in progress."""
    try:
        if not _orphan_temp_files():
            return
        with _state_lock():
            for target in _orphan_temp_files():
                try:
                    os.unlink(target)
                except OSError:
                    pass
    except Exception:
        pass


def load_config():
    return _read_json_dict(config_path())


def save_config(config, durable=False):
    _write_private_json(config_path(), config, indent=2, durable=durable)


def _open_lock_file(lock_path):
    """Open (creating) a lock file without following a link or blocking on a FIFO; it must be a
    regular file."""
    flags = (os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as error:
        raise StateFileError("Lock file %s cannot be opened (%s)" % (lock_path, error.strerror or error), 0) from error
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise StateFileError("Lock file %s is not a regular file" % lock_path, 0)
    return fd


_STATE_LOCK_HELD = threading.local()


@contextmanager
def _state_lock():
    """Serialize config/cache read-modify-write across concurrent helper processes.
    Re-entrant within one thread (a nested flock on a second descriptor would self-deadlock)."""
    if getattr(_STATE_LOCK_HELD, "depth", 0):
        _STATE_LOCK_HELD.depth += 1
        try:
            yield
        finally:
            _STATE_LOCK_HELD.depth -= 1
        return
    lock_path = config_path().with_name("clockify.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = _open_lock_file(lock_path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _STATE_LOCK_HELD.depth = 1
        try:
            yield
        finally:
            _STATE_LOCK_HELD.depth = 0
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


_SYNC_LOCK_HELD = threading.local()


class SyncBusyError(ApiError):
    """The sync lock could not be taken in time: a replay is still sending. Raised before anything
    was changed, so the caller reports failure instead of proceeding."""


@contextmanager
def _sync_lock(timeout=None):
    """Serialize FIFO pending-queue replay, every queue change (enqueue, Clear), every user-started
    write command and every account / workspace transition across helper processes (flock on one shared file), so a replay holds it
    from validation to the last op it sends. Re-entrant per thread. timeout=None waits; otherwise
    SyncBusyError is raised if the lock is not free within timeout seconds (nothing runs)."""
    if getattr(_SYNC_LOCK_HELD, "depth", 0):
        _SYNC_LOCK_HELD.depth += 1
        try:
            yield
        finally:
            _SYNC_LOCK_HELD.depth -= 1
        return
    lock_path = config_path().with_name("clockify-sync.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = _open_lock_file(lock_path)
    try:
        if timeout is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise SyncBusyError(SYNC_BUSY_MSG, 409) from None
                    time.sleep(0.05)
        _SYNC_LOCK_HELD.depth = 1
        try:
            yield
        finally:
            _SYNC_LOCK_HELD.depth = 0
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def _account_transition_lock():
    """Held for the whole of a workspace switch, key change or Clear Key: first the sync lock (so the
    transition waits for an in-flight replay, which holds it across every request it sends, and no
    replay can start mid-transition), then the state lock. If the sync lock is not free within
    TRANSITION_LOCK_TIMEOUT, SyncBusyError is raised before anything is changed."""
    with _sync_lock(timeout=TRANSITION_LOCK_TIMEOUT):
        with _state_lock():
            yield


def _replay_scope_current(expected_auth_sig, expected_workspace_id):
    """True while the on-disk account generation (key, desktop mode, authEpoch — which every
    transition bumps) and configured workspace still match what a replay captured. Called under the
    sync lock, which every transition also holds, so the answer cannot change before the send."""
    latest = load_config()
    if _auth_signature(latest) != expected_auth_sig:
        return False
    return str(latest.get("workspaceId") or "").strip() == str(expected_workspace_id or "").strip()


_REQUEST_SCOPE = threading.local()


@contextmanager
def _requests_bound_to(config):
    """While active (in this thread), every Api.call re-checks, immediately before sending, that the
    account generation and workspace are still those of config, and refuses with
    ACCOUNT_CHANGED_WRITE_MSG (nothing sent) otherwise. Callers hold the sync lock, which every
    transition takes, so the check and the send cannot be interleaved by a transition. Nested use
    keeps the outer (same-lock) scope."""
    if getattr(_REQUEST_SCOPE, "scope", None) is not None:
        yield
        return
    _REQUEST_SCOPE.scope = (
        _auth_signature(config),
        str(config.get("workspaceId") or "") if isinstance(config, dict) else "",
    )
    try:
        yield
    finally:
        _REQUEST_SCOPE.scope = None


def _check_request_scope():
    scope = getattr(_REQUEST_SCOPE, "scope", None)
    if scope is not None and not _replay_scope_current(*scope):
        raise ApiError(ACCOUNT_CHANGED_WRITE_MSG, 409)


def _user_write(handler):
    """Wrap a user-started command that sends HTTP writes: it runs entirely under the sync lock
    (taken with MUTATION_LOCK_TIMEOUT before the config/credential is even read, so SyncBusyError
    means nothing was read or sent), and each request it makes is re-checked against the account
    generation and workspace it read. A transition therefore either finishes before the command
    reads its credential, or waits until the command's whole GET + write sequence has ended. The
    pre-mutation flush re-enters the same lock (re-entrant per thread, one flock per process)."""

    @functools.wraps(handler)
    def wrapper(args):
        with _sync_lock(timeout=MUTATION_LOCK_TIMEOUT):
            with _requests_bound_to(load_config()):
                return handler(args)

    return wrapper


def _auth_signature(config):
    """Return a comparable tuple identifying the configured account/auth generation."""
    if not isinstance(config, dict):
        return ("", False, "")
    return (
        str(config.get("apiKey") or "").strip(),
        config.get("useDesktopSession") is True,
        str(config.get("authEpoch") or ""),
    )


def update_config_guarded(expected_auth_sig, updates):
    """Apply config updates only if the active account/auth state has not changed."""
    if not updates:
        return True
    with _state_lock():
        digest, latest, _ = _read_config_state()
        if latest is None:
            if digest != "":
                return False  # never rewrite settings that could not be read (they hold the credential)
            latest = {}
        if expected_auth_sig is not None and _auth_signature(latest) != expected_auth_sig:
            return False
        changed = False
        for key, value in updates.items():
            if latest.get(key) != value:
                latest[key] = value
                changed = True
        if changed:
            save_config(latest)
        return True


def _credential_fingerprint(cred, auth_source):
    """Return a one-way SHA-256 scope key for the authenticated credential (never the secret)."""
    raw = str(cred or "").strip()
    source = str(auth_source or "").strip()
    if not raw or not source:
        return ""
    if source == "desktop-app":
        claims = _decode_jwt_claims(raw) or {}
        uid = str(claims.get("user") or claims.get("sub") or claims.get("userId") or claims.get("email") or "").strip()
        material = ("desktop-app:user:%s" % uid) if uid else ("desktop-app:tok:%s" % raw)
    else:
        material = "%s:%s" % (source, raw)
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()


def _active_auth_fingerprint(config=None):
    cfg = config if isinstance(config, dict) else load_config()
    cred, _, source = resolve_auth(cfg)
    return _credential_fingerprint(cred, source)


def load_cache(workspace_id="", user_id="", auth_fingerprint=""):
    """Read non-sensitive cached workspace/entry metadata scoped to user, workspace, and auth."""
    data = _read_json_dict(cache_path())
    if not data or data.get("version") != CACHE_VERSION:
        return {}
    ws = str(workspace_id or "").strip()
    if ws and str(data.get("workspaceId") or "") != ws:
        return {}
    uid = str(user_id or "").strip()
    if uid and str(data.get("userId") or "") != uid:
        return {}
    fp = str(auth_fingerprint or "").strip()
    if fp and str(data.get("authFingerprint") or "") != fp:
        return {}
    return data


def save_cache(payload, expected_auth_sig=None, auth_fingerprint=""):
    """Persist only non-sensitive workspace metadata and history entries (never credentials)."""
    ws_id = str(payload.get("workspaceId") or "").strip()
    user_id = str(payload.get("userId") or "").strip()
    if not payload.get("configured") or not ws_id or not user_id:
        return
    with _state_lock():
        latest_config = load_config()
        if expected_auth_sig is not None and _auth_signature(latest_config) != expected_auth_sig:
            return
        fp = str(auth_fingerprint or "").strip() or _active_auth_fingerprint(latest_config)
        if not fp:
            return
        existing = load_cache(ws_id, user_id=user_id, auth_fingerprint=fp)
        now_iso = utc_stamp(now_utc())
        is_full = bool(payload.get("fullLoaded"))
        clean_entries = [
            e for e in (payload.get("recentEntries") or [])
            if isinstance(e, dict)
            and not str(e.get("id") or "").startswith("local:")
            and not e.get("pendingSync")
        ][:MAX_RECENT_ENTRIES]
        raw_run = payload.get("running")
        clean_running = (
            dict(raw_run)
            if (
                isinstance(raw_run, dict)
                and raw_run.get("id")
                and not str(raw_run.get("id") or "").startswith("local:")
                and not raw_run.get("pendingSync")
            )
            else None
        )
        safe_cache = {
            "version": CACHE_VERSION,
            "authFingerprint": fp,
            "userId": user_id,
            "userName": str(payload.get("userName") or ""),
            "userEmail": str(payload.get("userEmail") or ""),
            "workspaceId": ws_id,
            "workspaceName": str(payload.get("workspaceName") or existing.get("workspaceName") or ""),
            "workspaces": payload.get("workspaces") if is_full else (existing.get("workspaces") or []),
            "projects": payload.get("projects") if is_full else (existing.get("projects") or []),
            "tags": payload.get("tags") if is_full else (existing.get("tags") or []),
            "clients": payload.get("clients") if is_full else (existing.get("clients") or []),
            "running": clean_running,
            "recentEntries": clean_entries,
            "loadedStartDate": str(payload.get("loadedStartDate") or existing.get("loadedStartDate") or ""),
            "loadedEndDate": str(payload.get("loadedEndDate") or existing.get("loadedEndDate") or ""),
            "updatedAt": now_iso,
            "fullLoadedAt": now_iso if is_full else str(existing.get("fullLoadedAt") or ""),
        }
        try:
            _write_private_json(cache_path(), safe_cache, indent=None)
        except OSError:
            pass  # display cache only: never decides what is synced (the queue is pending.json)


def clear_cache():
    try:
        cache_path().unlink()
    except OSError:
        pass  # display cache only, scoped by identity on load; never decides what is synced


def _workspace_id_from_path(path):
    m = re.match(r"^/workspaces/([^/]+)/", str(path or ""))
    return m.group(1) if m else ""


def _is_epoch(value):
    """A plausible Unix time from a state file (not a bool, NaN, infinity or an absurd number)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1e11


def _read_quota(ws_id, cutoff):
    """(all workspaces, this workspace's request times after cutoff, exhausted-until time) from the
    quota file. It only feeds a counter, so anything of a wrong type counts as absent."""
    data = _read_json_dict(quota_path())
    workspaces = data.get("workspaces") if isinstance(data.get("workspaces"), dict) else {}
    entry = workspaces.get(ws_id) if isinstance(workspaces.get(ws_id), dict) else {}
    stamps = entry.get("timestamps") if isinstance(entry.get("timestamps"), list) else []
    until = entry.get("exhaustedUntil")
    return workspaces, sorted(int(t) for t in stamps if _is_epoch(t) and t > cutoff), int(until) if _is_epoch(until) else 0


def record_workspace_request(workspace_id, status_code, retry_after=0, now_ts=None):
    ws_id = str(workspace_id or "").strip()
    if not ws_id:
        return
    now = int(time.time() if now_ts is None else now_ts)
    cutoff = now - QUOTA_WINDOW_SEC
    with _state_lock():
        workspaces, timestamps, exhausted_until = _read_quota(ws_id, cutoff)
        if int(status_code) == 429:
            wait_sec = max(60, int(retry_after or 300))
            exhausted_until = max(exhausted_until, now + wait_sec)
        else:
            timestamps.append(now)
            if int(status_code) < 400:
                exhausted_until = 0
        workspaces[ws_id] = {
            "timestamps": sorted(timestamps)[-5000:],
            "exhaustedUntil": exhausted_until,
        }
        try:
            _write_private_json(quota_path(), {"version": CACHE_VERSION, "workspaces": workspaces}, indent=None)
        except OSError:
            pass


def quota_status(workspace_id, config, now_ts=None):
    limit = _int_pref(config, "hourlyRequestLimit", DEFAULT_HOURLY_LIMIT, 0, 5000)
    ws_id = str(workspace_id or "").strip()
    now = int(time.time() if now_ts is None else now_ts)
    cutoff = now - QUOTA_WINDOW_SEC
    timestamps = []
    exhausted_until = 0
    if ws_id:
        _, timestamps, exhausted_until = _read_quota(ws_id, cutoff)

    used = len(timestamps)
    if limit <= 0:
        return {
            "quotaLimit": 0,
            "quotaUsed": used,
            "quotaRemaining": -1,
            "quotaResetSec": 0,
            "quotaExhausted": False,
        }

    exhausted = exhausted_until > now
    remaining = 0 if exhausted else max(0, limit - used)
    effective_used = max(used, limit) if exhausted else used
    reset_sec = 0
    if timestamps and (exhausted or remaining < limit):
        reset_sec = max(1, int(timestamps[0] + QUOTA_WINDOW_SEC - now))
    elif exhausted:
        reset_sec = max(1, int(exhausted_until - now))
    return {
        "quotaLimit": limit,
        "quotaUsed": effective_used,
        "quotaRemaining": remaining,
        "quotaResetSec": reset_sec,
        "quotaExhausted": exhausted or remaining == 0,
    }


def _read_pending_bytes():
    """Display / replay read: a refused queue file reads as no ops (nothing is sent from it); every
    command reports the refusal first (_preflight_state_files) and writers refuse to replace it."""
    try:
        return _read_state_bytes(pending_path()) or b""
    except StateFileError:
        return b""


def _queue_token_of(raw):
    """Digest of one exact version of pending.json ("" when empty)."""
    return hashlib.sha256(raw).hexdigest()[:32] if raw and raw.strip() else ""


def _scoped_pending_ops(raw, workspace_id="", user_id="", auth_fingerprint=""):
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, ValueError):
        data = {}
    return _scope_pending_data(data if isinstance(data, dict) else {}, workspace_id, user_id, auth_fingerprint)


def pending_snapshot(workspace_id="", user_id="", auth_fingerprint=""):
    """One read of pending.json under the state lock -> (scoped ops, queue token). Every pending
    field of a payload (list, count, conflict, conflict token, candidates, queue token) is derived
    from this single read, so the Clear token always describes exactly the ops displayed with it.
    The token is issued only when this scope displays ops ("" otherwise: nothing to clear)."""
    with _state_lock():
        raw = _read_pending_bytes()
    ops = _scoped_pending_ops(raw, workspace_id, user_id, auth_fingerprint)
    return ops, (_queue_token_of(raw) if ops else "")


def load_pending(workspace_id="", user_id="", auth_fingerprint=""):
    return _scope_pending_data(_read_json_dict(pending_path()), workspace_id, user_id, auth_fingerprint)


def _read_pending_for_write():
    """Positively read pending.json before a read-modify-write of it: {} when it does not exist.
    A file that exists but cannot be read or parsed raises PendingStoreError, so a rewrite never
    replaces queued changes it could not see (load_pending reads such a file as empty)."""
    path = pending_path()
    if os.path.lexists(transition_manifest_path()):
        # An account change was interrupted after this process passed recovery: writing a fresh queue
        # now would block restoring the archived one. The next command settles it first.
        raise PendingStoreError("An interrupted account change is not settled yet; nothing was saved — try again", 0)
    if _set_aside_op_incomplete():
        raise PendingStoreError("%s; nothing was saved" % SET_ASIDE_INCOMPLETE_MSG, 0)
    try:
        raw = _read_state_bytes(path)
    except StateFileError as error:
        raise PendingStoreError("Could not read the local queue file: %s" % (error,), 0) from error
    if raw is None or not raw.strip():
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise DamagedQueueError(
            "The local queue file %s is damaged (not a valid queue); it was not changed — move it aside to continue" % path, 0
        )
    return data


def _load_pending_for_write(workspace_id, user_id, auth_fingerprint):
    """Scoped ops for a read-modify-write. A queue that holds changes for another workspace, user or
    credential is never replaced or deleted by this scope's write (refused instead); it is synced by
    switching back, or discarded only by an explicit account / workspace change. Queues of another
    format version or account generation were discarded by design and may be replaced."""
    data = _read_pending_for_write()
    ops = data.get("ops") if isinstance(data.get("ops"), list) else []
    if ops and data.get("version") == CACHE_VERSION:
        for key, want in (("workspaceId", workspace_id), ("userId", user_id), ("authFingerprint", auth_fingerprint)):
            want = str(want or "").strip()
            if want and str(data.get(key) or "") != want:
                raise PendingStoreError(
                    "The local queue holds %d unsent change%s for another Clockify workspace or account; nothing was "
                    "saved — switch back to sync %s, or switch workspace / reconnect to discard %s"
                    % (len(ops), "" if len(ops) == 1 else "s", "them" if len(ops) != 1 else "it", "them" if len(ops) != 1 else "it"),
                    0,
                )
    return _scope_pending_data(data, workspace_id, user_id, auth_fingerprint)


def _scope_pending_data(data, workspace_id="", user_id="", auth_fingerprint=""):
    if not data or data.get("version") != CACHE_VERSION:
        return []
    ws = str(workspace_id or "").strip()
    if ws and str(data.get("workspaceId") or "") != ws:
        return []
    uid = str(user_id or "").strip()
    if uid and str(data.get("userId") or "") != uid:
        return []
    fp = str(auth_fingerprint or "").strip()
    if fp and str(data.get("authFingerprint") or "") != fp:
        return []
    # Queues are stamped with the account generation they were written under (v1.3.14+). A stamped
    # queue from another generation is never shown or replayed. (An unstamped queue predates the
    # stamp; transitions always removed the old queue before committing then, so it is current.)
    if "authEpoch" in data and str(data.get("authEpoch") or "") != str(load_config().get("authEpoch") or ""):
        return []
    ops = data.get("ops")
    return list(ops) if isinstance(ops, list) else []


def _hold_meta(ops):
    """(opId, clearHeld flag) of each op, captured before a mutation (ops may be edited in place)."""
    return [(str(o.get("opId") or ""), bool(o.get("clearHeld"))) for o in (ops or []) if isinstance(o, dict)]


def held_op_ids(ops):
    """Queued ops held back by a failed Clear: those flagged clearHeld in pending.json (source of
    truth, carried through every rewrite) plus those listed in a marker copy (backup for when the
    flag could not be written because pending.json itself was unwritable)."""
    marker, damaged = _clear_block()
    out = set()
    for op in ops or []:
        if isinstance(op, dict):
            oid = str(op.get("opId") or "")
            if damaged or op.get("clearHeld") or (oid and oid in marker):
                out.add(oid)
    return out


def _carry_clear_hold(prev_meta, new_ops):
    """Make it impossible for a rewrite to drop the hold: an op keeps it if it was held, and every op
    with a new ID written while the queue holds any held op inherits it (folds of a stop/split into
    a queued start, coalescing, conversions, and new changes queued behind held ones). A pure
    removal (e.g. the user discarded that local timer) introduces nothing and inherits nothing."""
    marker, damaged = _clear_block()
    prev_ids = {oid for oid, _ in prev_meta}
    held_prev = {oid for oid, flag in prev_meta if flag or damaged or oid in marker}
    # Any op that appears in a queue that is held (a fold/coalesce/conversion of a held op, or a new
    # change queued behind held ops) is held too: it is only sent after the user approves it.
    inherit = bool(held_prev)
    out = []
    for op in new_ops:
        oid = str(op.get("opId") or "") if isinstance(op, dict) else ""
        if isinstance(op, dict) and (op.get("clearHeld") or oid in held_prev or (inherit and oid not in prev_ids)):
            op = dict(op, clearHeld=True)
        out.append(op)
    held_now = {str(o.get("opId") or "") for o in out if isinstance(o, dict) and o.get("clearHeld")}
    return out, held_now, marker


def _write_pending_file(safe_pending, prev_meta=None):
    """The one writer of pending.json. prev_meta (from _hold_meta of the queue before this change)
    carries a failed-Clear hold through the rewrite; marker copies are updated in the same critical
    section (callers hold _state_lock) so the backup never lags behind new held op IDs."""
    held_now, marker = set(), set()
    # Callers verified the account generation under the state lock: stamp the queue with it.
    safe_pending = dict(safe_pending, authEpoch=str(load_config().get("authEpoch") or ""))
    if prev_meta is not None:
        safe_pending["ops"], held_now, marker = _carry_clear_hold(prev_meta, list(safe_pending.get("ops") or []))
    try:
        _write_private_json(pending_path(), safe_pending, indent=None, durable=True)
    except WriteNotDurable as error:
        failure = PendingStoreError(
            "The local queue file %s was updated but could not be flushed to disk (%s)" % (pending_path(), error), 0
        )
        failure.written = True  # the new queue is what is on disk now (and what the panel shows)
        raise failure from error
    except OSError as error:
        raise PendingStoreError("Could not save the local queue file %s (%s)" % (pending_path(), error), 0) from error
    if held_now and not held_now <= marker:
        try:
            write_clear_block(held_now | marker)
        except OSError:
            pass  # the clearHeld flags just written in pending.json still hold the queue
    return safe_pending["ops"]


def clear_pending():
    """Remove pending.json; a missing file counts as removed. Raises PendingStoreError if it could
    not be removed, so nobody reports a queue as cleared while it is still there to be synced."""
    path = pending_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as error:
        raise PendingStoreError("Could not remove the local queue file %s (%s)" % (path, error), 0) from error
    if path.exists():
        raise PendingStoreError("Could not remove the local queue file %s (it is still present)" % path, 0)


def _queue_state_paths():
    """Everything that makes up the unsent queue of the current account: pending.json (ops,
    createAmbiguous checkpoints, clearHeld flags) and both failed-Clear marker copies."""
    return [pending_path()] + list(clear_block_paths())


def _archive_path(path):
    return path.with_name(path.name + TRANSITION_ARCHIVE_SUFFIX)


def _fsync_dirs(paths):
    """fsync every directory holding one of paths. Raises OSError on the first failure: callers
    must not proceed as if a rename there were durable."""
    for directory in sorted({str(Path(p).parent) for p in paths}):
        if not os.path.isdir(directory):
            continue  # no such directory: nothing was renamed or written there
        _fsync_dir(directory)


# Notes about cleanup that finished but whose removal is not yet confirmed on disk. They promise no
# action: a completed record left behind by a crash is finished silently by the next command.
_CLEANUP_NOTES = []


def _retire_record(path, completed):
    """Remove a record whose work is done, without ever leaving a state that promises an action that
    can no longer run: 1. durably rewrite it as completed (completed is the record's final content);
    2. unlink it; 3. fsync its directory. Raises OSError only if step 1 failed (the record is then
    still in its previous, resumable state). If step 2 or 3 fails, the work is still done: a
    completed record that is still there (or comes back after a crash) is removed silently by the
    next command; a note says the cleanup is not yet confirmed durable. Returns that note or ""."""
    try:
        _write_private_json(path, completed, indent=None, durable=True)
    except WriteNotDurable:
        pass  # visible now; if a crash undoes it, the previous state is resumable and idempotent
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        return "cleanup of %s is pending (%s); it finishes automatically on the next action" % (path.name, error)
    try:
        _fsync_dirs([path])
    except OSError as error:
        return "removal of %s is not yet confirmed on disk (%s); it finishes automatically if needed" % (path.name, error)
    return ""


def _note_cleanup(note):
    if note:
        _CLEANUP_NOTES.append(note)


def _restore_archived_queue():
    """Rename archived queue files back to their names and make that durable. Returns "" or a
    description of what could not be restored or synced (the archive / manifest is then kept, so
    nothing is lost)."""
    failed = []
    for path in _queue_state_paths():
        archived = _archive_path(path)
        if not os.path.lexists(archived):
            continue
        if os.path.lexists(path):
            failed.append("%s (a newer %s exists)" % (archived, path.name))
            continue
        try:
            os.replace(archived, path)
        except OSError as error:
            failed.append("%s (%s)" % (archived, error))
    try:
        _fsync_dirs(_queue_state_paths())
    except OSError as error:
        failed.append("restored queue not yet durable (%s)" % (error,))
    return "; ".join(failed)


def _discard_archived_queue():
    failed = []
    for path in _queue_state_paths():
        try:
            _archive_path(path).unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            failed.append("%s (%s)" % (_archive_path(path), error))
    return "; ".join(failed)


def _scope_of(config):
    return {"authEpoch": str(config.get("authEpoch") or ""), "workspaceId": str(config.get("workspaceId") or "")}


def _read_config_state():
    """Read the committed config positively, for decisions that may delete data. Returns
    (digest, config, problem): digest is the sha256 of its exact bytes ("" when the file is
    missing), config the parsed dict or None, problem "" or why it could not be read / parsed.
    Unlike load_config, a missing, unreadable or corrupt file is never mistaken for an empty one."""
    path = config_path()
    try:
        raw = _read_state_bytes(path)
    except StateFileError as error:
        return None, None, str(error)
    if raw is None:
        return "", None, "%s is missing" % path
    digest = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return digest, None, "%s is not valid JSON" % path
    if not isinstance(data, dict):
        return digest, None, "%s is not a JSON object" % path
    return digest, data, ""


def _load_config_for_write():
    """The config for a read-modify-write: {} when it does not exist yet. A file that exists but
    cannot be read or parsed raises, so saving preferences never replaces the stored credential."""
    digest, config, problem = _read_config_state()
    if config is not None:
        return config
    if digest == "":
        return {}
    raise ApiError("%s; the settings were not changed" % problem, 0)


def _sync_committed_config():
    """Make the config currently on disk durable (file and directory). Raises OSError."""
    path = config_path()
    try:
        fd = _open_state_file(path, _state_cap(path))
    except StateFileError as error:
        raise OSError(5, str(error)) from error
    if fd is None:
        raise OSError(2, "%s is missing" % path)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(path.parent)


def _archive_names():
    return ", ".join(str(_archive_path(p)) for p in _queue_state_paths() if os.path.lexists(_archive_path(p))) or "the archive"


def resolve_transition_archive():
    """Settle an account transition that did not finish (caller holds the transition lock). The
    archived old queue is restored or deleted only on positive evidence from the config on disk:
    - its exact bytes are the ones recorded before the transition (including "missing" when there
      was no config), or it parses with the old scope: the new config was never committed, so the
      old queue is restored exactly;
    - it parses with exactly the new scope (authEpoch and workspaceId, a fresh non-empty epoch)
      recorded by a version 2 manifest: the commit happened; the config is first fsynced (file and
      directory) and only then is the archive (the queue the transition discards) deleted. It is
      never replayed. A version 1 manifest (1.3.14) records no new scope, so it can never prove a
      commit and never deletes anything.
    - the config is readable (or missing) but proves neither (another scope, a version 1 manifest):
      the archive is set aside, never deleted: kept under its own name for the user to discard or
      restore explicitly (set-aside-queue, bound to a token of what was shown).
    A config that exists but cannot be read or parsed, or a failing fsync, settles nothing: the
    archive and manifest are kept and the reason is returned. Returns "" once settled."""
    manifest_path = transition_manifest_path()
    if not os.path.lexists(manifest_path):
        return ""
    manifest = _read_json_dict(manifest_path)
    if manifest.get("state") == "completed":
        # Settled earlier (its outcome was durable before this was written); only removal was
        # unconfirmed. Finish silently once the outcome still holds: nothing is re-applied.
        if any(os.path.lexists(_archive_path(p)) for p in _queue_state_paths()):
            return "%s is marked settled but archives are still present (%s); they are kept" % (manifest_path, _archive_names())
        _note_cleanup(_retire_record(manifest_path, manifest))
        return ""
    version = manifest.get("version")
    if version not in (1, 2) or not isinstance(manifest.get("scope"), dict):
        return "Could not read %s to settle an interrupted account change; the previous queued changes are kept in %s" % (
            manifest_path, _archive_names())
    old_scope = {k: str(manifest["scope"].get(k) or "") for k in ("authEpoch", "workspaceId")}
    new_scope = None
    old_digest = None
    if version == 2:
        if not isinstance(manifest.get("newScope"), dict) or "oldConfigDigest" not in manifest:
            return "Could not read %s to settle an interrupted account change; the previous queued changes are kept in %s" % (
                manifest_path, _archive_names())
        new_scope = {k: str(manifest["newScope"].get(k) or "") for k in ("authEpoch", "workspaceId")}
        old_digest = manifest.get("oldConfigDigest")
    digest, current, problem = _read_config_state()
    kept = "the previous account's queued changes are kept in %s until it is settled" % _archive_names()
    if digest is not None and old_digest is not None and digest == old_digest:
        decision = "restore"  # byte-identical to the config the transition started from
    elif current is None and digest != "":
        # Exists but cannot be read or parsed: it may hold either account; decide nothing yet.
        return "Cannot settle an interrupted account change: %s; %s" % (problem, kept)
    elif current is None:
        if version == 1 and old_scope == {"authEpoch": "", "workspaceId": ""}:
            decision = "restore"  # 1.3.14 manifest: there was no scoped config before either
        else:
            decision = "set-aside"
            reason = "%s is missing" % config_path()
    elif _scope_of(current) == old_scope:
        decision = "restore"
    elif new_scope is not None and new_scope["authEpoch"] and _scope_of(current) == new_scope:
        decision = "discard"
    else:
        decision = "set-aside"
        reason = (
            "the active settings are not the ones this account change wrote" if new_scope is not None
            else "an account change from an older version was interrupted, and it cannot be proven which settings it wrote"
        )
    transition_key = str(manifest.get("id") or manifest.get("at") or "") or (
        "digest-" + hashlib.sha256(_read_state_bytes(manifest_path) or b"").hexdigest()[:32])  # never a shared ""
    if decision == "set-aside" and not any(os.path.lexists(_archive_path(p)) for p in _queue_state_paths()) \
            and not _set_aside_record_is(transition_key):
        pass  # nothing was archived (empty queue, or already decided): there is nothing to set aside
    elif decision == "set-aside":
        # Also when every archive was already moved by an earlier attempt: its fsync is redone here,
        # and the transition record is cleared only once that succeeded in this run.
        failed = _set_aside_archive(old_scope, reason, transition_key)
        if failed:
            return "%s; %s" % (failed, kept)
    elif decision == "restore":
        failed = _restore_archived_queue()
        if failed:
            return failed  # manifest kept: the old queue must come back before anything else runs
    else:
        try:
            _sync_committed_config()
        except OSError as error:
            return "Could not confirm the new Clockify settings are saved to disk (%s); %s" % (error, kept)
        # Committed and durable: the archive is the discarded old queue. Its files are never read
        # under these names; one that cannot be deleted now is deleted before the next transition.
        _discard_archived_queue()
        try:
            _fsync_dirs([_archive_path(p) for p in _queue_state_paths()])
        except OSError as error:
            return "Removing the discarded queue is not durable yet (%s); %s" % (error, kept)
    # Every directory touched was fsynced in this run: only now is the record retired (marked
    # completed durably, then removed).
    try:
        _note_cleanup(_retire_record(manifest_path, dict(manifest, state="completed", outcome=decision)))
    except OSError as error:
        return "Could not record that the interrupted account change is settled (%s); it is settled again on the next action" % (error,)
    return ""


def _set_aside_record_is(transition_key):
    """True if the set-aside record on disk belongs to this transition (a set-aside in progress)."""
    if not transition_key or not os.path.lexists(set_aside_manifest_path()):
        return False
    return str(_read_json_dict(set_aside_manifest_path()).get("transitionAt") or "") == transition_key


def _set_aside_path(path):
    return path.with_name(path.name + SET_ASIDE_SUFFIX)


def _set_aside_archive(old_scope, reason, transition_at):
    """Move an archive that cannot be settled automatically to set-aside names (never deleted):
    1. durably record the set-aside (old scope, reason, which transition); 2. rename each archive
    to its set-aside name; 3. fsync. Resumes a set-aside of the same transition after a crash.
    Returns "" or why it could not be done (the transition manifest is then kept)."""
    manifest_path = set_aside_manifest_path()
    record = {"version": 1, "id": uuid.uuid4().hex, "scope": dict(old_scope), "reason": str(reason), "transitionAt": transition_at,
              "at": utc_stamp(now_utc())}
    if os.path.lexists(manifest_path):
        existing = _read_json_dict(manifest_path)
        if existing.get("transitionAt") != transition_at or existing.get("scope") != record["scope"]:
            return ("queued changes from an earlier interrupted account change are already set aside; discard or "
                    "restore them first")
    else:
        try:
            _write_private_json(manifest_path, record, indent=None, durable=True)
        except OSError as error:
            return "Could not set aside the previous queue (%s)" % (error,)
    for path in _queue_state_paths():
        archived, target = _archive_path(path), _set_aside_path(path)
        if not os.path.lexists(archived):
            continue
        if os.path.lexists(target):
            return "Could not set aside %s (%s already exists)" % (archived, target.name)
        try:
            os.replace(archived, target)
        except OSError as error:
            return "Could not set aside %s (%s)" % (archived, error)
    try:
        _fsync_dirs([_set_aside_path(p) for p in _queue_state_paths()] + [manifest_path])
    except OSError as error:
        return "Setting aside the previous queue is not durable yet (%s)" % (error,)
    return ""


def _read_set_aside_op():
    """The journaled decision in progress, or None. Raises StateFileError if the journal exists but
    cannot be read or parsed (it is then never treated as absent)."""
    raw = _read_state_bytes(set_aside_op_path())
    if raw is None:
        return None
    try:
        op = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        op = None
    if not isinstance(op, dict) or op.get("version") != 1 or op.get("action") not in ("discard", "restore") \
            or (op.get("state") != "completed" and not str(op.get("token") or "")):
        raise StateFileError("%s is damaged; it was left as it is" % set_aside_op_path(), 0)
    return op


def _is_instance_id(value):
    """A set-aside instance id: 32 random hex digits (never a shared or default value)."""
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _set_aside_files_digest():
    """Digest of the set-aside files as they are now (each file's exact bytes, or absent)."""
    digest = hashlib.sha256()
    for path in _queue_state_paths():
        raw = _read_state_bytes(_set_aside_path(path))
        digest.update(b"\0" + (b"-" if raw is None else (b"+" + raw)))
    return digest.hexdigest()


def _current_set_aside_record():
    """(raw bytes, parsed record) of the set-aside record on disk, or (None, None)."""
    raw = _read_state_bytes(set_aside_manifest_path())
    if raw is None:
        return None, None
    try:
        record = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, ValueError):
        record = {}
    return raw, (record if isinstance(record, dict) else {})


def _set_aside_identity(raw, record):
    """The identity of the set-aside instance on disk: its own random id; a record from 1.3.16-1.3.18
    not yet migrated (no id) is identified by its own record bytes and set-aside files, never by a
    shared default."""
    if isinstance(record, dict) and _is_instance_id(record.get("id")):
        return record["id"]
    return "content-" + hashlib.sha256(b"unmigrated-set-aside\0" + (raw or b"") + b"\0"
                                       + _set_aside_files_digest().encode("ascii")).hexdigest()[:32]


def _legacy_set_aside_tokens(raw, restore_progress=False):
    """The decision tokens 1.3.16-1.3.19 issued for this exact unmigrated set-aside (1.3.19 prefixed
    its "legacy" fallback id). With restore_progress, a file a legacy Restore already moved back
    counts as still set aside: that Restore moved the queue first and marker copies last, and nothing
    else could be queued while it was incomplete."""
    tokens = []
    for prefix in (b"", b"legacy\0"):
        digest = hashlib.sha256()
        digest.update(prefix)
        digest.update(raw or b"")
        for path in _queue_state_paths():
            data = _read_state_bytes(_set_aside_path(path))
            if data is None and restore_progress:
                data = _read_state_bytes(path)
            digest.update(b"\0" + (b"-" if data is None else (b"+" + data)))
        tokens.append(digest.hexdigest()[:32])
    return tokens


def _journal_binds(op, raw, record):
    """True only if the decision journal belongs to the set-aside instance on disk now:
    - a journal with an instance id: the record's id, or (started before the record's migration was
      written) the exact bytes of the unmigrated record (recordDigest);
    - a journal without one (1.3.17/1.3.18, or 1.3.19's "legacy"): a completed one never binds; a
      resumable one binds only if its token is exactly this set-aside's legacy token (kept in the
      record as legacyToken once migrated)."""
    if not isinstance(op, dict) or record is None:
        return False
    has_id = _is_instance_id(record.get("id"))
    if _is_instance_id(op.get("setAsideId")):
        if has_id:
            return op["setAsideId"] == record["id"]
        return bool(op.get("recordDigest")) and op.get("recordDigest") == hashlib.sha256(raw or b"").hexdigest()
    if op.get("state") == "completed" or op.get("setAsideId") not in (None, "", "legacy"):
        return False
    token = str(op.get("token") or "")
    if not token:
        return False
    if has_id:
        return token == str(record.get("legacyToken") or "")
    return token in _legacy_set_aside_tokens(raw) + _legacy_set_aside_tokens(raw, restore_progress=op.get("action") == "restore")


def _bound_set_aside_op():
    """The decision journal only if it belongs to the set-aside instance on disk now; otherwise None.
    A journal for anything else is stale: never shown, never blocking; _finish_completed_records
    removes a completed one and moves a resumable one aside (kept for inspection). Raises
    StateFileError if the journal exists but is damaged (then it is never treated as absent)."""
    op = _read_set_aside_op()
    if op is None:
        return None
    raw, record = _current_set_aside_record()
    return op if _journal_binds(op, raw, record) else None


def _preserve_stale_journal(op):
    """Move a stale journal off the journal path: a completed one is removed; a resumable one is
    renamed aside (never deleted) for inspection. Returns True if the journal path is free."""
    path = set_aside_op_path()
    try:
        if isinstance(op, dict) and op.get("state") == "completed":
            path.unlink()
        else:
            os.replace(path, path.with_name("%s.stale-%s" % (path.name, uuid.uuid4().hex[:12])))
        _fsync_dirs([path])
    except FileNotFoundError:
        pass
    except OSError:
        return not os.path.lexists(path)  # ignored meanwhile (never shown, never blocking)
    return True


def _migrate_legacy_set_aside():
    """Under the transition lock: give a set-aside record without an id (1.3.16-1.3.18) its own
    fresh random id, durably (temp file, fsync, rename, directory fsync), with the digest of its
    set-aside files. A resumable legacy journal that binds to it keeps binding (legacyToken, then
    its own setAsideId). If the write fails, the record keeps its content identity until a later
    command migrates it."""
    raw, record = _current_set_aside_record()
    if raw is None or not record or _is_instance_id(record.get("id")):
        return
    try:
        op = _read_set_aside_op()
    except ApiError:
        return  # a damaged journal is reported elsewhere; decide nothing about it here
    bound = op if (op is not None and _journal_binds(op, raw, record)) else None
    new_id = bound["setAsideId"] if bound is not None and _is_instance_id(bound.get("setAsideId")) else uuid.uuid4().hex
    migrated = dict(record, id=new_id, contentDigest=_set_aside_files_digest())
    if bound is not None and not _is_instance_id(bound.get("setAsideId")):
        migrated["legacyToken"] = str(bound["token"])
    try:
        _write_private_json(set_aside_manifest_path(), migrated, indent=None, durable=True)
    except WriteNotDurable:
        pass  # visible; a crash that undoes it leaves the unmigrated record, migrated again later
    except OSError:
        return
    if bound is not None and bound.get("setAsideId") != new_id:
        try:
            _write_private_json(set_aside_op_path(), dict(bound, setAsideId=new_id), indent=None, durable=True)
        except OSError:
            pass  # still bound through legacyToken


def set_aside_state():
    """What is set aside, for the panel and for validating a decision: None when nothing is.
    The token is the digest of the exact set-aside manifest and files, so a decision applies only
    to what was shown. restorable: the settings of the account it was queued for are active again
    (positively read) and nothing else is queued or unsettled. While a journaled decision is
    incomplete, that decision (its action, token and count) is returned as "incomplete": its
    partially moved files are its own, never a foreign queue, and Retry resumes it."""
    op = _bound_set_aside_op()
    if op is not None and op.get("state") == "completed":
        # Finished; only its cleanup is unconfirmed (finished silently by the next command). No
        # decision or Retry is offered for it.
        return {"count": int(op.get("count") or 0), "token": "", "restorable": False,
                "reason": str(op.get("reason") or ""), "incomplete": "", "completed": op["action"]}
    if op is not None:
        return {
            "count": int(op.get("count") or 0),
            "token": str(op["token"]),
            "restorable": op["action"] == "restore",
            "reason": str(op.get("reason") or ""),
            "incomplete": op["action"],
        }
    manifest_path = set_aside_manifest_path()
    if not os.path.lexists(manifest_path):
        return None
    digest = hashlib.sha256()
    manifest_raw, record = _current_set_aside_record()
    manifest_raw = manifest_raw or b""
    identity = _set_aside_identity(manifest_raw, record)
    digest.update(identity.encode("utf-8") + b"\0")  # a token never spans set-aside instances
    digest.update(manifest_raw)
    count = 0
    for path in _queue_state_paths():
        raw = _read_state_bytes(_set_aside_path(path))
        digest.update(b"\0" + (b"-" if raw is None else (b"+" + raw)))
        if path == pending_path() and raw:
            try:
                data = json.loads(raw.decode("utf-8"))
                ops = data.get("ops") if isinstance(data, dict) else None
                count = len(ops) if isinstance(ops, list) else 0
            except (UnicodeDecodeError, ValueError):
                count = 0
    try:
        manifest = json.loads(manifest_raw.decode("utf-8")) if manifest_raw else {}
    except (UnicodeDecodeError, ValueError):
        manifest = {}
    scope = manifest.get("scope") if isinstance(manifest, dict) and isinstance(manifest.get("scope"), dict) else None
    _, current, _ = _read_config_state()
    restorable = bool(
        scope is not None
        and current is not None
        and _scope_of(current) == {k: str(scope.get(k) or "") for k in ("authEpoch", "workspaceId")}
        and not any(os.path.lexists(p) or os.path.lexists(_archive_path(p)) for p in _queue_state_paths())
        and not os.path.lexists(transition_manifest_path())
    )
    return {
        "id": identity,
        "count": count,
        "token": digest.hexdigest()[:32],
        "restorable": restorable,
        "reason": str(manifest.get("reason") or "") if isinstance(manifest, dict) else "",
        "incomplete": "",
    }


def _attach_set_aside(payload):
    empty = {"setAsideCount": 0, "setAsideToken": "", "setAsideRestorable": False, "setAsideIncomplete": "",
             "setAsideNote": ""}
    try:
        state = set_aside_state()
    except ApiError as error:
        payload.update(empty)
        payload["setAsideNote"] = "Queued changes were set aside but cannot be read: %s" % (error,)
        return
    if not state:
        payload.update(empty)
        return
    n = state["count"]
    plural = "" if n == 1 else "s"
    if state.get("completed"):
        payload.update(empty)
        payload["setAsideNote"] = ("%s of %d set-aside change%s finished; its cleanup is not yet confirmed on disk "
                                   "and completes automatically" % ("Restore" if state["completed"] == "restore" else "Discard", n, plural))
        return
    if state["incomplete"]:
        note = ("%s of %d set-aside change%s is incomplete; press Retry to finish it (nothing else is sent "
                "or queued until then)" % ("Restore" if state["incomplete"] == "restore" else "Discard", n, plural))
    else:
        note = "%d queued change%s from an interrupted account change %s set aside (%s); they are not sent. %s" % (
            n, plural, "was" if n == 1 else "were", state["reason"] or "it could not be settled automatically",
            "Restore them, or discard them." if state["restorable"] else
            "They can be restored only while that account's settings are active; otherwise discard them.",
        )
    payload.update({
        "setAsideCount": n,
        "setAsideToken": state["token"],
        "setAsideRestorable": state["restorable"],
        "setAsideIncomplete": state["incomplete"],
        "setAsideNote": note,
    })


SET_ASIDE_INCOMPLETE_MSG = "A Discard / Restore of set-aside changes is incomplete; press Retry to finish it first"


def _set_aside_op_incomplete():
    """True while a resumable (not completed) decision journal exists; an unreadable one counts."""
    if not os.path.lexists(set_aside_op_path()):
        return False
    try:
        op = _bound_set_aside_op()
    except ApiError:
        return True
    return op is not None and op.get("state") != "completed"


def _set_aside_record_unsettled():
    """True if the set-aside record still needs its id, or nothing it describes is left."""
    raw, record = _current_set_aside_record()
    if raw is None:
        return False
    return not _is_instance_id(record.get("id")) or not any(
        os.path.lexists(_set_aside_path(p)) or os.path.lexists(_archive_path(p)) for p in _queue_state_paths())


def _finish_completed_records(migrate=True):
    """Before every command (under the transition lock):
    - a set-aside record without an id is migrated to its own random id (not by a decision command,
      so the token it was shown with stays valid);
    - a decision journal that belongs to no current set-aside is moved off the journal path (a
      completed one removed, a resumable one kept aside for inspection);
    - records whose work finished but whose removal was not confirmed (a completed decision
      journal, a set-aside record with nothing left set aside, released failed-Clear markers) are
      removed silently once their outcome still holds. Nothing is ever re-applied."""
    if migrate:
        _migrate_legacy_set_aside()
    try:
        op = _read_set_aside_op()
        bound = _bound_set_aside_op()
    except ApiError:
        op = bound = None
    if op is not None and bound is None:
        _preserve_stale_journal(op)
        op = None
    nothing_left = not any(os.path.lexists(_set_aside_path(p)) or os.path.lexists(_archive_path(p))
                           for p in _queue_state_paths())
    if op is not None and op.get("state") == "completed":
        if nothing_left:
            try:
                set_aside_manifest_path().unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return
            _note_cleanup(_retire_record(set_aside_op_path(), op))
    elif op is None and nothing_left and os.path.lexists(set_aside_manifest_path()) \
            and not os.path.lexists(set_aside_op_path()) and not os.path.lexists(transition_manifest_path()):
        # A record left by a finished decision (its journal already gone): nothing is set aside.
        try:
            set_aside_manifest_path().unlink()
            _fsync_dirs([set_aside_manifest_path()])
        except OSError:
            pass
    for path in clear_block_paths():
        if os.path.lexists(path) and _read_json_dict(path).get("released") is True:
            _note_cleanup(_retire_record(path, _read_json_dict(path)))


def recover_interrupted_transition():
    """Run before every command: settle an archive left by a transition that crashed mid-way."""
    if not os.path.lexists(transition_manifest_path()):
        return
    with _account_transition_lock():
        failed = resolve_transition_archive()
    if failed:
        raise PendingStoreError("An interrupted account change could not be settled: %s" % failed, 0)


def commit_account_transition(new_config):
    """Commit a workspace switch / key change / Clear Key (caller holds _account_transition_lock) so
    the old account's unsent queue stays recoverable until the new config is durably committed:
    1. record the old config (exact-bytes digest and scope) and the new scope in a durable
       manifest, then rename (never delete) the queue and marker copies to archives and fsync their
       directories; 2. durably write the new config (file and directory fsync; any failure raises);
    3. settle by the config on disk (resolve_transition_archive): restore the archives if the old
       config is still in force, delete them only once the new config is positively read and
       durable, otherwise keep them and refuse. A crash at any point is settled the same way on the
       next command."""
    _finish_completed_records()  # stale / completed decision records never apply to what is archived next
    if _set_aside_op_incomplete():
        raise PendingStoreError("%s — nothing was changed" % SET_ASIDE_INCOMPLETE_MSG, 0)
    pending_left = resolve_transition_archive()  # never stack a second archive on an unsettled one
    if pending_left:
        raise PendingStoreError("An interrupted account change could not be settled: %s — nothing was changed" % pending_left, 0)
    # No manifest: any archive left is from a committed transition (deleting it failed then). It must
    # not be mistaken for this transition's archive if this one has to restore.
    orphan = _discard_archived_queue()
    if orphan:
        raise PendingStoreError("Could not remove an old discarded queue archive %s — nothing was changed" % orphan, 0)
    old_digest, old_config, problem = _read_config_state()
    if old_digest is None:
        raise PendingStoreError("Could not read the current Clockify settings: %s — nothing was changed" % problem, 0)
    new_scope = _scope_of(new_config)
    old_scope = _scope_of(old_config or {})
    if new_scope == old_scope:
        raise PendingStoreError("Internal error: an account change must start a new account generation — nothing was changed", 0)
    manifest_path = transition_manifest_path()
    try:
        _write_private_json(
            manifest_path,
            {"version": 2, "id": uuid.uuid4().hex, "scope": old_scope, "newScope": new_scope,
             "oldConfigDigest": old_digest, "at": utc_stamp(now_utc())},
            indent=None,
            durable=True,
        )
    except OSError as error:
        try:
            manifest_path.unlink()  # nothing was archived yet: a manifest that is not durable means nothing
        except OSError:
            pass
        raise PendingStoreError("Could not set aside the local queue (%s) — nothing was changed" % (error,), 0) from error

    def _abort(reason, error):
        failed = _restore_archived_queue()  # renames back and fsyncs; "" only once durable
        if not failed:
            try:
                _note_cleanup(_retire_record(manifest_path, {"version": 2, "state": "completed", "outcome": "aborted"}))
            except OSError:
                pass  # left in its previous state: settled by scope (the old config), restore finds nothing
            raise PendingStoreError("%s — nothing was changed" % reason, 0) from error
        raise PendingStoreError(
            "%s — nothing was changed; the queued changes are kept in %s (restore pending: %s)" % (reason, _archive_names(), failed), 0
        ) from error

    for path in _queue_state_paths():
        try:
            os.replace(path, _archive_path(path))  # a rename moves a link itself, never its target
        except FileNotFoundError:
            continue
        except OSError as error:
            _abort("Could not set aside the local queue file %s (%s)" % (path, error), error)
    try:
        _fsync_dirs(_queue_state_paths())
    except OSError as error:
        _abort("Could not make setting aside the local queue durable (%s)" % (error,), error)
    save_error = None
    try:
        save_config(new_config, durable=True)
    except OSError as error:
        save_error = error
    # Settle by what is actually on disk: the archive is restored if the old config is still in force
    # and deleted only once the new config is positively read and durable; otherwise it is kept.
    failed = resolve_transition_archive()
    _, current, _ = _read_config_state()
    committed = (not failed) and current is not None and _scope_of(current) == new_scope
    if committed:
        clear_cache()
        return
    if failed and current is not None and _scope_of(current) == new_scope:
        raise PendingStoreError(
            "Could not confirm the new Clockify settings were saved (%s); %s" % (save_error or "not durable", failed), 0
        )
    raise PendingStoreError(
        "Could not save the new Clockify settings (%s) — nothing was changed; your queued changes are kept%s"
        % (save_error or "not written", (" (restore pending: %s)" % failed) if failed else ""),
        0,
    )


CLEAR_BLOCKED_MSG = (
    "Clear failed for these queued changes; they will not be sent until you press Sync Now / Retry Sync "
    "or Clear succeeds"
)


def write_clear_block(op_ids):
    """Durably record the opIds Clear failed to drop. Atomic write of every copy; returns the paths
    written. Raises OSError only if no copy could be written (then the block cannot be enforced)."""
    record = {
        "version": 2,
        "opIds": sorted({str(x) for x in (op_ids or []) if x}),
        "authEpoch": str(load_config().get("authEpoch") or ""),
        "pendingPath": str(pending_path()),
        "at": utc_stamp(now_utc()),
    }
    written, last_error = [], None
    for path in clear_block_paths():
        try:
            _write_private_json(path, record, indent=None, durable=True)
            written.append(path)
        except OSError as error:
            last_error = error
    if not written:
        raise last_error or OSError("no location for the clear-blocked marker")
    return written


QUEUE_NOT_DURABLE_PREFIX = "the local queue's removal is not yet confirmed on disk "


def remove_clear_block():
    """Remove every copy, checking each. Returns "" on success, else a description of the copy that
    could not be removed (the block then stays in force). The queue directory is fsynced first, so
    the hold is never lifted before the queue state that justified lifting it (e.g. the removal of
    pending.json by Clear) is durable; the markers' own removal is fsynced afterwards."""
    try:
        _fsync_dirs([pending_path()])
    except OSError as error:
        return QUEUE_NOT_DURABLE_PREFIX + "(%s)" % (error,)
    released = {"version": 2, "released": True, "opIds": [], "pendingPath": str(pending_path()), "at": utc_stamp(now_utc())}
    failed = []
    for path in clear_block_paths():
        if not os.path.lexists(path):
            continue
        try:
            _note_cleanup(_retire_record(path, released))
        except OSError as error:
            failed.append("%s (%s)" % (path, error))  # still holding: the hold stays, as reported
    return "; ".join(failed)


def _clear_block():
    """(op ids a failed Clear holds back, damaged): the union over every copy. A copy positively
    written for another config dir or account generation, or marked released, holds nothing here. One
    that exists but cannot be read as a marker is damaged: it may name any op, so it holds them all
    until the user sends or clears the queue (both replace the marker)."""
    blocked, damaged = set(), False
    epoch = str(load_config().get("authEpoch") or "")
    for path in clear_block_paths():
        try:
            raw = _read_state_bytes(path)
            data = json.loads(raw.decode("utf-8")) if raw is not None else None
        except (StateFileError, ValueError, RecursionError):
            damaged = True
            continue
        if raw is None:
            continue
        if not isinstance(data, dict) or data.get("version") != 2:
            damaged = True
            continue
        if data.get("released") is True:
            continue
        target, stamp = data.get("pendingPath"), data.get("authEpoch", epoch)
        if isinstance(target, str) and target and target != str(pending_path()):
            continue
        if isinstance(stamp, str) and stamp != epoch:
            continue  # written under another account generation: it never holds this one's queue
        ids = data.get("opIds")
        if not target or not isinstance(target, str) or not isinstance(stamp, str) \
                or not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
            damaged = True
            continue
        blocked.update(x for x in ids if x)
    return blocked, damaged


def clear_block_op_ids():
    """The op ids named by valid failed-Clear markers (see _clear_block for damaged ones)."""
    return _clear_block()[0]


def clear_block_active():
    """True while a marker copy names an op or is damaged."""
    blocked, damaged = _clear_block()
    return bool(blocked) or damaged


def hold_queue_after_failed_clear():
    """Fail closed after a failed Clear (caller holds the sync + state locks): flag every queued op
    clearHeld in pending.json and write both marker copies with their IDs. Returns None if at least
    one of them persisted, else an error describing why the queue could not be held."""
    errors = []
    try:
        data = _read_pending_for_write()
    except PendingStoreError as error:
        data = None  # never rewrite a queue file that could not be read: leave it exactly as it is
        errors.append("queue flags: %s" % (error,))
    ops = data.get("ops") if isinstance(data, dict) and isinstance(data.get("ops"), list) else []
    ids = [str(o.get("opId") or "") for o in ops if isinstance(o, dict)]
    flags_ok = False
    if data:
        try:
            flagged = dict(data, ops=[dict(o, clearHeld=True) if isinstance(o, dict) else o for o in ops])
            _write_private_json(pending_path(), flagged, indent=None, durable=True)
            flags_ok = True
        except OSError as error:
            errors.append("queue flags: %s" % (error,))
    if data is None:
        return OSError("; ".join(errors))  # the queue could not be read, so nothing can be held
    try:
        write_clear_block(ids)
        markers_ok = True
    except OSError as error:
        markers_ok = False
        errors.append("markers: %s" % (error,))
    return None if (flags_ok or markers_ok) else OSError("; ".join(errors))


def clear_block_state(ops):
    """(message, True) while a failed Clear holds the queue: while ANY held op is queued nothing is
    replayed, because the queue is FIFO and later ops would push the held head ops out with them.
    Once none remain, leftover markers are removed; if a copy cannot be removed the hold stays."""
    if held_op_ids(ops):
        return CLEAR_BLOCKED_MSG, True
    if not clear_block_active():
        return "", False
    failed = remove_clear_block()
    if failed.startswith(QUEUE_NOT_DURABLE_PREFIX):
        return "The failed-Clear hold stays until %s; it is lifted automatically once it is" % failed, True
    if failed:
        return "Could not remove the failed-Clear marker %s; queued changes stay held until it is removed" % failed, True
    return "", False


CONFIRMED_IDS_MAX = 200
CONFIRMED_IDS_MAX_AGE_SEC = 14 * 86400


def load_confirmed_ids(workspace_id, user_id, auth_fingerprint):
    """local:<id> -> server entry ID for queued/unconfirmed entries Clockify has since confirmed.

    Kept outside pending.json so it survives the queue emptying: a later action bound to a local
    timer the panel still shows is redirected to that timer's server ID instead of being dropped
    or applied to whatever is running now.
    """
    data = _read_json_dict(confirmed_ids_path())
    if (
        data.get("version") != CACHE_VERSION
        or str(data.get("workspaceId") or "") != str(workspace_id or "")
        or str(data.get("userId") or "") != str(user_id or "")
        or str(data.get("authFingerprint") or "") != str(auth_fingerprint or "")
    ):
        return {}
    ids = data.get("ids")
    if not isinstance(ids, dict):
        return {}
    return {str(k): str((v or {}).get("id") or "") for k, v in ids.items() if isinstance(v, dict) and (v or {}).get("id")}


def _record_confirmed_id_locked(workspace_id, user_id, auth_fingerprint, local_id, server_id):
    """Caller must hold _state_lock."""
    lid, sid = str(local_id or ""), str(server_id or "")
    if not lid.startswith("local:") or not sid:
        return
    data = _read_json_dict(confirmed_ids_path())
    same_scope = (
        data.get("version") == CACHE_VERSION
        and str(data.get("workspaceId") or "") == str(workspace_id)
        and str(data.get("userId") or "") == str(user_id)
        and str(data.get("authFingerprint") or "") == str(auth_fingerprint)
    )
    ids = dict(data.get("ids") or {}) if same_scope and isinstance(data.get("ids"), dict) else {}
    now_ts = now_utc()
    ids[lid] = {"id": sid, "at": utc_stamp(now_ts)}
    cutoff = now_ts - timedelta(seconds=CONFIRMED_IDS_MAX_AGE_SEC)
    kept = sorted(
        ((k, v) for k, v in ids.items() if isinstance(v, dict) and (parse_stamp(v.get("at")) or now_ts) >= cutoff),
        key=lambda kv: str(kv[1].get("at") or ""),
    )[-CONFIRMED_IDS_MAX:]
    try:
        _write_private_json(
            confirmed_ids_path(),
            {
                "version": CACHE_VERSION,
                "workspaceId": str(workspace_id),
                "userId": str(user_id),
                "authFingerprint": str(auth_fingerprint),
                "ids": dict(kept),
            },
            indent=None,
            durable=True,
        )
    except OSError:
        # Fail-safe: a missing mapping makes a later action on that local ID refused (409), never
        # applied to another entry. Not raised: the server already confirmed the op being committed.
        pass


# ----------------------------------------------------- leveldb / jwt auth

def _snappy_decompress(data):
    """Pure-Python Snappy block decompressor for LevelDB SSTable blocks."""
    pos = 0
    shift = 0
    while pos < len(data):
        b = data[pos]
        pos += 1
        if not (b & 0x80):
            break
        shift += 7
    out = bytearray()
    while pos < len(data):
        tag = data[pos]
        pos += 1
        kind = tag & 0x03
        if kind == 0:
            length = (tag >> 2) + 1
            if length > 60:
                extra = length - 60
                length = int.from_bytes(data[pos:pos + extra], "little") + 1
                pos += extra
            out.extend(data[pos:pos + length])
            pos += length
        else:
            if kind == 1:
                length = ((tag >> 2) & 0x07) + 4
                offset = ((tag & 0xE0) << 3) | data[pos]
                pos += 1
            elif kind == 2:
                length = (tag >> 2) + 1
                offset = int.from_bytes(data[pos:pos + 2], "little")
                pos += 2
            else:
                length = (tag >> 2) + 1
                offset = int.from_bytes(data[pos:pos + 4], "little")
                pos += 4
            if offset <= 0 or offset > len(out):
                raise ValueError("invalid snappy offset")
            for _ in range(length):
                out.append(out[-offset])
    return bytes(out)


def _read_varint(buf, pos):
    res = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            return res, pos
        shift += 7
    return res, pos


def _read_ldb_blocks(raw):
    """Extract and decompress data blocks from a LevelDB .ldb SSTable."""
    if len(raw) < 48:
        return raw
    footer = raw[-48:]
    try:
        _, p = _read_varint(footer, 0)
        _, p = _read_varint(footer, p)
        idx_off, p = _read_varint(footer, p)
        idx_sz, p = _read_varint(footer, p)
        if idx_off + idx_sz >= len(raw):
            return raw
        idx_block = raw[idx_off:idx_off + idx_sz]
        if raw[idx_off + idx_sz] == 1:
            idx_block = _snappy_decompress(idx_block)
        num_restarts = int.from_bytes(idx_block[-4:], "little")
        entries_end = len(idx_block) - 4 * (1 + num_restarts)
        p = 0
        out = bytearray()
        while p < entries_end:
            _, p = _read_varint(idx_block, p)
            non_shared, p = _read_varint(idx_block, p)
            val_len, p = _read_varint(idx_block, p)
            p += non_shared
            val = idx_block[p:p + val_len]
            p += val_len
            boff, vp = _read_varint(val, 0)
            bsz, vp = _read_varint(val, vp)
            if boff + bsz >= len(raw):
                continue
            bdata = raw[boff:boff + bsz]
            btype = raw[boff + bsz]
            out.extend(_snappy_decompress(bdata) if btype == 1 else bdata)
        return bytes(out)
    except Exception:
        return raw


def _decode_jwt_claims(token):
    try:
        parts = str(token).split(".")
        if len(parts) != 3:
            return None
        b64 = parts[1] + ("=" * (-len(parts[1]) % 4))
        claims = json.loads(base64.urlsafe_b64decode(b64).decode("utf-8"))
        return claims if isinstance(claims, dict) else None
    except Exception:
        return None


def _discover_desktop_access_token():
    """Find newest active access JWT in Clockify Desktop storage (read-only, in memory)."""
    access_candidates = []
    now_ts = time.time()

    ldb_dir = clockify_desktop_leveldb_dir()
    if not ldb_dir.is_dir():
        return ""

    jwt_re = re.compile(rb"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
    for fn in sorted(glob.glob(str(ldb_dir / "*"))):
        if not (fn.endswith(".ldb") or fn.endswith(".log")):
            continue
        try:
            raw = _read_state_bytes(fn, DESKTOP_STORAGE_FILE_CAP)  # never hangs on a FIFO, never unbounded
        except StateFileError:
            continue
        if raw is None:
            continue
        blobs = [raw]
        if fn.endswith(".ldb"):
            blobs.append(_read_ldb_blocks(raw))
        for blob in blobs:
            for m in jwt_re.finditer(blob):
                tok = m.group(0).decode("ascii", "ignore")
                claims = _decode_jwt_claims(tok)
                if not claims or str(claims.get("type") or "") != "access":
                    continue
                iat = int(claims.get("iat") or 0)
                exp = int(claims.get("exp") or 0)
                if exp > now_ts + 30:
                    access_candidates.append((iat, exp, tok))

    if not access_candidates:
        return ""
    access_candidates.sort(key=lambda item: item[0])
    return access_candidates[-1][2]


def _check_credential(credential):
    """Refuse a key that cannot be a header value before anything uses it: http.client would put the
    whole key in its error. The message never contains any of it."""
    if re.search(r"[^\x20-\x7e]", str(credential or "")):
        raise ApiError("The Clockify API key contains control or non-ASCII characters, so it was not used; "
                       "copy it again from Clockify")


def resolve_auth(config):
    """Return (credential, header_name, auth_source) or ('', '', '')."""
    key = str(config.get("apiKey") or os.environ.get("CLOCKIFY_API_KEY") or "").strip()
    if key:
        return key, "X-Api-Key", "api-key"

    if config.get("useDesktopSession") is True:
        tok = _discover_desktop_access_token()
        if tok:
            return tok, "X-Auth-Token", "desktop-app"

    return "", "", ""


def _is_desktop_session_expired(config):
    """True when the user opted into Desktop-session mode but no active access JWT is available."""
    if not isinstance(config, dict):
        return False
    if str(config.get("apiKey") or os.environ.get("CLOCKIFY_API_KEY") or "").strip():
        return False
    return config.get("useDesktopSession") is True


# -------------------------------------------------------------------- http

class Api:
    """Resilient HTTP/1.1 client with CloudFront IP failover for api.clockify.me."""

    def __init__(self, credential, header_name="X-Api-Key", preferred="", auth_source="", config=None, addresses=None, ssl_context=None):
        _check_credential(credential)
        self.credential = credential
        self.header_name = header_name
        self.auth_source = auth_source
        self.config = config if config is not None else {}
        self.addresses = list(addresses) if addresses is not None else self._resolve()
        self.ssl_context = ssl_context if ssl_context is not None else ssl.create_default_context()
        self.connection = None
        self.address = None
        self.preferred = str(preferred or "")
        self.good_host = ""

    def clone(self):
        """Create an independent socket client sharing DNS results and TLS context for worker threads."""
        preferred = self.good_host or self.preferred
        return Api(
            self.credential,
            self.header_name,
            preferred,
            auth_source=self.auth_source,
            config=self.config,
            addresses=self.addresses,
            ssl_context=self.ssl_context,
        )

    @staticmethod
    def _resolve():
        # Prefer IPv4 lookup first to avoid dual-stack resolver delays (~1ms vs ~140ms).
        infos = []
        last_error = None
        for family in (socket.AF_INET, socket.AF_UNSPEC):
            try:
                infos = socket.getaddrinfo(HOST, 443, family, socket.SOCK_STREAM)
                if infos:
                    break
            except OSError as error:
                last_error = error
        if not infos:
            if last_error is not None:
                raise ApiError("Could not resolve %s: %s" % (HOST, last_error)) from last_error
            raise ApiError("Could not resolve %s" % HOST)
        ordered = []
        for info in infos:
            address = (info[0], info[4])
            if address not in ordered:
                ordered.append(address)
        if not ordered:
            raise ApiError("Could not resolve %s" % HOST)
        return ordered

    def _open(self, family, sockaddr):
        raw = socket.socket(family, socket.SOCK_STREAM)
        raw.settimeout(TIMEOUT)
        raw.connect(sockaddr)
        secure = self.ssl_context.wrap_socket(raw, server_hostname=HOST)
        connection = http.client.HTTPSConnection(HOST, 443, timeout=TIMEOUT)
        connection.sock = secure
        return connection

    def _close(self):
        if self.connection is not None:
            try:
                self.connection.close()
            except OSError:
                pass
        self.connection = None

    def call(self, method, path, body=None, params=None, no_resend=False):
        """Reads (GET/HEAD/OPTIONS) may fail over to another address and be re-sent. Writes
        (POST/PUT/PATCH/DELETE) are never re-sent once the request may have reached Clockify: they
        fail over only before a request was sent, and a later failure raises
        ApiError(ambiguous=True) so the caller re-reads instead of replaying a stale body.
        no_resend=True applies the write rule to any method."""
        http_method = str(method or "").strip().upper()
        _check_request_scope()  # bound to the account/workspace the locked caller read; refuse if replaced
        if self.auth_source == "desktop-app" and http_method not in ("GET", "HEAD", "OPTIONS"):
            raise ApiError(
                "Clockify Desktop session is read-only. Add a personal API key in Settings to start, stop, or edit entries."
            )
        target = API_PATH + path
        if params:
            target += "?" + urllib.parse.urlencode(params)
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            self.header_name: self.credential,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": user_agent(),
        }

        candidates = []
        if self.address is not None:
            candidates.append(self.address)
        candidates.extend(a for a in self.addresses if a != self.address and a[1][0] == self.preferred)
        candidates.extend(a for a in self.addresses if a != self.address and a[1][0] != self.preferred)

        is_idempotent = http_method in ("GET", "HEAD", "OPTIONS") and not no_resend
        failure = None
        expiry = monotonic() + DEADLINE
        while candidates and monotonic() < expiry:
            candidate = candidates.pop(0)
            reused = self.connection is not None and self.address == candidate
            request_attempted = False
            try:
                if not reused:
                    self._close()
                    self.connection = self._open(*candidate)
                    self.address = candidate
                request_attempted = True
                self.connection.request(method, target, payload, headers)
                response = self.connection.getresponse()
                raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw_bytes) > MAX_RESPONSE_BYTES:
                    self._close()
                    raise ApiError("Clockify response exceeded size limit", ambiguous=(not is_idempotent))
                raw = raw_bytes.decode("utf-8", "replace")
            except (OSError, http.client.HTTPException) as error:
                self._close()
                if request_attempted and not is_idempotent:
                    raise ApiError(
                        "Clockify did not answer after sending request (%s)" % (describe(error),),
                        0,
                        ambiguous=True,
                    ) from error
                failure = error
                if reused and not is_timeout(error):
                    candidates.insert(0, candidate)
                continue
            self.good_host = candidate[1][0]
            retry_after = _parse_retry_after(response.getheader("Retry-After")) if response.status == 429 else 0
            ws_id = _workspace_id_from_path(path)
            if ws_id:
                record_workspace_request(ws_id, response.status, retry_after=retry_after)
            return self._decode(
                response.status,
                raw,
                retry_after=retry_after,
                ambiguous=(not is_idempotent and response.status >= 500),  # a 5xx may follow a commit
                write=not is_idempotent,
            )

        raise ApiError("Clockify did not answer (%s)" % (describe(failure),))

    @staticmethod
    def _decode(status, raw, retry_after=0, ambiguous=False, write=False):
        """write=True for a request that may change data (anything Api.call never re-sends). A write
        answered with a non-error status that is not 2xx, or a 2xx whose body cannot be parsed, has an
        unknown outcome: Clockify may already have applied it. That is raised as ambiguous (like a
        lost response) so create checkpoints are kept and edits/stops/deletes are re-read, never
        treated as a definitive rejection."""
        if status >= 400:
            raise ApiError(status_message(status, raw), status, retry_after=retry_after, ambiguous=ambiguous)
        if write and not 200 <= status < 300:
            raise ApiError(
                "Clockify answered HTTP %d to a change; it may or may not have been applied" % status, 0, ambiguous=True
            )
        if not 200 <= status < 300:
            raise ApiError(status_message(status, raw), status)  # e.g. a redirect: never read as data
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except ValueError as error:
            if write:
                raise ApiError(
                    "Clockify accepted the change but its response could not be read; it may have been applied",
                    0,
                    ambiguous=True,
                ) from error
            raise ApiError("Could not parse the Clockify response", ambiguous=ambiguous) from error


def is_timeout(error):
    return isinstance(error, (TimeoutError, socket.timeout))


def describe(error):
    if error is None:
        return "no route answered"
    if is_timeout(error):
        return "timed out after %ds" % TIMEOUT
    return str(error) or error.__class__.__name__


def _parse_retry_after(value):
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        seconds = int(float(text))
    except ValueError:
        return 0
    return max(0, min(3600, seconds))


def status_message(status, raw):
    detail = ""
    custom = ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            detail = str(parsed.get("message") or "").strip()
            custom = str(parsed.get("customMessage") or "").strip()
    except ValueError:
        detail = ""
        custom = ""
    if status == 401:
        return custom or detail or "Clockify rejected credentials"
    if status == 403:
        return custom or detail or "Clockify denied the request"
    if status == 404:
        return custom or detail or "Clockify resource not found"
    if status == 429:
        if custom:
            return custom
        if detail and detail.lower() not in ("too many requests", "too many requests!"):
            return detail
        return "Clockify rate limit reached, try again later"
    return custom or detail or ("Clockify returned HTTP %d" % status)


# --------------------------------------------------------------------- time

def now_utc():
    return datetime.now(timezone.utc)


def utc_stamp(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_stamp(value):
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def local_midnight(moment):
    return moment.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)


def week_start(moment, first_day):
    today = local_midnight(moment)
    weekday = today.weekday()
    offset = (weekday + 1) % 7 if str(first_day).lower() == "sunday" else weekday
    return today - timedelta(days=offset)


def parse_user_datetime(value, date_hint="", fallback_dt=None):
    """Parse ISO-8601 or HH:MM[:SS] (with optional date_hint) into UTC datetime."""
    text = str(value or "").strip()
    if not text:
        raise ApiError("Time value cannot be empty")
    if "T" in text or len(text) > 8:
        parsed = parse_stamp(text)
        if parsed is None:
            raise ApiError("Invalid date/time format: %s" % text)
        return parsed.astimezone(timezone.utc)

    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if not m:
        raise ApiError("Time must be HH:MM (24h), got: %s" % text)
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        raise ApiError("Invalid clock time: %s" % text)

    local_now = datetime.now().astimezone()
    hint = str(date_hint or "").strip().lower()
    if not hint or hint == "today":
        base_date = fallback_dt.astimezone().date() if fallback_dt else local_now.date()
    elif hint == "yesterday":
        base_date = local_now.date() - timedelta(days=1)
    else:
        try:
            base_date = datetime.strptime(hint, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ApiError("Date must be today, yesterday, or YYYY-MM-DD") from exc

    local_dt = datetime(base_date.year, base_date.month, base_date.day, hh, mm, ss, tzinfo=local_now.tzinfo)
    return local_dt.astimezone(timezone.utc)


def friendly_date_label(local_dt, today_date):
    d = local_dt.date()
    if d == today_date:
        return "Today"
    if d == today_date - timedelta(days=1):
        return "Yesterday"
    return local_dt.strftime("%a, %d %b")


# ------------------------------------------------------------------ reading

def _worker_api(api):
    return api.clone() if isinstance(api, Api) else api


def identity(config, api):
    user = api.call("GET", "/user") or {}
    user_id = str(user.get("id") or "")
    workspace_id = str(
        config.get("workspaceId")
        or user.get("activeWorkspace")
        or user.get("defaultWorkspace")
        or ""
    )
    if not user_id or not workspace_id:
        raise ApiError("Clockify did not return a user and workspace")
    settings = user.get("settings") if isinstance(user.get("settings"), dict) else {}
    raw_ws = str(settings.get("weekStart") or "").strip().lower()
    ws_pref = raw_ws if raw_ws in ("monday", "sunday") else ""
    return Identity(
        user_id,
        workspace_id,
        str(user.get("name") or user.get("email") or ""),
        str(user.get("email") or ""),
        week_start=ws_pref,
    )


def fast_identity(config, api, force_network=False):
    """Reuse cached user/workspace ids when available to avoid an extra /user round-trip."""
    if not force_network:
        auth_fp = _credential_fingerprint(api.credential, api.auth_source)
        if auth_fp:
            cache = load_cache(auth_fingerprint=auth_fp)
            ws_id = str(config.get("workspaceId") or cache.get("workspaceId") or "")
            user_id = str(cache.get("userId") or "")
            if user_id and ws_id and str(cache.get("workspaceId") or "") == ws_id:
                return Identity(
                    user_id,
                    ws_id,
                    str(cache.get("userName") or ""),
                    str(cache.get("userEmail") or ""),
                )
    return identity(config, api)


def fetch_workspaces(api):
    out = []
    for ws in api.call("GET", "/workspaces") or []:
        ws_id = str(ws.get("id") or "")
        if ws_id:
            out.append({"id": ws_id, "name": str(ws.get("name") or "Workspace")})
    return out


def fetch_projects_with_tasks(workspace_id, api):
    projects = []
    for page in range(1, PAGE_LIMIT + 1):
        batch = api.call(
            "GET",
            "/workspaces/%s/projects" % workspace_id,
            params={"archived": "false", "page-size": PAGE_SIZE, "page": page},
        ) or []
        for project in batch:
            projects.append({
                "id": str(project.get("id") or ""),
                "name": str(project.get("name") or ""),
                "color": str(project.get("color") or ""),
                "clientId": str(project.get("clientId") or ""),
                "clientName": str(project.get("clientName") or ""),
                "billable": bool(project.get("billable")),
                "public": bool(project.get("public")),
                "tasks": [],
            })
        if len(batch) < PAGE_SIZE:
            break
    projects.sort(key=lambda p: p["name"].lower())

    targets = [p for p in projects[:MAX_TASK_PROJECTS] if p["id"]]

    def _load_tasks(project, client):
        try:
            tasks_raw = client.call(
                "GET",
                "/workspaces/%s/projects/%s/tasks" % (workspace_id, project["id"]),
                params={"is-active": "true", "page-size": PAGE_SIZE},
            ) or []
            tasks = []
            for t in tasks_raw:
                tid = str(t.get("id") or "")
                if tid:
                    tasks.append({
                        "id": tid,
                        "name": str(t.get("name") or ""),
                        "status": str(t.get("status") or "ACTIVE"),
                        "billable": bool(t.get("billable")),
                    })
            tasks.sort(key=lambda t: t["name"].lower())
            project["tasks"] = tasks
        except ApiError as error:
            if error.code == 429:
                raise
            project["tasks"] = []

    if len(targets) == 1:
        _load_tasks(targets[0], api)
    elif len(targets) > 1:
        with ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
            list(pool.map(lambda p: _load_tasks(p, _worker_api(api)), targets))
    return projects


def fetch_tags(workspace_id, api):
    tags = []
    try:
        batch = api.call(
            "GET",
            "/workspaces/%s/tags" % workspace_id,
            params={"archived": "false", "page-size": PAGE_SIZE},
        ) or []
        for tag in batch:
            tid = str(tag.get("id") or "")
            if tid:
                tags.append({"id": tid, "name": str(tag.get("name") or "")})
    except ApiError as error:
        if error.code == 429:
            raise
    tags.sort(key=lambda t: t["name"].lower())
    return tags


def fetch_clients(workspace_id, api):
    clients = []
    try:
        batch = api.call(
            "GET",
            "/workspaces/%s/clients" % workspace_id,
            params={"archived": "false", "page-size": PAGE_SIZE},
        ) or []
        for client in batch:
            cid = str(client.get("id") or "")
            if cid:
                clients.append({"id": cid, "name": str(client.get("name") or "")})
    except ApiError as error:
        if error.code == 429:
            raise
    clients.sort(key=lambda c: c["name"].lower())
    return clients


def time_entries(ident, api, params, hydrated=True):
    query = {"hydrated": "true"} if hydrated else {}
    query.update(params)
    return api.call(
        "GET",
        "/workspaces/%s/user/%s/time-entries" % (ident.workspace_id, ident.user_id),
        params=query,
    ) or []


def entry_view(entry, projects_by_id, today_date=None, tags_by_id=None):
    if today_date is None:
        today_date = datetime.now().astimezone().date()
    interval = entry.get("timeInterval") or {}
    start = parse_stamp(interval.get("start"))
    end = parse_stamp(interval.get("end"))
    project = entry.get("project") if isinstance(entry.get("project"), dict) else {}
    project_id = str(entry.get("projectId") or project.get("id") or "")
    known = projects_by_id.get(project_id) or {}

    task = entry.get("task") if isinstance(entry.get("task"), dict) else {}
    task_id = str(entry.get("taskId") or task.get("id") or "")
    task_name = str(task.get("name") or "")
    if not task_name and task_id and known.get("tasks"):
        for kt in known["tasks"]:
            if kt.get("id") == task_id:
                task_name = str(kt.get("name") or "")
                break

    tags_raw = entry.get("tags") if isinstance(entry.get("tags"), list) else []
    tag_ids = [str(tid) for tid in (entry.get("tagIds") or []) if tid]
    tag_names = [str(t.get("name") or "") for t in tags_raw if isinstance(t, dict) and t.get("name")]
    if not tag_ids and tags_raw:
        tag_ids = [str(t.get("id") or "") for t in tags_raw if isinstance(t, dict) and t.get("id")]
    if not tag_names and tag_ids and tags_by_id:
        tag_names = [str(tags_by_id[tid].get("name") or "") for tid in tag_ids if tid in tags_by_id and tags_by_id[tid].get("name")]

    start_local = ""
    end_local = ""
    date_iso = ""
    date_label = ""
    if start:
        ls = start.astimezone()
        start_local = ls.strftime("%H:%M")
        date_iso = ls.strftime("%Y-%m-%d")
        date_label = friendly_date_label(ls, today_date)
    if end:
        end_local = end.astimezone().strftime("%H:%M")

    return {
        "id": str(entry.get("id") or ""),
        "description": str(entry.get("description") or "").strip(),
        "projectId": project_id,
        "projectName": str(project.get("name") or known.get("name") or ""),
        "projectColor": str(project.get("color") or known.get("color") or ""),
        "clientName": str(project.get("clientName") or known.get("clientName") or ""),
        "taskId": task_id,
        "taskName": task_name,
        "tagIds": tag_ids,
        "tagNames": tag_names,
        "billable": bool(entry.get("billable")),
        "isLocked": bool(entry.get("isLocked")),
        "start": str(interval.get("start") or ""),
        "end": str(interval.get("end") or ""),
        "startLocal": start_local,
        "endLocal": end_local,
        "dateIso": date_iso,
        "dateLabel": date_label,
        "seconds": max(0, int((end - start).total_seconds())) if start and end else 0,
        "running": start is not None and end is None,
    }


def _bool_pref(config, key, default=False):
    val = config.get(key)
    return bool(default if val is None else val)


def _int_pref(config, key, default, lo, hi):
    try:
        val = int(config.get(key, default))
    except (TypeError, ValueError, OverflowError):
        val = default
    return max(lo, min(hi, val))


def _float_pref(config, key, default, lo, hi):
    try:
        val = float(config.get(key, default))
    except (TypeError, ValueError, OverflowError):
        val = default
    if not math.isfinite(val):
        val = default
    return round(max(lo, min(hi, val)), 2)


def _choice_pref(config, key, allowed, default):
    val = str(config.get(key) or default).strip().lower()
    return val if val in allowed else default


def _default_tag_ids(config):
    tags = config.get("defaultTagIds")
    return [str(t) for t in tags if t] if isinstance(tags, list) else []


def base_payload():
    return {
        "ok": True,
        "configured": False,
        "desktopSessionExpired": False,
        "authSource": "",
        "error": "",
        "note": "",
        "userId": "",
        "userName": "",
        "userEmail": "",
        "workspaceId": "",
        "workspaceName": "",
        "workspaces": [],
        "defaultProjectId": "",
        "defaultTaskId": "",
        "defaultTagIds": [],
        "defaultBillable": False,
        "weekStart": "monday",
        "panelWidth": 560,
        "panelHeight": 740,
        "wrapText": True,
        "timeStepMinutes": 5,
        "quickStepMinutes": 1,
        "durationFormat": "compact",
        "groupSimilarEntries": True,
        "pomodoroEnabled": True,
        "pomodoroAutoTimer": True,
        "pomodoroWorkMin": 25,
        "pomodoroBreakMin": 5,
        "dailyTargetHours": 8.0,
        "weeklyTargetHours": 40.0,
        "stopOnIdle": False,
        "idleStopMin": 240,
        "remindWhenIdle": False,
        "idleRemindMin": 30,
        "refreshRequestsPerHour": 10,
        "refreshRequestsPerHourConfigured": False,
        "hourlyRequestLimit": DEFAULT_HOURLY_LIMIT,
        "showQuotaInFooter": True,
        "quotaLimit": DEFAULT_HOURLY_LIMIT,
        "quotaUsed": 0,
        "quotaRemaining": DEFAULT_HOURLY_LIMIT,
        "quotaResetSec": 0,
        "quotaExhausted": False,
        "pendingCount": 0,
        "pendingConflict": "",
        "pendingCandidates": [],
        "pendingCandidatesMore": 0,
        "pendingConflictOpId": "",
        "pendingConflictToken": "",
        "pendingQueueToken": "",
        "pendingClearBlocked": False,
        "queued": False,
        "running": None,
        "recentEntries": [],
        "todaySeconds": 0,
        "weekSeconds": 0,
        "monthSeconds": 0,
        "todayBillableSeconds": 0,
        "weekBillableSeconds": 0,
        "monthBillableSeconds": 0,
        "loadedStartDate": "",
        "loadedEndDate": "",
        "rangeOnly": False,
        "exportPath": "",
        "projects": [],
        "tags": [],
        "clients": [],
        "fullLoaded": False,
        "fullLoadedAt": "",
        "fetchedAt": "",
    }


def _apply_prefs_to_payload(payload, config):
    time_step = _int_pref(config, "timeStepMinutes", 5, 1, 60)
    default_quick_step = 5 if time_step == 1 else 1
    quick_step = _int_pref(config, "quickStepMinutes", default_quick_step, 1, 60)
    payload.update({
        "defaultProjectId": str(config.get("defaultProjectId") or ""),
        "defaultTaskId": str(config.get("defaultTaskId") or ""),
        "defaultTagIds": _default_tag_ids(config),
        "defaultBillable": _bool_pref(config, "defaultBillable", False),
        "weekStart": _choice_pref(config, "weekStart", ("monday", "sunday"), "monday"),
        "panelWidth": _int_pref(config, "panelWidth", 560, 380, 1000),
        "panelHeight": _int_pref(config, "panelHeight", 740, 420, 1200),
        "wrapText": _bool_pref(config, "wrapText", True),
        "timeStepMinutes": time_step,
        "quickStepMinutes": quick_step,
        "durationFormat": _choice_pref(config, "durationFormat", ("compact", "full", "decimal"), "compact"),
        "groupSimilarEntries": _bool_pref(config, "groupSimilarEntries", True),
        "pomodoroEnabled": _bool_pref(config, "pomodoroEnabled", True),
        "pomodoroAutoTimer": _bool_pref(config, "pomodoroAutoTimer", True),
        "pomodoroWorkMin": _int_pref(config, "pomodoroWorkMin", 25, 1, 180),
        "pomodoroBreakMin": _int_pref(config, "pomodoroBreakMin", 5, 1, 60),
        "dailyTargetHours": _float_pref(config, "dailyTargetHours", 8.0, 0.0, 24.0),
        "weeklyTargetHours": _float_pref(config, "weeklyTargetHours", 40.0, 0.0, 168.0),
        "stopOnIdle": _bool_pref(config, "stopOnIdle", False),
        "idleStopMin": _int_pref(config, "idleStopMin", 240, 5, 1440),
        "remindWhenIdle": _bool_pref(config, "remindWhenIdle", False),
        "idleRemindMin": _int_pref(config, "idleRemindMin", 30, 5, 480),
        "refreshRequestsPerHour": _int_pref(config, "refreshRequestsPerHour", 10, 0, 60),
        "refreshRequestsPerHourConfigured": ("refreshRequestsPerHour" in config),
        "hourlyRequestLimit": _int_pref(config, "hourlyRequestLimit", DEFAULT_HOURLY_LIMIT, 0, 5000),
        "showQuotaInFooter": _bool_pref(config, "showQuotaInFooter", True),
    })


def _parse_local_date(date_str):
    text = str(date_str or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ApiError("Date must be YYYY-MM-DD, got: %s" % text) from exc


def _format_hms(seconds):
    total = max(0, int(seconds or 0))
    return "%d:%02d:%02d" % (total // 3600, (total % 3600) // 60, total % 60)


def _compute_period_totals(finished, moment, first_day):
    week_floor = week_start(moment, first_day)
    month_floor = local_midnight(moment).replace(day=1)
    today_floor_dt = local_midnight(moment).astimezone(timezone.utc)
    week_floor_dt = week_floor.astimezone(timezone.utc)
    month_floor_dt = month_floor.astimezone(timezone.utc)

    def _entry_after(entry, floor_dt):
        st = parse_stamp(entry.get("start"))
        return st is not None and st >= floor_dt

    today_entries = [e for e in finished if _entry_after(e, today_floor_dt)]
    week_entries = [e for e in finished if _entry_after(e, week_floor_dt)]
    month_entries = [e for e in finished if _entry_after(e, month_floor_dt)]
    return {
        "todaySeconds": sum(e["seconds"] for e in today_entries),
        "weekSeconds": sum(e["seconds"] for e in week_entries),
        "monthSeconds": sum(e["seconds"] for e in month_entries),
        "todayBillableSeconds": sum(e["seconds"] for e in today_entries if e["billable"]),
        "weekBillableSeconds": sum(e["seconds"] for e in week_entries if e["billable"]),
        "monthBillableSeconds": sum(e["seconds"] for e in month_entries if e["billable"]),
    }


def _dedupe_sort_entries(entries, today_date):
    seen = set()
    cleaned = []
    for e in entries:
        eid = str(e.get("id") or "")
        if not eid or eid in seen or e.get("running"):
            continue
        seen.add(eid)
        st = parse_stamp(e.get("start"))
        if st:
            e = dict(e)
            e["dateLabel"] = friendly_date_label(st.astimezone(), today_date)
        cleaned.append(e)
    cleaned.sort(key=lambda item: str(item.get("start") or ""), reverse=True)
    return cleaned[:MAX_RECENT_ENTRIES]


def snapshot(config, api, ident, full=False, auth_source="", start_date="", end_date="", use_cache=True):
    expected_auth_sig = _auth_signature(config)
    auth_fp = _credential_fingerprint(api.credential, auth_source or api.auth_source)
    cache = load_cache(ident.workspace_id, user_id=ident.user_id, auth_fingerprint=auth_fp) if (use_cache and ident.workspace_id and ident.user_id and auth_fp) else {}
    local_tz = datetime.now().astimezone().tzinfo
    today_date = datetime.now().astimezone().date()
    moment = now_utc()
    if ident.week_start and "weekStart" not in config:
        config["weekStart"] = ident.week_start
        update_config_guarded(expected_auth_sig, {"weekStart": ident.week_start})
    first_day = str(config.get("weekStart") or ident.week_start or "monday")
    week_floor = week_start(moment, first_day)
    month_floor = local_midnight(moment).replace(day=1)

    req_start = _parse_local_date(start_date) if str(start_date or "").strip() else None
    req_end = _parse_local_date(end_date) if str(end_date or "").strip() else None
    is_custom_range = req_start is not None or req_end is not None

    can_incremental = bool(
        use_cache
        and not full
        and not is_custom_range
        and isinstance(cache.get("recentEntries"), list)
        and cache.get("loadedStartDate")
    )

    if req_start is not None:
        history_floor = datetime(req_start.year, req_start.month, req_start.day, 0, 0, 0, tzinfo=local_tz).astimezone(timezone.utc)
        incr_floor_iso = ""
    elif can_incremental:
        incr_date = today_date - timedelta(days=INCREMENTAL_SYNC_DAYS)
        incr_floor_iso = incr_date.strftime("%Y-%m-%d")
        history_floor = datetime(incr_date.year, incr_date.month, incr_date.day, 0, 0, 0, tzinfo=local_tz).astimezone(timezone.utc) - timedelta(hours=12)
    else:
        incr_floor_iso = ""
        history_floor = min(week_floor, month_floor, local_midnight(moment) - timedelta(days=MAX_ENTRY_DAYS))

    if req_end is not None:
        end_local_dt = datetime(req_end.year, req_end.month, req_end.day, 23, 59, 59, tzinfo=local_tz).astimezone(timezone.utc)
        # Pad +2 days to work around Clockify's zoned end-filter quirk in UTC+ timezones.
        query_end = end_local_dt + timedelta(days=2)
    else:
        query_end = moment + timedelta(days=2)

    def _fetch_entries_window(client):
        page_sz = PAGE_SIZE
        max_pages = 6 if is_custom_range else (3 if can_incremental else 4)
        out = []
        # Skip redundant server hydration when we already have workspace project/tag metadata.
        needs_hydration = full or not (cache.get("projects") and cache.get("tags") is not None)
        for page in range(1, max_pages):
            batch = time_entries(
                ident,
                client,
                {
                    "start": utc_stamp(history_floor),
                    "end": utc_stamp(query_end),
                    "page-size": page_sz,
                    "page": page,
                },
                hydrated=needs_hydration,
            )
            out.extend(batch)
            if len(batch) < page_sz:
                break
        return out

    if full:
        with ThreadPoolExecutor(max_workers=5) as pool:
            f_ws = pool.submit(fetch_workspaces, _worker_api(api))
            f_proj = pool.submit(fetch_projects_with_tasks, ident.workspace_id, _worker_api(api))
            f_tags = pool.submit(fetch_tags, ident.workspace_id, _worker_api(api))
            f_clients = pool.submit(fetch_clients, ident.workspace_id, _worker_api(api))
            f_hist = pool.submit(_fetch_entries_window, _worker_api(api))
            workspaces = f_ws.result()
            projects = f_proj.result()
            tags = f_tags.result()
            clients = f_clients.result()
            raw_window = f_hist.result()
    else:
        workspaces = []
        projects = []
        tags = []
        clients = []
        raw_window = _fetch_entries_window(api)

    hydrate_projects = projects if full else (cache.get("projects") or [])
    hydrate_tags = tags if full else (cache.get("tags") or [])
    projects_by_id = {p["id"]: p for p in hydrate_projects if p.get("id")}
    tags_by_id = {t["id"]: t for t in hydrate_tags if t.get("id")}

    entries = [entry_view(e, projects_by_id, today_date, tags_by_id) for e in raw_window]
    running = None if is_custom_range else next((e for e in entries if e["running"]), None)
    finished = [e for e in entries if not e["running"]]

    if req_start is not None:
        s_iso = req_start.strftime("%Y-%m-%d")
        finished = [e for e in finished if e["dateIso"] >= s_iso]
    if req_end is not None:
        e_iso = req_end.strftime("%Y-%m-%d")
        finished = [e for e in finished if e["dateIso"] <= e_iso]

    if can_incremental and incr_floor_iso:
        fresh = [e for e in finished if e["dateIso"] >= incr_floor_iso]
        older = [e for e in (cache.get("recentEntries") or []) if str(e.get("dateIso") or "") < incr_floor_iso]
        finished = _dedupe_sort_entries(fresh + older, today_date)

    workspace_name = str(cache.get("workspaceName") or "")
    for ws in workspaces:
        if ws["id"] == ident.workspace_id:
            workspace_name = ws["name"]
            break

    if req_start is not None:
        loaded_start = req_start.strftime("%Y-%m-%d")
    elif can_incremental:
        loaded_start = str(cache.get("loadedStartDate") or history_floor.astimezone().strftime("%Y-%m-%d"))
    else:
        loaded_start = history_floor.astimezone().strftime("%Y-%m-%d")
    loaded_end = req_end.strftime("%Y-%m-%d") if req_end else today_date.strftime("%Y-%m-%d")

    payload = base_payload()
    _apply_prefs_to_payload(payload, config)
    payload.update(_compute_period_totals(finished, moment, first_day))
    payload.update({
        "configured": True,
        "authSource": auth_source,
        "userId": ident.user_id,
        "userName": ident.user_name,
        "userEmail": ident.user_email,
        "workspaceId": ident.workspace_id,
        "workspaceName": workspace_name,
        "workspaces": workspaces,
        "running": running,
        "recentEntries": finished[:MAX_RECENT_ENTRIES],
        "loadedStartDate": loaded_start,
        "loadedEndDate": loaded_end,
        "rangeOnly": is_custom_range,
        "projects": projects,
        "tags": tags,
        "clients": clients,
        "fullLoaded": bool(full),
        "fullLoadedAt": utc_stamp(moment) if full else str(cache.get("fullLoadedAt") or ""),
        "fetchedAt": utc_stamp(moment),
    })
    if use_cache and not is_custom_range:
        save_cache(payload, expected_auth_sig=expected_auth_sig, auth_fingerprint=auth_fp)
    _overlay_and_attach(payload, config, ident.workspace_id, ident.user_id, auth_fp)
    return payload


_UNSET = object()


def _find_active_local_start_idx(ops):
    for idx in range(len(ops) - 1, -1, -1):
        kind = ops[idx].get("kind")
        if kind in ("stop", "discard"):
            return -1
        if kind == "start":
            return idx
    return -1


def _merge_put_body(target_body, patch_body, keep_running=False):
    merged = {
        "start": str(patch_body.get("start") or target_body.get("start") or ""),
        "description": str(patch_body.get("description") if "description" in patch_body else (target_body.get("description") or "")),
        "billable": bool(patch_body["billable"]) if "billable" in patch_body else bool(target_body.get("billable")),
        "tagIds": list(patch_body.get("tagIds")) if "tagIds" in patch_body else list(target_body.get("tagIds") or []),
    }
    if not keep_running:
        end_val = patch_body.get("end") if "end" in patch_body else target_body.get("end")
        if end_val:
            merged["end"] = str(end_val)
    if patch_body.get("projectId"):
        merged["projectId"] = str(patch_body["projectId"])
        if patch_body.get("taskId"):
            merged["taskId"] = str(patch_body["taskId"])
    return merged


def _extract_stop_before_start_op(start_op, end_fallback="", queued_fallback=""):
    end_val = str((start_op.get("body") or {}).get("start") or end_fallback or "")
    stop_op = {
        "opId": uuid.uuid4().hex,
        "kind": "stop",
        "end": end_val,
        "targetEntryId": str(start_op.get("stopTargetEntryId") or ""),
        "queuedAt": str(start_op.get("queuedAt") or queued_fallback or ""),
        "summary": "Stop previous timer",
    }
    if not stop_op["targetEntryId"] and str(start_op.get("stopTargetLocalId") or ""):
        stop_op.pop("targetEntryId", None)
        stop_op["targetLocalId"] = str(start_op["stopTargetLocalId"])
    stop_desc = str(start_op.get("stopTargetDescription") or "").strip()
    if stop_desc:
        stop_op["targetDescription"] = stop_desc
    return stop_op


def _merge_edit_ops(target_op, new_op, keep_running=False):
    """Fold a later edit into an earlier queued edit of the same entry (later changes win; the
    earliest base the user saw is kept for three-way conflict detection on replay)."""
    target_op["body"] = _merge_put_body(target_op.get("body") or {}, new_op.get("body") or {}, keep_running=keep_running)
    if isinstance(target_op.get("changes"), dict) and isinstance(new_op.get("changes"), dict):
        changes = dict(target_op["changes"])
        changes.update(new_op["changes"])
        base = dict(new_op.get("base") or {})
        base.update(target_op.get("base") or {})
        target_op["changes"] = changes
        target_op["base"] = base
    else:
        # Either side is a legacy full-body op (pre-1.3.5 queue): keep full-body replay semantics.
        target_op.pop("changes", None)
        target_op.pop("base", None)
    if not target_op.get("targetDescription") and new_op.get("targetDescription"):
        target_op["targetDescription"] = str(new_op["targetDescription"])
    return target_op


def _is_frozen_create(op):
    """A create whose POST may already have reached Clockify must never be folded or rewritten:
    its body is what reconciliation matches against, and dropping it could orphan a server entry."""
    return isinstance(op, dict) and bool(op.get("createAmbiguous"))


def _append_bound_to_frozen(out, new_op, frozen_op, key="targetLocalId"):
    bound = dict(new_op)
    lid = str(frozen_op.get("localId") or "")
    if key == "stopTargetLocalId":
        bound.pop("stopTargetEntryId", None)
    else:
        bound.pop("targetEntryId", None)
    if lid:
        bound[key] = lid
    out.append(bound)
    return out


_RUNNING_TARGET_KINDS = ("stop", "discard", "split-running", "update-running")


def _compact_and_append_op(ops, new_op, confirmed=None):
    out = [dict(o) for o in (ops or [])]
    new_op = dict(new_op)
    kind = str(new_op.get("kind") or "")
    confirmed = confirmed or {}

    # Binding gate (runs under the state lock, against the queue as it is now):
    # an op only folds into the queued local timer it was issued for.
    if kind in _RUNNING_TARGET_KINDS or (kind == "start" and new_op.get("stopBeforeStart")):
        lkey, skey = ("stopTargetLocalId", "stopTargetEntryId") if kind == "start" else ("targetLocalId", "targetEntryId")
        gate_idx = _find_active_local_start_idx(out)
        active_lid = str(out[gate_idx].get("localId") or "") if gate_idx >= 0 else ""
        bound_lid = str(new_op.get(lkey) or "")
        bound_sid = str(new_op.get(skey) or "")
        if bound_lid:
            if bound_lid != active_lid:
                confirmed_sid = confirmed.get(bound_lid)
                if not confirmed_sid:
                    raise ApiError(
                        "Cannot %s: local timer %s is no longer the running timer here (it was replaced, "
                        "discarded or synced) — nothing was changed; refresh and retry"
                        % (str(new_op.get("summary") or kind).lower(), bound_lid),
                        409,
                    )
                # The local timer the user acted on has been confirmed on Clockify: bind to its server
                # ID and never fold into whatever local timer is queued now.
                new_op[skey] = confirmed_sid
                new_op.pop(lkey, None)
                out.append(new_op)
                return out
        elif bound_sid and gate_idx >= 0:
            # Aimed at a server timer while a queued local timer has replaced it: keep it separate so
            # replay surfaces the conflict instead of stopping/discarding/editing the replacement.
            out.append(new_op)
            return out

    if kind in ("update-entry", "delete-entry"):
        target_local = str(new_op.get("entryId") or "")
        if target_local.startswith("local:") and not any(str(o.get("localId") or "") == target_local for o in out):
            confirmed_sid = confirmed.get(target_local)
            if not confirmed_sid:
                raise ApiError(
                    "Cannot change local entry %s: it is no longer queued (it was removed or synced) — "
                    "nothing was changed; refresh and retry" % target_local,
                    409,
                )
            new_op["entryId"] = confirmed_sid

    active_idx = _find_active_local_start_idx(out)
    if active_idx >= 0 and _is_frozen_create(out[active_idx]):
        frozen = out[active_idx]
        if kind == "start":
            if new_op.get("stopBeforeStart"):
                return _append_bound_to_frozen(out, new_op, frozen, key="stopTargetLocalId")
            out.append(dict(new_op))
            return out
        if kind in ("stop", "discard", "split-running"):
            return _append_bound_to_frozen(out, new_op, frozen)
        if kind == "update-running":
            lid = str(frozen.get("localId") or "")
            if out and out[-1].get("kind") == "update-running" and str(out[-1].get("targetLocalId") or "") == lid:
                _merge_edit_ops(out[-1], new_op, keep_running=True)
                return out
            return _append_bound_to_frozen(out, new_op, frozen)

    if kind in ("update-entry", "delete-entry"):
        target_local = str(new_op.get("entryId") or "")
        if target_local.startswith("local:") and any(
            _is_frozen_create(o) and str(o.get("localId") or "") == target_local for o in out
        ):
            if kind == "update-entry":
                for idx in range(len(out) - 1, -1, -1):
                    op = out[idx]
                    if op.get("kind") == "update-entry" and str(op.get("entryId") or "") == target_local:
                        _merge_edit_ops(out[idx], new_op, keep_running=False)
                        return out
            out.append(dict(new_op))
            return out

    if kind == "start":
        idx = _find_active_local_start_idx(out)
        if idx >= 0 and new_op.get("stopBeforeStart"):
            prev_start = out.pop(idx)
            if prev_start.get("stopBeforeStart"):
                out.insert(idx, _extract_stop_before_start_op(prev_start, queued_fallback=new_op.get("queuedAt") or ""))
                idx += 1
            manual_body = dict(prev_start.get("body") or {})
            manual_body["end"] = str((new_op.get("body") or {}).get("start") or "")
            out.insert(idx, {
                "opId": uuid.uuid4().hex,
                "kind": "add-manual",
                "localId": str(prev_start.get("localId") or ("local:" + uuid.uuid4().hex)),
                "body": manual_body,
                "queuedAt": str(prev_start.get("queuedAt") or new_op.get("queuedAt") or ""),
                "summary": "Log timer",
            })
            next_op = dict(new_op)
            next_op["stopBeforeStart"] = False
            next_op.pop("stopTargetEntryId", None)
            next_op.pop("stopTargetLocalId", None)
            next_op.pop("stopTargetDescription", None)
            out.append(next_op)
            return out
        out.append(dict(new_op))
        return out

    if kind == "update-running":
        idx = _find_active_local_start_idx(out)
        if idx >= 0:
            out[idx]["body"] = _merge_put_body(out[idx].get("body") or {}, new_op.get("body") or {}, keep_running=True)
            return out
        if (
            out
            and out[-1].get("kind") == "update-running"
            and str(out[-1].get("targetEntryId") or "") == str(new_op.get("targetEntryId") or "")
        ):
            _merge_edit_ops(out[-1], new_op, keep_running=True)
            return out
        out.append(dict(new_op))
        return out

    if kind == "stop":
        idx = _find_active_local_start_idx(out)
        if idx >= 0:
            start_op = out.pop(idx)
            if start_op.get("stopBeforeStart"):
                out.insert(
                    idx,
                    _extract_stop_before_start_op(
                        start_op,
                        end_fallback=new_op.get("end") or "",
                        queued_fallback=new_op.get("queuedAt") or "",
                    ),
                )
                idx += 1
            manual_body = dict(start_op.get("body") or {})
            manual_body["end"] = str(new_op.get("end") or "")
            out.insert(idx, {
                "opId": uuid.uuid4().hex,
                "kind": "add-manual",
                "localId": str(start_op.get("localId") or ("local:" + uuid.uuid4().hex)),
                "body": manual_body,
                "queuedAt": str(start_op.get("queuedAt") or new_op.get("queuedAt") or ""),
                "summary": "Log timer",
            })
            return out
        out.append(dict(new_op))
        return out

    if kind == "discard":
        idx = _find_active_local_start_idx(out)
        if idx >= 0:
            start_op = out.pop(idx)
            if start_op.get("stopBeforeStart"):
                out.insert(idx, _extract_stop_before_start_op(start_op, queued_fallback=new_op.get("queuedAt") or ""))
            return out
        out.append(dict(new_op))
        return out

    if kind == "split-running":
        idx = _find_active_local_start_idx(out)
        if idx >= 0:
            start_op = out.pop(idx)
            if start_op.get("stopBeforeStart"):
                out.insert(
                    idx,
                    _extract_stop_before_start_op(
                        start_op,
                        end_fallback=new_op.get("splitAt") or "",
                        queued_fallback=new_op.get("queuedAt") or "",
                    ),
                )
                idx += 1
            split_at = str(new_op.get("splitAt") or "")
            first_body = dict(start_op.get("body") or {})
            first_body["end"] = split_at
            out.insert(idx, {
                "opId": uuid.uuid4().hex,
                "kind": "add-manual",
                "localId": str(start_op.get("localId") or ("local:" + uuid.uuid4().hex)),
                "body": first_body,
                "queuedAt": str(start_op.get("queuedAt") or new_op.get("queuedAt") or ""),
                "summary": "Log split entry",
            })
            idx += 1
            second_body = dict(start_op.get("body") or {})
            second_body["start"] = split_at
            second_body.pop("end", None)
            out.insert(idx, {
                "opId": uuid.uuid4().hex,
                "kind": "start",
                "localId": str(new_op.get("newLocalId") or ("local:" + uuid.uuid4().hex)),
                "stopBeforeStart": False,
                "body": second_body,
                "queuedAt": str(new_op.get("queuedAt") or ""),
                "summary": "Start split timer",
            })
            return out
        out.append(dict(new_op))
        return out

    if kind == "update-entry":
        target_id = str(new_op.get("entryId") or "")
        if target_id.startswith("local:"):
            for idx, op in enumerate(out):
                if op.get("kind") == "add-manual" and str(op.get("localId") or "") == target_id:
                    out[idx]["body"] = _merge_put_body(op.get("body") or {}, new_op.get("body") or {}, keep_running=False)
                    return out
        else:
            for idx in range(len(out) - 1, -1, -1):
                op = out[idx]
                if op.get("kind") == "update-entry" and str(op.get("entryId") or "") == target_id:
                    _merge_edit_ops(out[idx], new_op, keep_running=False)
                    return out
        out.append(dict(new_op))
        return out

    if kind == "delete-entry":
        target_id = str(new_op.get("entryId") or "")
        if target_id.startswith("local:"):
            return [o for o in out if not (o.get("kind") == "add-manual" and str(o.get("localId") or "") == target_id)]
        out = [o for o in out if not (o.get("kind") == "update-entry" and str(o.get("entryId") or "") == target_id)]
        out.append(dict(new_op))
        return out

    out.append(dict(new_op))
    return out


def enqueue_pending_op(config, ident, auth_fp, new_op):
    with _sync_lock():  # never interleaves with a replay (which holds it from validation to the end)
        return _enqueue_pending_op_locked(config, ident, auth_fp, new_op)


def _enqueue_pending_op_locked(config, ident, auth_fp, new_op):
    expected_auth_sig = _auth_signature(config)
    with _state_lock():
        latest_config = load_config()
        if _auth_signature(latest_config) != expected_auth_sig:
            return []
        try:
            ops = _load_pending_for_write(ident.workspace_id, ident.user_id, auth_fp)
        except PendingStoreError as error:
            raise PendingStoreError("%s — the change was NOT saved" % (error,), 0) from error
        prev_meta = _hold_meta(ops)
        confirmed = load_confirmed_ids(ident.workspace_id, ident.user_id, auth_fp)
        updated = _compact_and_append_op(ops, new_op, confirmed=confirmed)
        if not updated:
            clear_pending()
            return []
        safe_pending = {
            "version": CACHE_VERSION,
            "authFingerprint": auth_fp,
            "userId": ident.user_id,
            "workspaceId": ident.workspace_id,
            "ops": updated,
        }
        try:
            updated = _write_pending_file(safe_pending, prev_meta)
        except PendingStoreError as error:
            if getattr(error, "written", False):
                raise PendingStoreError(
                    "%s — the change is queued (do not enter it again) but may be lost if the system crashes" % (error,), 0
                ) from error
            raise PendingStoreError("%s — the change was NOT saved" % (error,), 0) from error
        return updated


def _raw_from_body(entry_id, body):
    interval = {"start": str((body or {}).get("start") or "")}
    if (body or {}).get("end"):
        interval["end"] = str(body["end"])
    raw = {
        "id": str(entry_id or ""),
        "description": str((body or {}).get("description") or ""),
        "projectId": str((body or {}).get("projectId") or ""),
        "taskId": str((body or {}).get("taskId") or ""),
        "tagIds": [str(t) for t in ((body or {}).get("tagIds") or []) if t],
        "billable": bool((body or {}).get("billable")),
        "timeInterval": interval,
    }
    return raw


def _view_to_raw(view):
    interval = {"start": str((view or {}).get("start") or "")}
    if (view or {}).get("end"):
        interval["end"] = str(view["end"])
    return {
        "id": str((view or {}).get("id") or ""),
        "description": str((view or {}).get("description") or ""),
        "projectId": str((view or {}).get("projectId") or ""),
        "taskId": str((view or {}).get("taskId") or ""),
        "tagIds": [str(t) for t in ((view or {}).get("tagIds") or []) if t],
        "billable": bool((view or {}).get("billable")),
        "timeInterval": interval,
    }


def _pending_conflict_text(ops):
    for op in (ops or []):
        if isinstance(op, dict):
            msg = str(op.get("conflict") or "").strip()
            if msg:
                return msg
    return ""


def _conflict_op(ops):
    """The op whose conflict the panel shows (the first op carrying one; replay stops at it)."""
    for op in (ops or []):
        if isinstance(op, dict) and str(op.get("conflict") or "").strip():
            return op
    return None


def conflict_token(op):
    """Identity of a shown conflict: a digest of the whole op (kind, body, target, conflict text,
    every candidate and its fingerprint). Any change to the op or its conflict state changes it, so a
    user's answer can be bound to exactly what they reviewed."""
    if not isinstance(op, dict):
        return ""
    raw = json.dumps(op, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def pending_queue_token():
    """Current token of the whole pending file (for Clear's check under the locks)."""
    return _queue_token_of(_read_pending_bytes())


def _pending_candidates(ops):
    """Candidate entries listed for the conflict currently shown (head conflict op), for the panel."""
    op = _conflict_op(ops)
    out = []
    for c in ((op or {}).get("createCandidates") or [])[:MAX_CREATE_CANDIDATES]:
        if isinstance(c, dict) and str(c.get("id") or "").strip():
            out.append({"id": str(c["id"]), "label": str(c.get("label") or c["id"])})
    return out


def _pending_conflict_fields(ops, queue_token):
    op = _conflict_op(ops)
    cands = [c for c in ((op or {}).get("createCandidates") or []) if isinstance(c, dict)]
    more = max(0, len(cands) - MAX_CREATE_CANDIDATES)
    if (op or {}).get("createCandidatesTruncated") and more == 0:
        more = 1
    return {
        "pendingConflictOpId": str((op or {}).get("opId") or ""),
        "pendingConflictToken": conflict_token(op) if op else "",
        "pendingCandidates": _pending_candidates(ops),
        "pendingCandidatesMore": more,
        "pendingQueueToken": str(queue_token or ""),
    }


def _apply_pending_fields(payload, ops, queue_token):
    """All pending fields of a payload, from one snapshot (see pending_snapshot)."""
    payload["pendingClearBlocked"] = bool(ops) and bool(held_op_ids(ops))
    payload["pendingCount"] = len(ops)
    payload["pendingConflict"] = _pending_conflict_text(ops)
    payload.update(_pending_conflict_fields(ops, queue_token))


def apply_pending_overlay(payload, config, auth_fingerprint="", snapshot=None):
    """Overlay queued ops onto the payload. snapshot: (ops, queue_token) from pending_snapshot, so
    the overlay and every pending field come from the same read; taken here when not given."""
    ws_id = str(payload.get("workspaceId") or "").strip()
    user_id = str(payload.get("userId") or "").strip()
    fp = str(auth_fingerprint or "").strip() or _active_auth_fingerprint(config)
    if snapshot is None:
        snapshot = pending_snapshot(ws_id, user_id, fp) if (ws_id and user_id and fp) else ([], "")
    ops, queue_token = snapshot
    _apply_pending_fields(payload, ops, queue_token)
    if not ops or payload.get("rangeOnly"):
        return payload

    cache = load_cache(ws_id, user_id=user_id, auth_fingerprint=fp)
    hydrate_projects = payload.get("projects") or cache.get("projects") or []
    hydrate_tags = payload.get("tags") or cache.get("tags") or []
    projects_by_id = {p["id"]: p for p in hydrate_projects if p.get("id")}
    tags_by_id = {t["id"]: t for t in hydrate_tags if t.get("id")}
    today_date = datetime.now().astimezone().date()
    first_day = str(config.get("weekStart") or payload.get("weekStart") or "monday")

    running_view = dict(payload["running"]) if isinstance(payload.get("running"), dict) else None
    finished = [dict(e) for e in (payload.get("recentEntries") or [])]

    for op in ops:
        kind = str(op.get("kind") or "")
        if kind == "start":
            body = op.get("body") or {}
            if op.get("stopBeforeStart") and running_view:
                prev_raw = _view_to_raw(running_view)
                prev_raw["timeInterval"]["end"] = str(body.get("start") or utc_stamp(now_utc()))
                prev_view = entry_view(prev_raw, projects_by_id, today_date, tags_by_id)
                prev_view["pendingSync"] = True
                if not prev_view["running"]:
                    finished = [prev_view] + [e for e in finished if str(e.get("id") or "") != prev_view["id"]]
            lid = str(op.get("localId") or ("local:" + str(op.get("opId") or uuid.uuid4().hex)))
            running_view = entry_view(_raw_from_body(lid, body), projects_by_id, today_date, tags_by_id)
            running_view["pendingSync"] = True
        elif kind == "update-running":
            if running_view:
                merged_body = _merge_put_body(_view_to_raw(running_view), op.get("body") or {}, keep_running=True)
                running_view = entry_view(_raw_from_body(running_view.get("id") or "", merged_body), projects_by_id, today_date, tags_by_id)
                running_view["pendingSync"] = True
        elif kind == "stop":
            if running_view:
                raw = _view_to_raw(running_view)
                raw["timeInterval"]["end"] = str(op.get("end") or utc_stamp(now_utc()))
                view = entry_view(raw, projects_by_id, today_date, tags_by_id)
                view["pendingSync"] = True
                if not view["running"]:
                    finished = [view] + [e for e in finished if str(e.get("id") or "") != view["id"]]
            running_view = None
        elif kind == "discard":
            running_view = None
        elif kind == "split-running":
            if running_view:
                split_at = str(op.get("splitAt") or utc_stamp(now_utc()))
                raw1 = _view_to_raw(running_view)
                raw1["timeInterval"]["end"] = split_at
                v1 = entry_view(raw1, projects_by_id, today_date, tags_by_id)
                v1["pendingSync"] = True
                if not v1["running"]:
                    finished = [v1] + [e for e in finished if str(e.get("id") or "") != v1["id"]]
                raw2 = _view_to_raw(running_view)
                raw2["id"] = str(op.get("newLocalId") or ("local:" + str(op.get("opId") or uuid.uuid4().hex)))
                raw2["timeInterval"] = {"start": split_at, "end": None}
                running_view = entry_view(raw2, projects_by_id, today_date, tags_by_id)
                running_view["pendingSync"] = True
        elif kind == "add-manual":
            lid = str(op.get("localId") or ("local:" + str(op.get("opId") or uuid.uuid4().hex)))
            view = entry_view(_raw_from_body(lid, op.get("body") or {}), projects_by_id, today_date, tags_by_id)
            view["pendingSync"] = True
            if not view["running"]:
                finished = [view] + [e for e in finished if str(e.get("id") or "") != lid]
        elif kind == "update-entry":
            eid = str(op.get("entryId") or "")
            existing_match = next((e for e in finished if str(e.get("id") or "") == eid), None)
            base_body = _view_to_raw(existing_match) if existing_match else {}
            merged_body = _merge_put_body(base_body, op.get("body") or {}, keep_running=False)
            view = entry_view(_raw_from_body(eid, merged_body), projects_by_id, today_date, tags_by_id)
            view["pendingSync"] = True
            if existing_match:
                finished = [view if str(e.get("id") or "") == eid else e for e in finished]
            elif not view["running"]:
                finished = [view] + finished
        elif kind == "delete-entry":
            eid = str(op.get("entryId") or "")
            finished = [e for e in finished if str(e.get("id") or "") != eid]

    finished = _dedupe_sort_entries(finished, today_date)
    payload["running"] = running_view
    payload["recentEntries"] = finished
    payload.update(_compute_period_totals(finished, now_utc(), first_day))
    return payload


def _attach_quota_and_pending(payload, config, workspace_id="", user_id="", auth_fingerprint="", snapshot=None):
    ws_id = str(workspace_id or payload.get("workspaceId") or config.get("workspaceId") or "").strip()
    uid = str(user_id or payload.get("userId") or "").strip()
    fp = str(auth_fingerprint or "").strip() or _active_auth_fingerprint(config)
    payload.update(quota_status(ws_id, config))
    if snapshot is not None:
        _apply_pending_fields(payload, snapshot[0], snapshot[1])
    elif fp and (ws_id or uid or payload.get("configured")):
        ops, queue_token = pending_snapshot(ws_id, uid, fp)
        _apply_pending_fields(payload, ops, queue_token)
    else:
        payload["pendingCount"] = int(payload.get("pendingCount") or 0)
        payload["pendingConflict"] = str(payload.get("pendingConflict") or "")
        payload["pendingCandidates"] = list(payload.get("pendingCandidates") or [])
        payload.setdefault("pendingConflictOpId", "")
        payload.setdefault("pendingConflictToken", "")
        payload.setdefault("pendingCandidatesMore", 0)
        payload.setdefault("pendingQueueToken", "")
        payload.setdefault("pendingClearBlocked", False)
    return payload


def _overlay_and_attach(payload, config, workspace_id, user_id, auth_fp):
    """Pending overlay + quota/pending fields from ONE pending_snapshot (never two reads)."""
    ws_id = str(workspace_id or "").strip()
    uid = str(user_id or "").strip()
    fp = str(auth_fp or "").strip() or _active_auth_fingerprint(config)
    snap = pending_snapshot(ws_id, uid, fp) if (ws_id and uid and fp) else ([], "")
    apply_pending_overlay(payload, config, auth_fingerprint=fp, snapshot=snap)
    _attach_quota_and_pending(payload, config, ws_id, uid, fp, snapshot=snap)
    return payload


def _cached_state_with_overlay(config, ident, auth_source, auth_fp):
    payload = _payload_from_cache(config, auth_source, auth_fp)
    if payload is None:
        today_iso = datetime.now().astimezone().date().strftime("%Y-%m-%d")
        payload = base_payload()
        _apply_prefs_to_payload(payload, config)
        payload.update({
            "configured": True,
            "authSource": auth_source,
            "userId": ident.user_id,
            "userName": ident.user_name,
            "userEmail": ident.user_email,
            "workspaceId": ident.workspace_id,
            "loadedStartDate": today_iso,
            "loadedEndDate": today_iso,
        })
    _overlay_and_attach(payload, config, ident.workspace_id, ident.user_id, auth_fp)
    return payload


def _queued_response(config, ident, auth_source, auth_fp, new_op, note, retry_after=0, rate_limited=True):
    enqueue_pending_op(config, ident, auth_fp, new_op)
    payload = _cached_state_with_overlay(config, ident, auth_source, auth_fp)
    payload["ok"] = True
    payload["queued"] = True
    payload["rateLimited"] = bool(rate_limited)
    payload["note"] = note
    if retry_after and int(retry_after) > 0:
        payload["retryAfterSec"] = int(retry_after)
    return payload


def _commit_pending_update(
    workspace_id,
    user_id,
    auth_fingerprint,
    expected_auth_sig,
    completed_op_id=None,
    mutated_op=None,
    rebind=None,
):
    ws_id = str(workspace_id or "").strip()
    uid = str(user_id or "").strip()
    fp = str(auth_fingerprint or "").strip()
    if not ws_id or not uid or not fp:
        return []
    with _state_lock():
        latest_config = load_config()
        if expected_auth_sig is not None and _auth_signature(latest_config) != expected_auth_sig:
            return []
        latest = _load_pending_for_write(ws_id, uid, fp)
        prev_meta = _hold_meta(latest)
        if completed_op_id:
            cid = str(completed_op_id)
            for idx, item in enumerate(latest):
                if str(item.get("opId") or "") == cid:
                    latest.pop(idx)
                    break
            if rebind:
                _record_confirmed_id_locked(ws_id, uid, fp, rebind[0], rebind[1])
                _rebind_local_refs(latest, rebind[0], rebind[1])
        elif mutated_op is not None:
            mid = str(mutated_op.get("opId") or "")
            for idx, item in enumerate(latest):
                if str(item.get("opId") or "") == mid:
                    latest[idx] = dict(mutated_op)
                    break
        if not latest:
            clear_pending()
            return []
        safe_pending = {
            "version": CACHE_VERSION,
            "authFingerprint": fp,
            "userId": uid,
            "workspaceId": ws_id,
            "ops": latest,
        }
        return _write_pending_file(safe_pending, prev_meta)


def _rebind_local_refs(ops, local_id, server_id):
    """Point queued ops that reference a just-confirmed local entry at its server ID."""
    lid = str(local_id or "").strip()
    sid = str(server_id or "").strip()
    if not lid.startswith("local:") or not sid:
        return ops
    for op in ops:
        if str(op.get("targetLocalId") or "") == lid:
            op["targetEntryId"] = sid
            op.pop("targetLocalId", None)
        if str(op.get("stopTargetLocalId") or "") == lid:
            op["stopTargetEntryId"] = sid
            op.pop("stopTargetLocalId", None)
        if op.get("kind") in ("update-entry", "delete-entry") and str(op.get("entryId") or "") == lid:
            op["entryId"] = sid
    return ops


def _write_pending_ops_strict(ws_id, uid, fp, expected_auth_sig, mutate):
    """Durably apply mutate(ops) -> ops under the state lock; raise instead of silently skipping."""
    if not ws_id or not uid or not fp:
        raise ApiError("Cannot record a local sync checkpoint: account identity is incomplete")
    with _state_lock():
        latest_config = load_config()
        if expected_auth_sig is not None and _auth_signature(latest_config) != expected_auth_sig:
            raise ApiError("Account changed while saving a local sync checkpoint; request not sent")
        try:
            current = _load_pending_for_write(ws_id, uid, fp)
        except PendingStoreError as error:
            raise ApiError("%s; request not sent" % (error,)) from error
        prev_meta = _hold_meta(current)
        latest = mutate(current)
        safe_pending = {
            "version": CACHE_VERSION,
            "authFingerprint": fp,
            "userId": uid,
            "workspaceId": ws_id,
            "ops": latest,
        }
        try:
            return _write_pending_file(safe_pending, prev_meta)
        except PendingStoreError as error:
            raise ApiError("Could not save local sync checkpoint (%s); request not sent" % (error.__cause__ or error,)) from error


def _checkpoint_pending_op(workspace_id, user_id, auth_fingerprint, expected_auth_sig, op):
    """Durably persist op's current state before a non-idempotent request; fail closed if it vanished."""
    mid = str(op.get("opId") or "")

    def _mutate(latest):
        for idx, item in enumerate(latest):
            if str(item.get("opId") or "") == mid:
                latest[idx] = dict(op)
                return latest
        raise ApiError("Queued change was modified by another process before sending; sync will retry", 0)

    return _write_pending_ops_strict(
        str(workspace_id or "").strip(),
        str(user_id or "").strip(),
        str(auth_fingerprint or "").strip(),
        expected_auth_sig,
        _mutate,
    )


def _checkpointed_create(
    config,
    api,
    ident,
    auth_fp,
    body,
    kind="add-manual",
    summary="Create entry",
    path=None,
    exclude_ids=None,
    known_running_ids=None,
    before_send=None,
):
    """POST a new time entry behind a durable "create in flight" checkpoint in pending.json.

    The checkpoint is written (fsync + rename) before the POST and removed only after a confirmed
    success response. If the outcome is unknown (lost response, crash, gateway error) it stays as a
    createAmbiguous op that the next flush reconciles against the server instead of re-POSTing.
    before_send runs last before that checkpoint and the POST; if it raises, nothing is saved or sent.
    """
    expected_auth_sig = _auth_signature(config)
    ws_id = str(ident.workspace_id or "").strip()
    uid = str(ident.user_id or "").strip()
    fp = str(auth_fp or "").strip()
    local_id = "local:" + uuid.uuid4().hex
    op = {
        "opId": uuid.uuid4().hex,
        "kind": kind,
        "localId": local_id,
        "stopBeforeStart": False,
        "body": dict(body),
        "createAmbiguous": True,
        "queuedAt": utc_stamp(now_utc()),
        "summary": summary,
    }
    if kind != "start":
        op.pop("stopBeforeStart", None)
    if exclude_ids:
        op["reconcileExcludeIds"] = [str(x) for x in exclude_ids if x]
    request_path = path or ("/workspaces/%s/time-entries" % ident.workspace_id)
    # Hold the sync lock so no concurrent flush reconciles (and re-POSTs) this op while it is in flight.
    with _sync_lock():
        # Pre-POST snapshot of entries that already match: these are never offered as candidates.
        op["preexistingIds"] = _snapshot_preexisting_matches(ident, api, body, known_running_ids=known_running_ids)
        if before_send is not None:
            before_send()
        op["checkpointAt"] = utc_stamp(now_utc())
        _write_pending_ops_strict(ws_id, uid, fp, expected_auth_sig, lambda latest: latest + [dict(op)])
        try:
            created = api.call("POST", request_path, body=(None if path else body))
        except ApiError as err:
            if getattr(err, "ambiguous", False):
                unconfirmed = ApiError(
                    "%s — Clockify did not confirm the new entry; it is saved locally, and the next sync checks "
                    "Clockify and asks you before anything is re-sent or linked to an existing entry" % (str(err),),
                    err.code,
                    retry_after=getattr(err, "retry_after", 0),
                    ambiguous=True,
                )
                unconfirmed.checkpointed = True
                raise unconfirmed from err
            _commit_pending_update(ws_id, uid, fp, expected_auth_sig, completed_op_id=op["opId"])
            raise
        if not isinstance(created, dict) or not str(created.get("id") or "").strip():
            unconfirmed = ApiError(
                "Clockify returned no entry for the new time entry; it is saved locally and will be verified on the next sync",
                0,
                ambiguous=True,
            )
            unconfirmed.checkpointed = True
            raise unconfirmed
        try:
            _commit_pending_update(
                ws_id,
                uid,
                fp,
                expected_auth_sig,
                completed_op_id=op["opId"],
                rebind=(local_id, str(created.get("id") or "")),
            )
        except PendingStoreError as error:
            raise PendingStoreError(
                "%s — the entry was created on Clockify but is still in the local queue; the next sync checks it "
                "against Clockify and asks you before anything is re-sent" % (error,),
                0,
            ) from error
        return created


def _known_running_ids(has_local_running, fetched_running):
    """IDs from the caller's in-progress read made just before the create (None = unknown)."""
    if has_local_running:
        return None
    if isinstance(fetched_running, dict) and fetched_running.get("id"):
        return [str(fetched_running["id"])]
    return []


def _unconfirmed_create_payload(config, api, ident, source, auth_fp, err, stopped_raw=None):
    if stopped_raw:
        try:
            _persist_stopped_entry_to_cache(config, api, ident, source, auth_fp, stopped_raw)
        except ApiError:
            pass
    payload = _cached_state_with_overlay(config, ident, source, auth_fp)
    payload["ok"] = True
    payload["queued"] = True
    payload["rateLimited"] = False
    payload["createUnconfirmed"] = True
    payload["note"] = str(err)
    return payload


def _guard_local_expected(raw_expected, local_run, action_label, confirmed=None):
    """Bind an action to the timer the panel displayed, including queued local timers.

    raw_expected is the --expected-id exactly as sent by the panel (may be "local:..."). Returns
    the server entry ID the action must target ("" for the local-queue path or no expectation).
    A displayed local timer that Clockify has since confirmed resolves to its server ID; one that
    is no longer the running timer (replaced or discarded) is refused with 409.
    """
    raw = str(raw_expected or "").strip()
    if not raw:
        return ""
    local_id = str(local_run.get("id") or "") if isinstance(local_run, dict) else ""
    if local_id.startswith("local:"):
        if raw != local_id:
            _raise_running_mismatch(action_label, raw, local_run)
        return ""
    if raw.startswith("local:"):
        confirmed_sid = (confirmed or {}).get(raw)
        if confirmed_sid:
            return confirmed_sid
        raise ApiError(
            "Cannot %s: the timer you confirmed (%s) is no longer the running timer here (it may have been "
            "replaced or discarded) — refresh and retry" % (action_label, raw),
            409,
        )
    return raw


def _clean_expected_id(raw_id):
    val = str(raw_id or "").strip()
    return "" if (not val or val.startswith("local:")) else val


def _resolve_running_target(expected_id, fetched_entry=None, cached_running=None):
    target_id = ""
    for candidate in (
        expected_id,
        fetched_entry.get("id") if isinstance(fetched_entry, dict) else "",
        cached_running.get("id") if isinstance(cached_running, dict) else "",
    ):
        cid = _clean_expected_id(candidate)
        if cid:
            target_id = cid
            break
    target_desc = ""
    for src in (fetched_entry, cached_running):
        if isinstance(src, dict):
            desc = str(src.get("description") or "").strip()
            if desc:
                target_desc = desc
                break
    return target_id, target_desc


def _entry_label(entry_id, desc=""):
    clean_desc = " ".join(str(desc or "").split())
    if len(clean_desc) > 60:
        clean_desc = clean_desc[:57] + "..."
    if clean_desc and entry_id:
        return '"%s" (%s)' % (clean_desc, entry_id)
    if clean_desc:
        return '"%s"' % clean_desc
    return entry_id or "unknown timer"


def _raise_running_mismatch(action_label, expected_id, actual_entry):
    actual_id = str(actual_entry.get("id") or "").strip() if isinstance(actual_entry, dict) else ""
    actual_desc = str(actual_entry.get("description") or "").strip() if isinstance(actual_entry, dict) else ""
    raise ApiError(
        "Cannot %s: running timer on Clockify changed to %s (expected %s)"
        % (action_label, _entry_label(actual_id, actual_desc), expected_id),
        409,
    )


def _require_matching_running_entry(
    ident,
    api,
    op,
    action_label,
    target_key="targetEntryId",
    desc_key="targetDescription",
    allow_absent=False,
):
    target_id = str(op.get(target_key) or "").strip()
    target_desc = str(op.get(desc_key) or "").strip()
    pending_local = str(op.get(target_key.replace("EntryId", "LocalId")) or "").strip()
    if not target_id and pending_local:
        raise ApiError(
            "Queued %s is waiting for local timer %s to be confirmed on Clockify — sync paused to avoid modifying another timer"
            % (action_label, _entry_label(pending_local, target_desc)),
            409,
        )
    running_entries = time_entries(ident, api, {"in-progress": "true"})
    server_running = running_entries[0] if running_entries else None
    server_id = str(server_running.get("id") or "").strip() if isinstance(server_running, dict) else ""

    if not target_id:
        if allow_absent and server_running is None:
            return None
        raise ApiError(
            "Queued %s is not bound to a specific timer entry — sync paused to avoid modifying another timer"
            % action_label,
            409,
        )
    if server_running is None:
        if allow_absent:
            return None
        raise ApiError(
            "Queued %s paused: timer %s is no longer running on Clockify (it may have been stopped or deleted on another client)"
            % (action_label, _entry_label(target_id, target_desc)),
            409,
        )
    if server_id != target_id:
        server_desc = str(server_running.get("description") or "").strip()
        raise ApiError(
            "Queued %s paused: timer %s was replaced on Clockify by %s — sync paused to avoid modifying the wrong timer"
            % (action_label, _entry_label(target_id, target_desc), _entry_label(server_id, server_desc)),
            409,
        )
    return server_running


def _entry_matches_create_body(server_entry, body):
    if not isinstance(server_entry, dict) or not isinstance(body, dict):
        return False
    if not str(server_entry.get("id") or "").strip():
        return False
    interval = server_entry.get("timeInterval") if isinstance(server_entry.get("timeInterval"), dict) else {}
    body_start_dt = parse_stamp(body.get("start"))
    srv_start_dt = parse_stamp(interval.get("start") or server_entry.get("start"))
    if body_start_dt is None or srv_start_dt is None or utc_stamp(srv_start_dt) != utc_stamp(body_start_dt):
        return False
    if body.get("end"):
        body_end_dt = parse_stamp(body.get("end"))
        srv_end_dt = parse_stamp(interval.get("end") or server_entry.get("end"))
        if body_end_dt is None or srv_end_dt is None or utc_stamp(srv_end_dt) != utc_stamp(body_end_dt):
            return False
    if str(server_entry.get("description") or "").strip() != str(body.get("description") or "").strip():
        return False
    srv_project = server_entry.get("project") if isinstance(server_entry.get("project"), dict) else {}
    srv_pid = str(server_entry.get("projectId") or srv_project.get("id") or "").strip()
    if srv_pid != str(body.get("projectId") or "").strip():
        return False
    srv_task = server_entry.get("task") if isinstance(server_entry.get("task"), dict) else {}
    srv_tid = str(server_entry.get("taskId") or srv_task.get("id") or "").strip()
    if srv_tid != str(body.get("taskId") or "").strip():
        return False
    if "billable" in body and bool(server_entry.get("billable")) != bool(body.get("billable")):
        return False
    srv_tags = sorted(str(t) for t in (server_entry.get("tagIds") or []) if t)
    if not srv_tags and isinstance(server_entry.get("tags"), list):
        srv_tags = sorted(str(t.get("id") or "") for t in server_entry["tags"] if isinstance(t, dict) and t.get("id"))
    body_tags = sorted(str(t) for t in (body.get("tagIds") or []) if t)
    return srv_tags == body_tags


CREATE_ID_SKEW_SEC = 600


def _objectid_time(entry_id):
    """Creation time embedded in a Mongo ObjectId-shaped entry ID (first 4 bytes), else None.
    Used only as a secondary filter; IDs that do not look like ObjectIds are not filtered."""
    eid = str(entry_id or "")
    if len(eid) != 24:
        return None
    try:
        return datetime.fromtimestamp(int(eid[:8], 16), tz=timezone.utc)
    except ValueError:
        return None


CANDIDATE_PAGE_SIZE = 50


def _matching_create_candidates(ident, api, body, include_running=True, report=None):
    """Server entries matching a create body (same queries before the POST and at reconciliation).
    report (dict): set report["truncated"] when a full page came back, i.e. matches may be missing."""
    if not isinstance(body, dict):
        return []
    start_dt = parse_stamp(body.get("start"))
    if start_dt is None:
        return []
    end_dt = parse_stamp(body.get("end")) if body.get("end") else None
    candidates = []
    if include_running and not body.get("end"):
        candidates.extend(time_entries(ident, api, {"in-progress": "true"}))
    params = {
        "start": utc_stamp(start_dt - timedelta(seconds=5)),
        "end": utc_stamp((end_dt or start_dt) + timedelta(seconds=5)),
        "page-size": str(CANDIDATE_PAGE_SIZE),
    }
    window = time_entries(ident, api, params)
    if report is not None and len(window) >= CANDIDATE_PAGE_SIZE:
        report["truncated"] = True
    candidates.extend(window)
    seen = set()
    out = []
    for candidate in candidates:
        cid = str(candidate.get("id") or "") if isinstance(candidate, dict) else ""
        if cid and cid not in seen and _entry_matches_create_body(candidate, body):
            seen.add(cid)
            out.append(candidate)
    return out


def _snapshot_preexisting_matches(ident, api, body, known_running_ids=None):
    """IDs of entries that already match `body` before we POST it, so reconciliation can never
    adopt one of them as "our" create. known_running_ids: the caller's fresh in-progress read
    (saves a request); None means read in-progress here for running-timer bodies."""
    include_running = known_running_ids is None
    ids = {str(c.get("id")) for c in _matching_create_candidates(ident, api, body, include_running=include_running)}
    ids.update(str(x) for x in (known_running_ids or []) if x)
    return sorted(ids)


def _new_create_candidates(ident, api, body, exclude_ids=None, not_before=None, report=None):
    """All matching entries that appeared after an unconfirmed create was sent (uncapped): not in the
    pre-POST snapshot / exclusions and, when the ID carries a creation time, not created well before
    the checkpoint. These are only candidates: without a client marker readable back from Clockify,
    nothing proves one of them is ours, so they are never adopted without the user's confirmation."""
    excluded = {str(x) for x in (exclude_ids or []) if x}
    floor = (not_before - timedelta(seconds=CREATE_ID_SKEW_SEC)) if not_before is not None else None
    fresh = []
    for candidate in _matching_create_candidates(ident, api, body, include_running=True, report=report):
        cid = str(candidate.get("id") or "")
        if cid in excluded:
            continue
        created_at = _objectid_time(cid)
        if floor is not None and created_at is not None and created_at < floor:
            continue
        fresh.append(candidate)
    return fresh


def _create_label(body):
    desc = str((body or {}).get("description") or "").strip() or "(no description)"
    return '"%s" starting %s' % (desc[:60], str((body or {}).get("start") or "?"))


MAX_CREATE_CANDIDATES = 5  # listed with a "Use" action; more than this cannot be confirmed
_CANDIDATE_FP_FIELDS = ("description", "start", "end", "projectId", "taskId", "tagIds", "billable")


def _candidate_label(entry):
    """Short user-facing label for a candidate entry: description, local times and an ID suffix."""
    fields = _entry_fields(entry)
    desc = str((entry or {}).get("description") or "").strip() or "(no description)"
    start_dt = parse_stamp(fields.get("start"))
    end_dt = parse_stamp(fields.get("end"))
    when = start_dt.astimezone().strftime("%a %H:%M") if start_dt else "?"
    until = end_dt.astimezone().strftime("%H:%M") if end_dt else "running"
    return '"%s" %s-%s (id ...%s)' % (desc[:40], when, until, str((entry or {}).get("id") or "")[-6:])


def _candidate_fingerprint(entry):
    """Every field shown for a candidate or used to match it, normalized, so a later re-read can
    prove the entry is still exactly what the user was shown."""
    fields = _entry_fields(entry)
    fp = {k: fields.get(k) for k in _CANDIDATE_FP_FIELDS}
    fp["tagIds"] = sorted(str(t) for t in (fp.get("tagIds") or []))
    fp["billable"] = bool((entry or {}).get("billable"))
    fp["description"] = str((entry or {}).get("description") or "").strip()
    return fp


def _candidate_record(entry):
    return {"id": str(entry.get("id") or ""), "label": _candidate_label(entry), "fingerprint": _candidate_fingerprint(entry)}


def _same_candidates(current, shown):
    """True when the re-queried candidates are exactly those shown: same IDs, none changed."""
    def _key(records):
        return sorted((str(r.get("id") or ""), json.dumps(r.get("fingerprint") or {}, sort_keys=True)) for r in records if isinstance(r, dict))
    return _key(current) == _key(shown)


def _clear_create_flags(op):
    for key in ("createAmbiguous", "createUnresolved", "createCandidates", "createCandidatesTruncated", "preexistingIds", "checkpointAt"):
        op.pop(key, None)


def _replay_create_time_entry(
    ident, api, op, body, checkpoint=None, user_retry=False, known_running_ids=None, adopt_entry_id="", taken_ids=None
):
    """Replay a create. If an earlier attempt may have reached Clockify the outcome is never
    inferred: every matching entry that appeared since is recorded (with a fingerprint of the
    fields shown/matched) and the op stays unresolved (409) until the user picks "this is my entry"
    (adopt_entry_id), re-sends it (Retry Sync) or clears it. Before consuming either answer the full
    candidate set is re-queried and must equal what was shown (same IDs, none changed, none beyond
    the display limit); otherwise the conflict is updated and nothing is written. Queued edits bound
    to its local ID stay paused behind it. Before any POST: snapshot pre-existing matches and durably
    checkpoint "create in flight"."""
    if op.get("createAmbiguous"):
        taken = {str(x) for x in (taken_ids or []) if x}
        report = {}
        fresh = [
            c
            for c in _new_create_candidates(
                ident,
                api,
                body,
                exclude_ids=list(op.get("reconcileExcludeIds") or []) + list(op.get("preexistingIds") or []),
                not_before=parse_stamp(op.get("checkpointAt") or op.get("queuedAt")),
                report=report,
            )
            if str(c.get("id") or "") not in taken
        ]
        current = [_candidate_record(c) for c in fresh]
        too_many = bool(report.get("truncated")) or len(current) > MAX_CREATE_CANDIDATES
        shown = [c for c in (op.get("createCandidates") or []) if isinstance(c, dict)]
        unchanged = (
            bool(op.get("createUnresolved"))
            and not too_many
            and not op.get("createCandidatesTruncated")
            and _same_candidates(current, shown)
        )
        if adopt_entry_id and unchanged:
            chosen = next((c for c in fresh if str(c.get("id") or "") == str(adopt_entry_id)), None)
            if chosen is not None and str(chosen.get("userId") or ident.user_id) == str(ident.user_id):
                _clear_create_flags(op)
                return chosen
        if user_retry and unchanged and not adopt_entry_id:
            pass  # the user re-sends with exactly the candidates they reviewed: fall through to POST
        else:
            answered = bool(adopt_entry_id or user_retry)
            op["createUnresolved"] = True
            op["createCandidates"] = current[:CANDIDATE_PAGE_SIZE]
            op["createCandidatesTruncated"] = bool(report.get("truncated")) or len(current) > CANDIDATE_PAGE_SIZE
            prefix = ""
            if answered and adopt_entry_id and not any(c["id"] == str(adopt_entry_id) for c in shown):
                prefix = "That entry was not offered for this change. "
            elif answered:
                prefix = "The matching entries on Clockify changed since they were shown (an entry was edited, removed or added) — nothing was sent; review the updated list. "
            label = _create_label(body)
            if not current:
                raise ApiError(
                    prefix + "Cannot confirm whether new entry %s reached Clockify (no matching entry appeared after it "
                    "was sent). If it is missing on Clockify, press Retry Sync to send it again; Clear drops it" % label,
                    409,
                )
            if too_many:
                extra = "more" if op["createCandidatesTruncated"] else str(len(current) - MAX_CREATE_CANDIDATES)
                raise ApiError(
                    prefix + "Cannot confirm whether new entry %s reached Clockify: too many matching entries appeared "
                    "after it was sent to choose from (+%s more than the %d listed). Remove the extra copies on Clockify, "
                    "then press Retry Sync to check again; Clear drops it" % (label, extra, MAX_CREATE_CANDIDATES),
                    409,
                )
            raise ApiError(
                prefix + "Cannot confirm whether new entry %s reached Clockify: %d matching entr%s appeared after it was "
                "sent, but nothing shows which app created %s. If one is yours, choose \"Use\" on it; Retry Sync "
                "sends yours again as another entry; Clear drops it"
                % (label, len(current), "y" if len(current) == 1 else "ies", "it" if len(current) == 1 else "them"),
                409,
            )
    op["preexistingIds"] = _snapshot_preexisting_matches(ident, api, body, known_running_ids=known_running_ids)
    op["checkpointAt"] = utc_stamp(now_utc())
    op["createAmbiguous"] = True
    for key in ("createUnresolved", "createCandidates", "createCandidatesTruncated"):
        op.pop(key, None)
    if checkpoint is not None:
        checkpoint(op)
    try:
        created = api.call("POST", "/workspaces/%s/time-entries" % ident.workspace_id, body=body)
    except ApiError as err:
        if not getattr(err, "ambiguous", False):
            # Definitive rejection (e.g. 4xx/429): the entry was not created.
            for key in ("createAmbiguous", "preexistingIds", "checkpointAt"):
                op.pop(key, None)
        raise
    if not isinstance(created, dict) or not str(created.get("id") or "").strip():
        raise ApiError("Clockify returned no entry for a queued create; it will be verified on the next sync", 0, ambiguous=True)
    _clear_create_flags(op)
    return created


def _build_split_successor_body(entry, split_at):
    body = {
        "start": str(split_at),
        "description": str(entry.get("description") or "").strip(),
        "billable": bool(entry.get("billable")),
    }
    project_obj = entry.get("project") if isinstance(entry.get("project"), dict) else {}
    project_id = str(entry.get("projectId") or project_obj.get("id") or "")
    if project_id:
        body["projectId"] = project_id
        task_obj = entry.get("task") if isinstance(entry.get("task"), dict) else {}
        task_id = str(entry.get("taskId") or task_obj.get("id") or "")
        if task_id:
            body["taskId"] = task_id
    tag_ids = [str(t) for t in (entry.get("tagIds") or []) if t]
    if not tag_ids and isinstance(entry.get("tags"), list):
        tag_ids = [str(t.get("id") or "") for t in entry["tags"] if isinstance(t, dict) and t.get("id")]
    if tag_ids:
        body["tagIds"] = tag_ids
    if entry.get("type"):
        body["type"] = entry["type"]
    custom = _custom_fields_request(entry)
    if custom:
        body["customFields"] = custom
    return body


def _split_start_from_stopped(stopped, fallback_split_at):
    """Successor starts exactly where the stopped entry ended (server post-image), keeping them contiguous."""
    interval = stopped.get("timeInterval") if isinstance(stopped, dict) and isinstance(stopped.get("timeInterval"), dict) else {}
    end_dt = parse_stamp(interval.get("end"))
    start_dt = parse_stamp(interval.get("start"))
    if end_dt is not None and start_dt is not None and end_dt <= start_dt:
        raise ApiError("Cannot split timer: the stopped entry ends before it starts (its start was edited concurrently)", 409)
    return utc_stamp(end_dt) if end_dt is not None else str(fallback_split_at)


_EDIT_FIELDS = ("start", "end", "description", "projectId", "taskId", "tagIds", "billable")


def _entry_fields(raw):
    """Normalized comparable fields of a server entry, a cached view-as-raw, or a PUT/POST body."""
    if not isinstance(raw, dict):
        return {}
    interval = raw.get("timeInterval") if isinstance(raw.get("timeInterval"), dict) else {}
    start_dt = parse_stamp(interval.get("start") or raw.get("start"))
    end_dt = parse_stamp(interval.get("end") or raw.get("end"))
    project_obj = raw.get("project") if isinstance(raw.get("project"), dict) else {}
    task_obj = raw.get("task") if isinstance(raw.get("task"), dict) else {}
    tags = [str(t) for t in (raw.get("tagIds") or []) if t]
    if not tags and isinstance(raw.get("tags"), list):
        tags = [str(t.get("id") or "") for t in raw["tags"] if isinstance(t, dict) and t.get("id")]
    return {
        "start": utc_stamp(start_dt) if start_dt is not None else "",
        "end": utc_stamp(end_dt) if end_dt is not None else "",
        "description": str(raw.get("description") or "").strip(),
        "projectId": str(raw.get("projectId") or project_obj.get("id") or "").strip(),
        "taskId": str(raw.get("taskId") or task_obj.get("id") or "").strip(),
        "tagIds": sorted(set(tags)),
        "billable": bool(raw.get("billable")),
    }


def _same_minute(a, b):
    da, db = parse_stamp(a), parse_stamp(b)
    if da is None or db is None:
        return (a or "") == (b or "")
    return da.replace(second=0, microsecond=0) == db.replace(second=0, microsecond=0)


def _body_changes(base_raw, body, keep_running=False):
    """Fields the user actually changed relative to what they saw (base). Times compare at minute
    precision because the panel edits HH:MM; project and task travel together."""
    base = _entry_fields(base_raw)
    desired = _entry_fields(body)
    changes = {}
    for field in _EDIT_FIELDS:
        if field == "billable" and "billable" not in body:
            continue
        if field == "end" and keep_running:
            continue
        if field in ("start", "end"):
            if _same_minute(desired[field], base.get(field, "")):
                continue
        elif desired[field] == base.get(field):
            continue
        changes[field] = desired[field]
    if "projectId" in changes or "taskId" in changes:
        changes["projectId"] = desired["projectId"]
        changes["taskId"] = desired["taskId"]
    return changes


def _merge_entry_edit(fresh_raw, base_fields, changes, action_label, keep_running=False):
    """Three-way merge: apply only the user's changed fields onto the fresh server entry; refuse (409)
    if Clockify changed one of those same fields since the user saw it."""
    fresh = _entry_fields(fresh_raw)
    conflicts = []
    for field, new_val in (changes or {}).items():
        if field not in base_fields:
            continue
        srv, base = fresh.get(field), base_fields.get(field)
        same_as_base = _same_minute(srv, base) if field in ("start", "end") else srv == base
        same_as_new = _same_minute(srv, new_val) if field in ("start", "end") else srv == new_val
        if not same_as_base and not same_as_new:
            conflicts.append(field)
    if conflicts:
        raise ApiError(
            "Cannot %s: %s changed on Clockify after you last saw this entry (%s) — refresh and retry"
            % (
                action_label,
                ", ".join(sorted(conflicts)),
                _entry_label(str(fresh_raw.get("id") or ""), fresh_raw.get("description")),
            ),
            409,
        )
    merged = dict(fresh)
    merged.update(changes or {})
    body = {
        "start": merged["start"],
        "description": merged["description"],
        "billable": bool(merged["billable"]),
        "tagIds": list(merged["tagIds"]),
    }
    if merged["projectId"]:
        body["projectId"] = merged["projectId"]
        if merged["taskId"]:
            body["taskId"] = merged["taskId"]
    if not keep_running and merged["end"]:
        body["end"] = merged["end"]
        start_dt, end_dt = parse_stamp(body["start"]), parse_stamp(body["end"])
        if start_dt is not None and end_dt is not None and end_dt <= start_dt:
            raise ApiError("Cannot %s: merged start/end would be invalid (end before start) — refresh and retry" % action_label, 409)
    if fresh_raw.get("type"):
        body["type"] = fresh_raw["type"]
    custom = _custom_fields_request(fresh_raw)
    if custom:
        body["customFields"] = custom
    return body


def _require_unchanged_since(fresh_raw, base_fields, action_label):
    if not base_fields:
        return
    fresh = _entry_fields(fresh_raw)
    changed = []
    for field, base in base_fields.items():
        if field not in fresh:
            continue
        same = _same_minute(fresh[field], base) if field in ("start", "end") else fresh[field] == base
        if not same:
            changed.append(field)
    if changed:
        raise ApiError(
            "Cannot %s: %s changed on Clockify after you last saw this entry (%s) — refresh and retry"
            % (action_label, ", ".join(sorted(changed)), _entry_label(str(fresh_raw.get("id") or ""), fresh_raw.get("description"))),
            409,
        )


def _entry_reflects_body(fresh_raw, body, keep_running=False):
    """True when the entry re-read from Clockify already carries every field of a PUT body we sent."""
    if not isinstance(fresh_raw, dict) or not str(fresh_raw.get("id") or "").strip():
        return False
    if _body_changes(fresh_raw, body, keep_running=keep_running):
        return False
    if keep_running and _entry_fields(fresh_raw).get("end"):
        return False
    return True


def _put_entry_confirmed(ident, api, entry_id, body, action_label, keep_running=False):
    """PUT an edited entry exactly once. Api.call never re-sends a write that may have reached
    Clockify; after such an uncertain outcome the entry is re-read: if it already shows every field
    we sent the edit counts as applied, otherwise it is left unresolved (409) and nothing is re-sent.
    A queued edit is later rebuilt only from a fresh read via the three-way merge against its base."""
    path = "/workspaces/%s/time-entries/%s" % (ident.workspace_id, entry_id)
    try:
        res = api.call("PUT", path, body=body)
    except ApiError as err:
        if not getattr(err, "ambiguous", False):
            raise
        uncertain = err
    else:
        if isinstance(res, dict) and str(res.get("id") or "").strip():
            return res
        # A success status without the entry in the body: the outcome is unknown, so re-read.
        uncertain = ApiError("Clockify returned no entry for %s" % action_label, 0, ambiguous=True)
    try:
        fresh = api.call("GET", path)
    except ApiError as err:
        if err.code == 404:
            raise ApiError(
                "Cannot confirm %s: Clockify did not answer and entry %s no longer exists — nothing was re-sent"
                % (action_label, _entry_label(entry_id, (body or {}).get("description"))),
                409,
            ) from uncertain
        raise ApiError(
            "%s — Clockify did not confirm %s and the entry could not be re-read; nothing was re-sent, refresh to check"
            % (str(uncertain), action_label),
            0,
            ambiguous=True,
        ) from uncertain
    if _entry_reflects_body(fresh, body, keep_running=keep_running):
        return fresh
    raise ApiError(
        "Cannot confirm %s: Clockify did not answer, and entry %s does not show the change — nothing was "
        "re-sent; refresh and check it before applying the edit again"
        % (action_label, _entry_label(entry_id, (fresh or {}).get("description"))),
        409,
    ) from uncertain


def _delete_entry_confirmed(ident, api, entry_id, action_label, description=""):
    """DELETE an entry exactly once; 404 counts as deleted. After an uncertain outcome the entry is
    re-read: gone means applied, still present means unresolved (409) with nothing re-sent."""
    path = "/workspaces/%s/time-entries/%s" % (ident.workspace_id, entry_id)
    try:
        api.call("DELETE", path)
        return
    except ApiError as err:
        if err.code == 404:
            return
        if not getattr(err, "ambiguous", False):
            raise
        uncertain = err
    try:
        fresh = api.call("GET", path)
    except ApiError as err:
        if err.code == 404:
            return
        raise ApiError(
            "%s — Clockify did not confirm %s and the entry could not be re-read; nothing was re-sent, refresh to check"
            % (str(uncertain), action_label),
            0,
            ambiguous=True,
        ) from uncertain
    raise ApiError(
        "Cannot confirm %s: Clockify did not answer and entry %s still exists — nothing was re-sent; "
        "refresh and check it before trying again"
        % (action_label, _entry_label(entry_id, (fresh or {}).get("description") or description)),
        409,
    ) from uncertain


def _require_user_retry_for_legacy_edit(op, user_retry):
    if user_retry:
        return
    raise ApiError(
        "Queued edit \"%s\" was saved by an older version without change tracking, so it could overwrite "
        "newer changes on Clockify — press Retry Sync to apply it anyway, or Clear to drop it"
        % str(op.get("summary") or "Update entry"),
        409,
    )


def _replay_single_op(ident, api, op, checkpoint=None, user_retry=False, adopt_entry_id="", taken_ids=None):
    """Replay one queued op. Returns the created/matched server entry for create kinds, else None."""
    kind = str(op.get("kind") or "")
    if kind == "stop":
        try:
            existing = _require_matching_running_entry(ident, api, op, "stop timer")
        except ApiError as err:
            if err.code == 409:
                applied = _stop_already_applied(ident, api, op.get("targetEntryId"), op.get("end"))
                if applied is not None:
                    return None
            raise
        end_dt = parse_stamp(op.get("end")) or now_utc()
        stopped = stop_running(ident, api, end_dt=end_dt, entry=existing, require_running=True, clamp_end=True)
        if stopped is None:
            raise ApiError(
                "Queued stop timer paused: timer %s disappeared on Clockify before it could be stopped"
                % _entry_label(str(existing.get("id") or ""), existing.get("description")),
                409,
            )
        return None
    if kind == "discard":
        existing = _require_matching_running_entry(ident, api, op, "discard timer")
        eid = str(existing.get("id") or "")
        if eid:
            _delete_entry_confirmed(ident, api, eid, "queued discard timer", existing.get("description"))
        return None
    if kind == "start":
        body = dict(op.get("body") or {})
        if op.get("stopBeforeStart"):
            matched = _require_matching_running_entry(
                ident,
                api,
                op,
                "stop before start",
                target_key="stopTargetEntryId",
                desc_key="stopTargetDescription",
                allow_absent=True,
            )
            if matched is not None:
                stop_dt = parse_stamp(body.get("start")) or now_utc()
                stop_running(ident, api, end_dt=stop_dt, entry=matched, require_running=False, clamp_end=True)
            op["stopBeforeStart"] = False
            op.pop("stopTargetEntryId", None)
            op.pop("stopTargetDescription", None)
        return _replay_create_time_entry(ident, api, op, body, checkpoint=checkpoint, user_retry=user_retry, adopt_entry_id=adopt_entry_id, taken_ids=taken_ids)
    if kind == "update-running":
        existing = _require_matching_running_entry(ident, api, op, "update running timer")
        eid = str(existing.get("id") or "")
        if isinstance(op.get("changes"), dict):
            if not op["changes"]:
                return None
            body = _merge_entry_edit(existing, op.get("base") or {}, op["changes"], "sync running timer edit", keep_running=True)
        else:
            _require_user_retry_for_legacy_edit(op, user_retry)
            body = _merge_entry_edit(existing, {}, _body_changes(existing, op.get("body") or {}, keep_running=True), "sync running timer edit", keep_running=True)
        _put_entry_confirmed(ident, api, eid, body, "queued running timer edit", keep_running=True)
        return None
    if kind == "split-running":
        split_at = str(op.get("splitAt") or utc_stamp(now_utc()))
        split_dt = parse_stamp(split_at) or now_utc()
        try:
            existing = _require_matching_running_entry(ident, api, op, "split timer")
            stopped = stop_running(ident, api, end_dt=split_dt, entry=existing, require_running=True, clamp_end=False)
        except ApiError as err:
            stopped = None
            if err.code == 409:
                # An earlier attempt may have stopped the target at splitAt before crashing.
                stopped = _stop_already_applied(ident, api, op.get("targetEntryId"), split_at)
            if stopped is None:
                raise
            existing = stopped
        if not isinstance(stopped, dict) or not str(stopped.get("id") or "").strip():
            raise ApiError(
                "Queued split timer paused: timer %s was not found or could not be stopped on Clockify"
                % _entry_label(str(existing.get("id") or ""), existing.get("description")),
                409,
            )
        new_body = _build_split_successor_body(stopped, _split_start_from_stopped(stopped, split_at))
        # Stop succeeded on server; convert op to a start of the successor. The create checkpoint
        # below persists this conversion durably before the POST.
        op["kind"] = "start"
        op["stopBeforeStart"] = False
        op["body"] = new_body
        if op.get("newLocalId"):
            op["localId"] = str(op["newLocalId"])
        op.pop("newLocalId", None)
        op.pop("splitAt", None)
        op.pop("targetEntryId", None)
        op.pop("targetDescription", None)
        return _replay_create_time_entry(ident, api, op, new_body, checkpoint=checkpoint, user_retry=user_retry, adopt_entry_id=adopt_entry_id, taken_ids=taken_ids)
    if kind == "add-manual":
        return _replay_create_time_entry(ident, api, op, dict(op.get("body") or {}), checkpoint=checkpoint, user_retry=user_retry, adopt_entry_id=adopt_entry_id, taken_ids=taken_ids)
    if kind == "update-entry":
        eid = str(op.get("entryId") or "")
        if not eid or eid.startswith("local:"):
            raise ApiError(
                "Queued entry edit is waiting for its entry to be confirmed on Clockify — sync paused to avoid editing the wrong entry",
                409,
            )
        if isinstance(op.get("changes"), dict):
            if not op["changes"]:
                return None
            try:
                fresh = api.call("GET", "/workspaces/%s/time-entries/%s" % (ident.workspace_id, eid))
            except ApiError as err:
                if err.code == 404:
                    return None
                raise
            body = _merge_entry_edit(fresh or {}, op.get("base") or {}, op["changes"], "sync entry edit", keep_running=False)
        else:
            # Pre-1.3.6 op: full body captured at queue time with no record of what the user saw.
            _require_user_retry_for_legacy_edit(op, user_retry)
            try:
                fresh = api.call("GET", "/workspaces/%s/time-entries/%s" % (ident.workspace_id, eid))
            except ApiError as err:
                if err.code == 404:
                    return None
                raise
            legacy_body = dict(op.get("body") or {})
            body = _merge_entry_edit(fresh or {}, {}, _body_changes(fresh or {}, legacy_body, keep_running=False), "sync entry edit", keep_running=False)
        try:
            _put_entry_confirmed(ident, api, eid, body, "queued entry edit", keep_running=False)
        except ApiError as err:
            if err.code != 404:
                raise
        return None
    if kind == "delete-entry":
        eid = str(op.get("entryId") or "")
        if not eid or eid.startswith("local:"):
            raise ApiError(
                "Queued delete is waiting for its entry to be confirmed on Clockify — sync paused to avoid deleting the wrong entry",
                409,
            )
        if isinstance(op.get("base"), dict) and op["base"]:
            try:
                fresh = api.call("GET", "/workspaces/%s/time-entries/%s" % (ident.workspace_id, eid))
            except ApiError as err:
                if err.code == 404:
                    return None
                raise
            _require_unchanged_since(fresh or {}, op["base"], "sync entry delete")
        _delete_entry_confirmed(ident, api, eid, "queued entry delete")
        return None
    return None


CONFLICT_CHANGED_MSG = (
    "The queued change or its conflict changed since it was shown — nothing was sent or changed; "
    "review it again"
)


def flush_pending(
    config,
    api,
    ident,
    auth_source,
    user_retry=False,
    adopt_entry_id="",
    expected_op="",
    conflict_token_arg="",
    user_sync=False,
    queue_token_arg="",
):
    """Replay the queue in order. user_retry / adopt_entry_id are the user's answer to the conflict
    the panel showed; they are honoured only if, under the sync lock, the head op is still that op
    (expected_op) and its conflict state still has the token the panel showed. Otherwise nothing is
    replayed or changed and the stale answer is refused (409)."""
    expected_auth_sig = _auth_signature(config)
    expected_workspace = str(config.get("workspaceId") or "") if isinstance(config, dict) else ""
    auth_fp = _credential_fingerprint(api.credential, auth_source or api.auth_source)
    answering_requested = bool(user_retry or adopt_entry_id)
    with _sync_lock(), _requests_bound_to(config):  # every replay request re-checks the generation
        # 0. The credential / workspace this process captured before taking the lock must still be
        #    the configured one: a transition that completed in between (it holds this lock, so it
        #    cannot be mid-way now) bumped the generation. Nothing is sent or changed.
        if not _replay_scope_current(expected_auth_sig, expected_workspace):
            raise ApiError(ACCOUNT_CHANGED_REPLAY_MSG, 409)
        ops, queue_token = pending_snapshot(ident.workspace_id, ident.user_id, auth_fp)

        def _held(message):
            return {
                "synced": 0,
                "remaining": len(ops),
                "rateLimited": False,
                "conflict": False,
                "clearBlocked": True,
                "retryAfter": 0,
                "error": message,
            }

        # A journaled Discard / Restore of set-aside changes is incomplete: nothing is replayed
        # until the user finishes it (its partially restored queue must not be sent half-way).
        if ops and _set_aside_op_incomplete():
            return _held(SET_ASIDE_INCOMPLETE_MSG)

        # 1. Validate the user's answer first (head op + token as shown, which includes any clearHeld
        #    flag). A stale answer changes nothing: the hold, if any, stays intact.
        if answering_requested:
            head = ops[0] if ops else None
            if (
                not isinstance(head, dict)
                or _conflict_op(ops) is not head
                or not str(expected_op or "")
                or str(head.get("opId") or "") != str(expected_op)
                or conflict_token(head) != str(conflict_token_arg or "")
            ):
                return {
                    "synced": 0,
                    "remaining": len(ops),
                    "rateLimited": False,
                    "conflict": True,
                    "staleAnswer": True,
                    "retryAfter": 0,
                    "error": CONFLICT_CHANGED_MSG,
                }
        # 2. A failed Clear holds the queue on every path (sync-pending, status refresh,
        #    flush-before-mutation). Only an explicit Sync Now / Retry Sync for the exact queue shown
        #    lifts it, in the same locked step that goes on to send.
        approved = None  # exact ops (copies) the user approved for a held queue, in order
        if ops:
            hold, held = clear_block_state(ops)
            if held:
                if not user_sync:
                    return _held(hold)
                if not str(queue_token_arg or "") or str(queue_token_arg) != queue_token:
                    return _held("The held queue changed since it was shown — nothing was sent; review it again")
                # Consent covers exactly these ops as they are now. The hold is not stripped: each
                # approved op is released only as it is replayed below, so any op added or rewritten
                # later (new ID or different content) stays queued and keeps its hold.
                approved = [json.loads(json.dumps(op)) for op in ops if isinstance(op, dict)]
        elif clear_block_active():
            remove_clear_block()  # queue empty: nothing left to hold
        if not ops:
            return {"synced": 0, "remaining": 0, "rateLimited": False, "conflict": False, "retryAfter": 0, "error": ""}

        def _checkpoint(op_state):
            _checkpoint_pending_op(ident.workspace_id, ident.user_id, auth_fp, expected_auth_sig, op_state)

        synced = 0
        while ops:
            current = dict(ops[0])
            if approved is not None:
                expected = approved[synced] if synced < len(approved) else None
                if (
                    expected is None
                    or str(current.get("opId") or "") != str(expected.get("opId") or "")
                    or conflict_token(current) != conflict_token(expected)
                ):
                    # Not part of what the user approved (queued or rewritten after approval).
                    return dict(
                        _held(
                            "Sent %d approved change%s; %d later change%s %s not part of what you approved and stay%s "
                            "queued%s" % (
                                synced, "" if synced == 1 else "s", len(ops), "" if len(ops) == 1 else "s",
                                "was" if len(ops) == 1 else "were", "s" if len(ops) == 1 else "",
                                " (held: press Sync Now to review and send)" if held_op_ids(ops) else "",
                            )
                        ),
                        synced=synced,
                        remaining=len(ops),
                        clearBlocked=bool(held_op_ids(ops)),
                    )
            elif held_op_ids(ops):
                return dict(_held(CLEAR_BLOCKED_MSG), synced=synced, remaining=len(ops))
            # Re-check the generation immediately before this op's requests, still under the sync
            # lock that every transition must take: a switch / key change / Clear Key either
            # finished before (refused here, nothing sent) or waits until this op's requests end.
            if not _replay_scope_current(expected_auth_sig, expected_workspace):
                return {
                    "synced": synced,
                    "remaining": len(ops),
                    "rateLimited": False,
                    "conflict": False,
                    "accountChanged": True,
                    "retryAfter": 0,
                    "error": ACCOUNT_CHANGED_REPLAY_MSG,
                }
            answering = answering_requested and synced == 0  # head op verified above
            try:
                result = _replay_single_op(
                    ident,
                    api,
                    current,
                    checkpoint=_checkpoint,
                    user_retry=bool(user_retry and answering),
                    adopt_entry_id=(str(adopt_entry_id or "") if answering else ""),
                    taken_ids=list(load_confirmed_ids(ident.workspace_id, ident.user_id, auth_fp).values()),
                )
            except ApiError as err:
                if err.code == 409:
                    current["conflict"] = str(err)
                else:
                    current.pop("conflict", None)
                latest = _commit_pending_update(
                    ident.workspace_id,
                    ident.user_id,
                    auth_fp,
                    expected_auth_sig,
                    mutated_op=current,
                )
                return {
                    "synced": synced,
                    "remaining": len(latest),
                    "rateLimited": err.code == 429,
                    "conflict": err.code == 409,
                    "retryAfter": int(getattr(err, "retry_after", 0) or 0),
                    "error": str(err),
                }
            rebind = None
            if isinstance(result, dict) and str(result.get("id") or "").strip() and str(current.get("localId") or "").startswith("local:"):
                rebind = (str(current["localId"]), str(result["id"]))
            try:
                ops = _commit_pending_update(
                    ident.workspace_id,
                    ident.user_id,
                    auth_fp,
                    expected_auth_sig,
                    completed_op_id=current.get("opId"),
                    rebind=rebind,
                )
            except PendingStoreError as error:
                raise PendingStoreError(
                    "%s — \"%s\" reached Clockify but is still in the local queue; the next sync re-checks it "
                    "against Clockify before doing anything" % (error, str(current.get("summary") or current.get("kind") or "change")),
                    0,
                ) from error
            synced += 1
            if approved is not None and rebind:
                _rebind_local_refs(approved, rebind[0], rebind[1])  # same rewrite the queue just got
        if approved is not None and clear_block_active():
            remove_clear_block()  # every approved (held) op was sent; leftover markers are stale
        return {"synced": synced, "remaining": 0, "rateLimited": False, "conflict": False, "retryAfter": 0, "error": ""}


def _flush_before_mutation(config, api, ident, source, auth_fp):
    if not load_pending(ident.workspace_id, user_id=ident.user_id, auth_fingerprint=auth_fp):
        return
    flush_res = flush_pending(config, api, ident, source)
    if flush_res["remaining"] > 0:
        if flush_res.get("clearBlocked"):
            raise ApiError(flush_res["error"] + " — this action was not run", 409)
        if flush_res.get("conflict"):
            raise ApiError(flush_res["error"] or "Queued change conflicts with server timer", 409)
        if flush_res["rateLimited"]:
            raise ApiError(flush_res["error"] or "Clockify rate limit reached", 429, retry_after=flush_res["retryAfter"])
        raise ApiError(flush_res["error"] or "Earlier queued change failed to sync", 400)


def _pending_flush_incomplete_payload(config, api, ident, source, auth_fp, flush_res, default_error):
    payload = _cached_state_with_overlay(config, ident, source, auth_fp)
    payload["rateLimited"] = bool(flush_res["rateLimited"])
    if flush_res.get("retryAfter"):
        payload["retryAfterSec"] = int(flush_res["retryAfter"])
    synced = int(flush_res.get("synced") or 0)
    remaining = int(flush_res.get("remaining") or 0)
    err_msg = str(flush_res.get("error") or "").strip()
    if flush_res.get("conflict"):
        payload["ok"] = False
        payload["httpStatus"] = 409
        # pendingConflict / its token stay as read from the one pending snapshot above.
        if synced > 0:
            payload["error"] = "Synced %d queued change%s, then paused: %s" % (
                synced,
                "" if synced == 1 else "s",
                err_msg or "Queued change conflicts with server timer",
            )
        else:
            payload["error"] = err_msg or "Queued change conflicts with server timer"
    elif synced > 0 and flush_res.get("rateLimited"):
        payload["ok"] = True
        payload["note"] = "Synced %d queued change%s; %d waiting for quota" % (
            synced,
            "" if synced == 1 else "s",
            remaining,
        )
    elif synced > 0:
        payload["ok"] = False
        payload["httpStatus"] = 400
        payload["error"] = "Synced %d queued change%s, then failed: %s" % (
            synced,
            "" if synced == 1 else "s",
            err_msg or default_error,
        )
    else:
        payload["ok"] = False
        payload["httpStatus"] = 409 if flush_res.get("clearBlocked") else (429 if flush_res["rateLimited"] else 400)
        payload["error"] = err_msg or default_error
    remember_host(config, api)
    return payload


def fast_mutation_snapshot(
    config,
    api,
    ident,
    auth_source="",
    running_raw=_UNSET,
    upserted_raws=None,
    deleted_ids=None,
):
    """Apply a mutation directly onto warm cache; fall back to snapshot() on cold cache."""
    expected_auth_sig = _auth_signature(config)
    auth_fp = _credential_fingerprint(api.credential, auth_source or api.auth_source)
    cache = load_cache(ident.workspace_id, user_id=ident.user_id, auth_fingerprint=auth_fp) if (ident.workspace_id and ident.user_id and auth_fp) else {}
    if not cache or not cache.get("loadedStartDate"):
        return snapshot(config, api, ident, auth_source=auth_source)

    today_date = datetime.now().astimezone().date()
    moment = now_utc()
    first_day = str(config.get("weekStart") or "monday")
    projects_by_id = {p["id"]: p for p in (cache.get("projects") or []) if p.get("id")}
    tags_by_id = {t["id"]: t for t in (cache.get("tags") or []) if t.get("id")}

    entries = list(cache.get("recentEntries") or [])
    remove_set = {str(x) for x in (deleted_ids or []) if x}
    if remove_set:
        entries = [e for e in entries if str(e.get("id") or "") not in remove_set]

    new_views = []
    for raw in (upserted_raws or []):
        if isinstance(raw, dict) and raw.get("id"):
            view = entry_view(raw, projects_by_id, today_date, tags_by_id)
            if not view["running"]:
                new_views.append(view)
                remove_set.add(view["id"])
    if remove_set:
        entries = [e for e in entries if str(e.get("id") or "") not in remove_set]
    finished = _dedupe_sort_entries(new_views + entries, today_date)

    if running_raw is None:
        running = None
    elif running_raw is _UNSET:
        in_prog = time_entries(ident, api, {"in-progress": "true"})
        running = entry_view(in_prog[0], projects_by_id, today_date, tags_by_id) if in_prog else None
    elif isinstance(running_raw, dict) and running_raw.get("id"):
        running = entry_view(running_raw, projects_by_id, today_date, tags_by_id)
    else:
        in_prog = time_entries(ident, api, {"in-progress": "true"})
        running = entry_view(in_prog[0], projects_by_id, today_date, tags_by_id) if in_prog else None

    payload = base_payload()
    _apply_prefs_to_payload(payload, config)
    payload.update(_compute_period_totals(finished, moment, first_day))
    payload.update({
        "configured": True,
        "authSource": auth_source,
        "userId": ident.user_id,
        "userName": ident.user_name,
        "userEmail": ident.user_email,
        "workspaceId": ident.workspace_id,
        "workspaceName": str(cache.get("workspaceName") or ""),
        "running": running,
        "recentEntries": finished,
        "loadedStartDate": str(cache.get("loadedStartDate") or ""),
        "loadedEndDate": today_date.strftime("%Y-%m-%d"),
        "rangeOnly": False,
        "fullLoaded": False,
        "fetchedAt": utc_stamp(moment),
    })
    save_cache(payload, expected_auth_sig=expected_auth_sig, auth_fingerprint=auth_fp)
    _overlay_and_attach(payload, config, ident.workspace_id, ident.user_id, auth_fp)
    return payload


def _custom_fields_request(entry):
    """Map a time entry's customFieldValues (response shape) to the request's customFields shape."""
    src = entry.get("customFieldValues")
    if not isinstance(src, list):
        src = entry.get("customFields") if isinstance(entry.get("customFields"), list) else None
    if src is None:
        return None
    out = []
    for item in src:
        if isinstance(item, dict) and item.get("customFieldId"):
            out.append({"customFieldId": str(item["customFieldId"]), "value": item.get("value")})
    return out


def _entry_to_put_body(entry, keep_running=False, end_override=None):
    """Full UpdateTimeEntryRequest body reproducing a server entry (optionally reopened / re-ended)."""
    interval = entry.get("timeInterval") if isinstance(entry.get("timeInterval"), dict) else {}
    start_str = interval.get("start") or entry.get("start")
    body = {
        "start": str(start_str or ""),
        "description": str(entry.get("description") or ""),
        "billable": bool(entry.get("billable")),
        "tagIds": [str(t) for t in (entry.get("tagIds") or []) if t],
    }
    if not body["tagIds"] and isinstance(entry.get("tags"), list):
        body["tagIds"] = [str(t.get("id") or "") for t in entry["tags"] if isinstance(t, dict) and t.get("id")]
    if not keep_running:
        end_val = end_override if end_override is not None else (interval.get("end") or entry.get("end"))
        if end_val:
            body["end"] = str(end_val)
    project_obj = entry.get("project") if isinstance(entry.get("project"), dict) else {}
    project_id = str(entry.get("projectId") or project_obj.get("id") or "")
    if project_id:
        body["projectId"] = project_id
        task_obj = entry.get("task") if isinstance(entry.get("task"), dict) else {}
        task_id = str(entry.get("taskId") or task_obj.get("id") or "")
        if task_id:
            body["taskId"] = task_id
    if entry.get("type"):
        body["type"] = entry["type"]
    custom = _custom_fields_request(entry)
    if custom:
        body["customFields"] = custom
    return body


def _stop_end_stamp(entry, end_dt=None, clamp_end=True):
    orig_start_str = (entry.get("timeInterval") or {}).get("start") or entry.get("start")
    orig_start = parse_stamp(orig_start_str)
    effective_end = end_dt or now_utc()
    if orig_start is not None and (
        effective_end <= orig_start or utc_stamp(effective_end) <= utc_stamp(orig_start)
    ):
        if clamp_end:
            effective_end = orig_start + timedelta(seconds=1)
        else:
            raise ApiError(
                "Stop time must be after timer start time (start time was concurrently updated on Clockify)",
                409,
            )
    return utc_stamp(effective_end)


def _stop_already_applied(ident, api, entry_id, end_stamp):
    """True if entry_id is stopped on Clockify at exactly end_stamp (an earlier attempt landed)."""
    eid = str(entry_id or "").strip()
    end_dt = parse_stamp(end_stamp)
    if not eid or end_dt is None:
        return None
    try:
        fresh = api.call("GET", "/workspaces/%s/time-entries/%s" % (ident.workspace_id, eid))
    except ApiError as err:
        if err.code == 404:
            return None
        raise
    if not isinstance(fresh, dict):
        return None
    srv_end = parse_stamp((fresh.get("timeInterval") or {}).get("end"))
    if srv_end is not None and utc_stamp(srv_end) == utc_stamp(end_dt):
        return fresh
    return None


def stop_running(ident, api, end_dt=None, entry=None, require_running=False, clamp_end=None):
    """Stop the target timer with a PUT addressed to its entry ID only.

    Clockify has no conditional write and its only end-only call (the user-scoped stop PATCH)
    cannot name an entry, so it is not used: no other entry is ever written and there is no
    compensating write. The PUT body is built from a GET of the same entry issued immediately
    before it, and the PUT is never re-sent with that body after it may have reached Clockify;
    after an uncertain outcome the entry is re-read first (at most one rebuilt re-attempt).
    """
    if clamp_end is None:
        clamp_end = end_dt is None
    if entry is None:
        running_entries = time_entries(ident, api, {"in-progress": "true"})
        if not running_entries:
            return None
        entry = running_entries[0]
    entry_id = str(entry.get("id") or "").strip() if isinstance(entry, dict) else ""
    if not entry_id:
        return None
    path = "/workspaces/%s/time-entries/%s" % (ident.workspace_id, entry_id)
    sent_end = ""
    for attempt in range(2):
        try:
            fresh = api.call("GET", path)
        except ApiError as error:
            if error.code == 404:
                if require_running:
                    raise ApiError(
                        "Cannot stop timer: entry %s was deleted on Clockify" % _entry_label(entry_id, entry.get("description")),
                        409,
                    ) from error
                return None
            raise
        if not isinstance(fresh, dict) or not str(fresh.get("id") or "").strip():
            return None
        if str(fresh.get("id") or "").strip() != entry_id:
            _raise_running_mismatch("stop timer", entry_id, fresh)
        srv_end = parse_stamp((fresh.get("timeInterval") or {}).get("end"))
        if srv_end is not None:
            if sent_end and utc_stamp(srv_end) == sent_end:
                return fresh  # our earlier, unconfirmed PUT landed
            if require_running:
                raise ApiError(
                    "Cannot stop timer: entry %s was already stopped on Clockify"
                    % _entry_label(entry_id, fresh.get("description")),
                    409,
                )
            return None
        sent_end = _stop_end_stamp(fresh, end_dt=end_dt, clamp_end=clamp_end)
        try:
            res = api.call("PUT", path, body=_entry_to_put_body(fresh, end_override=sent_end), no_resend=True)
        except ApiError as error:
            if error.code == 404:
                if require_running:
                    raise ApiError(
                        "Cannot stop timer: entry %s was deleted on Clockify" % _entry_label(entry_id, fresh.get("description")),
                        409,
                    ) from error
                return None
            if getattr(error, "ambiguous", False) and attempt == 0:
                continue  # re-read before deciding; never re-send the stale body
            raise
        if isinstance(res, dict) and str(res.get("id") or "").strip():
            return res
        if attempt == 0:
            continue  # success status without the entry: unknown outcome, re-read before deciding
        raise ApiError("Clockify returned no entry for the stop request; refresh to verify", 0, ambiguous=True)
    raise ApiError("Clockify did not confirm the stop; refresh to verify", 0, ambiguous=True)


def _parse_tag_csv(raw):
    if raw is None:
        return None
    text = str(raw).strip()
    if text == "":
        return []
    return [part.strip() for part in text.split(",") if part.strip()]


# ---------------------------------------------------------------- commands

def open_client(config, force_identity=False):
    cred, header, source = resolve_auth(config)
    if not cred:
        return None, None, ""
    api = Api(cred, header, str(config.get("apiHost") or ""), auth_source=source, config=config)
    return api, fast_identity(config, api, force_network=force_identity), source


def _open_expected_client(config, args):
    """open_client for a command that automation may bind to the account and workspace it was meant
    for (--expected-workspace / --expected-user; one that is left out is not checked). Anything else
    in use, an empty expected value or no account at all raises AutomationSkipped. Called under the
    sync lock, before the queue is replayed. What can be told from the settings is refused without a
    request; the rest is compared with the identity that the command's own requests use. The settings
    must also still be those that _check_request_scope compares each request with."""
    workspace, user = getattr(args, "expected_workspace", None), getattr(args, "expected_user", None)
    if workspace is None and user is None:
        return open_client(config)

    def _differs(expected, actual):
        return expected is not None and expected.strip() != actual

    stored = str(config.get("workspaceId") or "").strip()
    scope = getattr(_REQUEST_SCOPE, "scope", None)
    if (
        any(value is not None and not value.strip() for value in (workspace, user))
        or (stored and _differs(workspace, stored))
        or (scope is not None and not _replay_scope_current(*scope))
    ):
        raise AutomationSkipped()
    api, ident, source = open_client(config)
    if not api or _differs(workspace, ident.workspace_id) or _differs(user, ident.user_id):
        raise AutomationSkipped()
    return api, ident, source


def remember_host(config, api):
    host = str(api.good_host or "")
    if host and host != str(config.get("apiHost") or ""):
        config["apiHost"] = host
        try:
            update_config_guarded(_auth_signature(config), {"apiHost": host})
        except OSError:
            pass  # a connection hint only; never turns a completed remote write into a failure


def unconfigured(config, note=""):
    payload = base_payload()
    _apply_prefs_to_payload(payload, config)
    payload["note"] = note
    payload["desktopSessionExpired"] = _is_desktop_session_expired(config)
    return payload


def _payload_from_cache(config, cred_source, auth_fingerprint=""):
    ws_id = str(config.get("workspaceId") or "").strip()
    fp = str(auth_fingerprint or "").strip() or _active_auth_fingerprint(config)
    if not fp:
        return None
    cache = load_cache(ws_id, auth_fingerprint=fp)
    if not cache or not cache.get("userId") or not cache.get("workspaceId"):
        return None
    today_date = datetime.now().astimezone().date()
    moment = now_utc()
    first_day = str(config.get("weekStart") or "monday")
    finished = _dedupe_sort_entries(list(cache.get("recentEntries") or []), today_date)
    projects = list(cache.get("projects") or [])
    tags = list(cache.get("tags") or [])
    clients = list(cache.get("clients") or [])
    workspaces = list(cache.get("workspaces") or [])
    has_full = bool(projects or workspaces)
    cached_run = cache.get("running")
    clean_run = (
        dict(cached_run)
        if (
            isinstance(cached_run, dict)
            and cached_run.get("id")
            and not str(cached_run.get("id") or "").startswith("local:")
        )
        else None
    )

    payload = base_payload()
    _apply_prefs_to_payload(payload, config)
    payload.update(_compute_period_totals(finished, moment, first_day))
    payload.update({
        "configured": True,
        "authSource": cred_source,
        "userId": str(cache.get("userId") or ""),
        "userName": str(cache.get("userName") or ""),
        "userEmail": str(cache.get("userEmail") or ""),
        "workspaceId": str(cache.get("workspaceId") or ""),
        "workspaceName": str(cache.get("workspaceName") or ""),
        "workspaces": workspaces,
        "running": clean_run,
        "recentEntries": finished,
        "loadedStartDate": str(cache.get("loadedStartDate") or ""),
        "loadedEndDate": str(cache.get("loadedEndDate") or ""),
        "rangeOnly": False,
        "projects": projects,
        "tags": tags,
        "clients": clients,
        "fullLoaded": has_full,
        "fullLoadedAt": str(cache.get("fullLoadedAt") or ""),
        "fetchedAt": str(cache.get("updatedAt") or ""),
    })
    return payload


def cmd_status(args):
    config = load_config()
    if getattr(args, "from_cache", False):
        cred, _, source = resolve_auth(config)
        if not cred:
            payload = unconfigured(config)
            _attach_quota_and_pending(payload, config)
            return payload
        fp = _credential_fingerprint(cred, source)
        cached_payload = _payload_from_cache(config, source, fp)
        if cached_payload is not None:
            _overlay_and_attach(cached_payload, config, cached_payload.get("workspaceId"), cached_payload.get("userId"), fp)
            return cached_payload
    api, ident, source = open_client(config, force_identity=bool(args.full))
    if not api:
        payload = unconfigured(config)
        _attach_quota_and_pending(payload, config)
        return payload

    start_date = getattr(args, "start_date", "") or ""
    end_date = getattr(args, "end_date", "") or ""
    is_custom = bool(str(start_date).strip() or str(end_date).strip())
    auth_fp = _credential_fingerprint(api.credential, source)
    flush_note = ""
    if not is_custom and load_pending(ident.workspace_id, user_id=ident.user_id, auth_fingerprint=auth_fp):
        flush_res = flush_pending(config, api, ident, source)
        if flush_res.get("clearBlocked"):
            flush_note = flush_res["error"]  # refresh still runs; the blocked queue is not sent
        elif flush_res["remaining"] > 0:
            return _pending_flush_incomplete_payload(
                config,
                api,
                ident,
                source,
                auth_fp,
                flush_res,
                "Failed to sync queued changes",
            )
        if flush_res["synced"] > 0:
            flush_note = "Synced %d queued change%s" % (flush_res["synced"], "" if flush_res["synced"] == 1 else "s")

    payload = snapshot(
        config,
        api,
        ident,
        full=args.full,
        auth_source=source,
        start_date=start_date,
        end_date=end_date,
    )
    if flush_note and not payload.get("note"):
        payload["note"] = flush_note
    remember_host(config, api)
    return payload


def _csv_safe(value):
    text = str(value if value is not None else "")
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def cmd_export_csv(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)

    start_date = str(getattr(args, "start_date", "") or "").strip()
    end_date = str(getattr(args, "end_date", "") or "").strip()
    snap = snapshot(config, api, ident, full=False, auth_source=source, start_date=start_date, end_date=end_date)
    entries = list(snap.get("recentEntries") or [])

    proj_filter = str(getattr(args, "project", "") or "").strip()
    task_filter = str(getattr(args, "task", "") or "").strip()
    tag_filter = str(getattr(args, "tag", "") or "").strip()
    bill_filter = str(getattr(args, "billable", "all") or "all").strip().lower()
    query_filter = str(getattr(args, "query", "") or "").strip().lower()

    filtered = []
    for e in entries:
        if proj_filter and e.get("projectId") != proj_filter:
            continue
        if task_filter and e.get("taskId") != task_filter:
            continue
        if tag_filter and tag_filter not in (e.get("tagIds") or []):
            continue
        if bill_filter == "billable" and not e.get("billable"):
            continue
        if bill_filter == "non-billable" and e.get("billable"):
            continue
        if query_filter:
            hay = " ".join([
                str(e.get("description") or ""),
                str(e.get("projectName") or ""),
                str(e.get("clientName") or ""),
                str(e.get("taskName") or ""),
                " ".join(e.get("tagNames") or []),
                str(e.get("dateLabel") or ""),
            ]).lower()
            if query_filter not in hay:
                continue
        filtered.append(e)

    eff_start = start_date or str(snap.get("loadedStartDate") or "")
    eff_end = end_date or str(snap.get("loadedEndDate") or "")
    s_lbl = re.sub(r"[^A-Za-z0-9._-]", "_", eff_start or "start")
    e_lbl = re.sub(r"[^A-Za-z0-9._-]", "_", eff_end or "today")
    out_raw = str(getattr(args, "output", "") or "").strip()
    if out_raw:
        out_path = Path(out_raw).expanduser()
    else:
        out_path = default_download_dir() / ("clockify-report-%s_to_%s.csv" % (s_lbl, e_lbl))
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ApiError("Cannot write the report to %s: %s" % (out_path, error.strerror or error), 0) from error

    overwrite = bool(getattr(args, "overwrite", False))
    try:
        _refuse_unsafe_target(out_path)  # never truncate through a link or into a FIFO / device
    except OSError as error:
        raise ApiError("Cannot write the report to %s: %s" % (out_path, error.strerror or error), 0) from error
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite else os.O_EXCL)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(out_path, flags, 0o600)
    except FileExistsError:
        payload = base_payload()
        _apply_prefs_to_payload(payload, config)
        payload.update({
            "ok": False,
            "configured": True,
            "authSource": source,
            "exportExists": True,
            "exportPath": str(out_path),
            "exportStartDate": eff_start,
            "exportEndDate": eff_end,
            "error": "Report %s already exists. Confirm replace to overwrite." % out_path.name,
        })
        remember_host(config, api)
        return payload
    except OSError as error:
        raise ApiError("Cannot write the report to %s: %s" % (out_path, error.strerror or error), 0) from error

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):  # swapped in after the check above
            raise ApiError("Cannot write the report to %s: it is not a regular file" % out_path, 0)
        os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        raise

    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["Date", "Start", "End", "Duration", "Seconds", "Description", "Project", "Client", "Task", "Tags", "Billable"])
        for e in filtered:
            writer.writerow([
                _csv_safe(e.get("dateIso", "")),
                _csv_safe(e.get("startLocal", "")),
                _csv_safe(e.get("endLocal", "")),
                _csv_safe(_format_hms(e.get("seconds", 0))),
                int(e.get("seconds", 0)),
                _csv_safe(e.get("description", "")),
                _csv_safe(e.get("projectName", "")),
                _csv_safe(e.get("clientName", "")),
                _csv_safe(e.get("taskName", "")),
                _csv_safe(", ".join(e.get("tagNames") or [])),
                "Yes" if e.get("billable") else "No",
            ])

    payload = base_payload()
    _apply_prefs_to_payload(payload, config)
    payload.update({
        "configured": True,
        "authSource": source,
        "userId": ident.user_id,
        "userName": ident.user_name,
        "workspaceId": ident.workspace_id,
        "rangeOnly": True,
        "exportPath": str(out_path),
        "note": "Exported %d entries to %s" % (len(filtered), out_path.name),
    })
    remember_host(config, api)
    return payload


def _persist_stopped_entry_to_cache(config, api, ident, source, auth_fp, stopped_raw):
    if not isinstance(stopped_raw, dict) or not stopped_raw.get("id"):
        return
    cache = load_cache(ident.workspace_id, user_id=ident.user_id, auth_fingerprint=auth_fp)
    if cache and cache.get("loadedStartDate"):
        fast_mutation_snapshot(
            config,
            api,
            ident,
            auth_source=source,
            running_raw=None,
            upserted_raws=[stopped_raw],
        )


def _find_cached_entry(overlaid, entry_id):
    eid = str(entry_id or "")
    for item in (overlaid.get("recentEntries") or []):
        if str(item.get("id") or "") == eid:
            return item
    run = overlaid.get("running")
    if isinstance(run, dict) and str(run.get("id") or "") == eid:
        return run
    return None


def _local_timer_running(overlaid):
    running = overlaid.get("running")
    return isinstance(running, dict) and str(running.get("id") or "").startswith("local:")


def _require_idle(config, api, ident, source, auth_fp):
    """Raise unless Clockify answers right now that no timer is running and none runs in the local
    queue. Unlike time_entries, only a real list counts: an empty or odd answer proves nothing.

    The API offers no conditional create, so a timer started elsewhere between this answer and the
    arrival of the POST cannot be seen. The caller sends the POST directly after this, which keeps
    that gap to one round trip."""
    if _local_timer_running(_cached_state_with_overlay(config, ident, source, auth_fp)):
        raise TimerAlreadyRunning()
    entries = api.call(
        "GET",
        "/workspaces/%s/user/%s/time-entries" % (ident.workspace_id, ident.user_id),
        params={"hydrated": "true", "in-progress": "true"},
    )
    if entries == []:
        return
    entry = entries[0] if isinstance(entries, list) else None
    if not isinstance(entry, dict) or not entry.get("id"):
        raise ApiError("Clockify did not confirm that no timer is running — nothing was started")
    raise TimerAlreadyRunning(entry)


def _left_alone_payload(config, api, ident, source, auth_fp, found):
    """The answer of start --only-if-idle when a timer was already running: that timer, untouched."""
    payload = None
    if found.entry is not None:
        try:
            payload = fast_mutation_snapshot(config, api, ident, auth_source=source, running_raw=found.entry)
        except ApiError:
            pass  # no cache and it could not be loaded: what is known is still shown
    if payload is None:
        payload = _cached_state_with_overlay(config, ident, source, auth_fp)
        if found.entry is not None:
            payload["running"] = entry_view(found.entry, {})
    payload["automationSkipped"] = True
    payload["note"] = str(found)
    remember_host(config, api)
    return payload


def _save_start_defaults(config, args, project_id):
    if getattr(args, "only_if_idle", False):
        return  # an automatic start is not a choice of the user
    updates = {}
    if args.project is not None and project_id != str(config.get("defaultProjectId") or ""):
        config["defaultProjectId"] = project_id
        updates["defaultProjectId"] = project_id
        if not project_id:
            config["defaultTaskId"] = ""
            updates["defaultTaskId"] = ""
    if args.task is not None:
        tid = str(args.task).strip() if project_id else ""
        if tid != str(config.get("defaultTaskId") or ""):
            config["defaultTaskId"] = tid
            updates["defaultTaskId"] = tid
    if updates:
        update_config_guarded(_auth_signature(config), updates)


@_user_write
def cmd_start(args):
    """Stop the running timer and start a new one. With --only-if-idle (automation) nothing is ever
    stopped and nothing is queued for later: the timer is created only if _require_idle passes
    directly before the POST."""
    config = load_config()
    api, ident, source = _open_expected_client(config, args)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    start_dt = parse_user_datetime(args.start) if args.start else now_utc()
    body = {"start": utc_stamp(start_dt)}
    description = str(args.description or "").strip()
    if description:
        body["description"] = description

    project_id = str(config.get("defaultProjectId") or "") if args.project is None else str(args.project).strip()
    if project_id:
        body["projectId"] = project_id
        task_id = str(config.get("defaultTaskId") or "") if args.task is None else str(args.task).strip()
        if task_id:
            body["taskId"] = task_id

    tag_ids = _parse_tag_csv(args.tags)
    if tag_ids is None:
        tag_ids = _default_tag_ids(config)
    if tag_ids:
        body["tagIds"] = tag_ids

    if args.billable is not None:
        body["billable"] = bool(args.billable)
    elif _bool_pref(config, "defaultBillable", False):
        body["billable"] = True

    fetched_running = None
    stopped_raw = None
    stopped_on_server = False
    checked_no_server_running = False
    only_if_idle = bool(getattr(args, "only_if_idle", False))
    expected_id = _clean_expected_id(getattr(args, "expected_id", ""))
    overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
    if only_if_idle and _local_timer_running(overlaid):
        return _left_alone_payload(config, api, ident, source, auth_fp, TimerAlreadyRunning())
    expected_id = _guard_local_expected(
        getattr(args, "expected_id", ""), overlaid.get("running"), "start timer",
        load_confirmed_ids(ident.workspace_id, ident.user_id, auth_fp),
    )
    try:
        _flush_before_mutation(config, api, ident, source, auth_fp)
        overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
        has_local_running = _local_timer_running(overlaid)
        if not has_local_running and not only_if_idle:
            running_entries = time_entries(ident, api, {"in-progress": "true"})
            fetched_running = running_entries[0] if running_entries else None
            if fetched_running is not None:
                if expected_id and str(fetched_running.get("id") or "") != expected_id:
                    _raise_running_mismatch("start timer", expected_id, fetched_running)
                stopped_raw = stop_running(ident, api, entry=fetched_running)
                stopped_on_server = True
            else:
                checked_no_server_running = True
        created_raw = _checkpointed_create(
            config, api, ident, auth_fp, body, kind="start", summary="Start timer",
            known_running_ids=_known_running_ids(has_local_running, fetched_running),
            before_send=(lambda: _require_idle(config, api, ident, source, auth_fp)) if only_if_idle else None,
        )
    except TimerAlreadyRunning as found:
        return _left_alone_payload(config, api, ident, source, auth_fp, found)
    except ApiError as err:
        if getattr(err, "checkpointed", False):
            _save_start_defaults(config, args, project_id)
            return _unconfirmed_create_payload(config, api, ident, source, auth_fp, err, stopped_raw if stopped_on_server else None)
        if err.code != 429 or only_if_idle:
            raise
        overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
        if stopped_on_server and stopped_raw:
            _persist_stopped_entry_to_cache(config, api, ident, source, auth_fp, stopped_raw)
        _save_start_defaults(config, args, project_id)
        stop_before = (not stopped_on_server) and (not checked_no_server_running) and (overlaid.get("running") is not None or bool(expected_id))
        stop_target_id, stop_target_desc = (
            _resolve_running_target(
                expected_id,
                fetched_entry=fetched_running,
                cached_running=overlaid.get("running") if isinstance(overlaid.get("running"), dict) else None,
            )
            if stop_before
            else ("", "")
        )
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "start",
            "localId": "local:" + uuid.uuid4().hex,
            "stopBeforeStart": bool(stop_before),
            "body": body,
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Start timer",
        }
        if stop_before:
            op["stopTargetEntryId"] = stop_target_id
            prev_run = overlaid.get("running") if isinstance(overlaid.get("running"), dict) else None
            prev_id = str((prev_run or {}).get("id") or "")
            if not stop_target_id and prev_id.startswith("local:"):
                # Bind the implied stop to the queued local timer that was displayed.
                op["stopTargetLocalId"] = prev_id
                op.pop("stopTargetEntryId", None)
            if stop_target_desc:
                op["stopTargetDescription"] = stop_target_desc
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Timer started locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )

    _save_start_defaults(config, args, project_id)
    payload = fast_mutation_snapshot(
        config,
        api,
        ident,
        auth_source=source,
        running_raw=created_raw,
        upserted_raws=[stopped_raw] if stopped_raw else None,
    )
    payload["note"] = "Timer started"
    remember_host(config, api)
    return payload


@_user_write
def cmd_stop(args):
    config = load_config()
    api, ident, source = _open_expected_client(config, args)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    at_val = getattr(args, "at", None)
    mins_ago = getattr(args, "minutes_ago", 0) or 0
    expected_id = _clean_expected_id(getattr(args, "expected_id", ""))
    overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
    local_run = overlaid.get("running")
    expected_id = _guard_local_expected(
        getattr(args, "expected_id", ""), local_run, "stop timer",
        load_confirmed_ids(ident.workspace_id, ident.user_id, auth_fp),
    )
    is_local_running = isinstance(local_run, dict) and str(local_run.get("id") or "").startswith("local:")

    def _compute_stop_dt(orig_start):
        if at_val or mins_ago > 0:
            dt = parse_user_datetime(at_val, fallback_dt=orig_start) if at_val else (now_utc() - timedelta(minutes=int(mins_ago)))
            if dt > now_utc():
                dt = now_utc()
            if orig_start and dt <= orig_start:
                raise ApiError("Stop time must be after timer start time")
            return dt
        return now_utc()

    if is_local_running:
        orig_start = parse_stamp(local_run.get("start"))
        end_dt = _compute_stop_dt(orig_start)
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "stop",
            "end": utc_stamp(end_dt),
            "targetLocalId": str(local_run.get("id") or ""),
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Stop timer",
        }
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Timer stopped locally — will sync when quota resets",
            rate_limited=False,
        )

    end_dt = None
    fetched_running = None
    try:
        _flush_before_mutation(config, api, ident, source, auth_fp)
        running_entries = time_entries(ident, api, {"in-progress": "true"})
        if not running_entries:
            payload = fast_mutation_snapshot(config, api, ident, auth_source=source, running_raw=None)
            payload["error"] = "No timer is running"
            return payload
        fetched_running = running_entries[0]
        if expected_id and str(fetched_running.get("id") or "") != expected_id:
            _raise_running_mismatch("stop timer", expected_id, fetched_running)
        if at_val or mins_ago > 0:
            orig_start = parse_stamp((fetched_running.get("timeInterval") or {}).get("start"))
            end_dt = _compute_stop_dt(orig_start)
        stopped_raw = stop_running(
            ident,
            api,
            end_dt=end_dt,
            entry=fetched_running,
            require_running=True,
            clamp_end=(not (at_val or mins_ago > 0)),
        )
        if stopped_raw is None:
            missing_id = expected_id or str((fetched_running or {}).get("id") or "")
            if missing_id:
                raise ApiError(
                    "Cannot stop timer: expected entry %s disappeared on Clockify before it could be stopped"
                    % missing_id,
                    409,
                )
    except ApiError as err:
        if err.code != 429:
            raise
        orig_start = parse_stamp(
            (fetched_running.get("timeInterval") or {}).get("start")
            if isinstance(fetched_running, dict)
            else (local_run.get("start") if isinstance(local_run, dict) else None)
        )
        end_dt = _compute_stop_dt(orig_start)
        target_id, target_desc = _resolve_running_target(
            expected_id,
            fetched_entry=fetched_running,
            cached_running=local_run if isinstance(local_run, dict) else None,
        )
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "stop",
            "end": utc_stamp(end_dt),
            "targetEntryId": target_id,
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Stop timer",
        }
        if target_desc:
            op["targetDescription"] = target_desc
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Timer stopped locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )

    payload = fast_mutation_snapshot(
        config,
        api,
        ident,
        auth_source=source,
        running_raw=None,
        upserted_raws=[stopped_raw] if stopped_raw else None,
    )
    if stopped_raw is not None:
        payload["note"] = "Timer stopped"
    else:
        payload["error"] = "No timer is running"
    remember_host(config, api)
    return payload


@_user_write
def cmd_discard(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    expected_id = _clean_expected_id(getattr(args, "expected_id", ""))
    overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
    local_run = overlaid.get("running")
    expected_id = _guard_local_expected(
        getattr(args, "expected_id", ""), local_run, "discard timer",
        load_confirmed_ids(ident.workspace_id, ident.user_id, auth_fp),
    )
    if isinstance(local_run, dict) and str(local_run.get("id") or "").startswith("local:"):
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "discard",
            "targetLocalId": str(local_run.get("id") or ""),
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Discard running timer",
        }
        return _queued_response(config, ident, source, auth_fp, op, "Local timer discarded", rate_limited=False)

    fetched_running = None
    try:
        _flush_before_mutation(config, api, ident, source, auth_fp)
        running_entries = time_entries(ident, api, {"in-progress": "true"})
        if not running_entries:
            payload = fast_mutation_snapshot(config, api, ident, auth_source=source, running_raw=None)
            payload["error"] = "No timer is running"
            return payload
        fetched_running = running_entries[0]
        entry_id = str(fetched_running.get("id") or "")
        if expected_id and entry_id != expected_id:
            _raise_running_mismatch("discard timer", expected_id, fetched_running)
        _delete_entry_confirmed(ident, api, entry_id, "discard timer", fetched_running.get("description"))
    except ApiError as err:
        if err.code != 429:
            raise
        target_id, target_desc = _resolve_running_target(
            expected_id,
            fetched_entry=fetched_running,
            cached_running=local_run if isinstance(local_run, dict) else None,
        )
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "discard",
            "targetEntryId": target_id,
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Discard running timer",
        }
        if target_desc:
            op["targetDescription"] = target_desc
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Timer discarded locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )
    payload = fast_mutation_snapshot(config, api, ident, auth_source=source, running_raw=None, deleted_ids=[entry_id])
    payload["note"] = "Running timer discarded"
    remember_host(config, api)
    return payload


@_user_write
def cmd_split_running(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    at_val = getattr(args, "at", None)
    mins_ago = getattr(args, "minutes_ago", 0) or 0
    expected_id = _clean_expected_id(getattr(args, "expected_id", ""))
    overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
    local_run = overlaid.get("running")
    expected_id = _guard_local_expected(
        getattr(args, "expected_id", ""), local_run, "split timer",
        load_confirmed_ids(ident.workspace_id, ident.user_id, auth_fp),
    )

    def _compute_split_dt(orig_start):
        if at_val:
            dt = parse_user_datetime(at_val, fallback_dt=orig_start)
        elif mins_ago > 0:
            dt = now_utc() - timedelta(minutes=int(mins_ago))
        else:
            dt = now_utc()
        now = now_utc()
        if dt > now:
            dt = now
        if orig_start and dt <= orig_start:
            raise ApiError("Split time must be after running timer start time")
        return dt

    if isinstance(local_run, dict) and str(local_run.get("id") or "").startswith("local:"):
        split_dt = _compute_split_dt(parse_stamp(local_run.get("start")))
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "split-running",
            "splitAt": utc_stamp(split_dt),
            "newLocalId": "local:" + uuid.uuid4().hex,
            "targetLocalId": str(local_run.get("id") or ""),
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Split timer",
        }
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Timer split locally — will sync when quota resets",
            rate_limited=False,
        )

    existing = None
    stopped_raw = None
    stopped_on_server = False
    new_body = None
    split_dt = None
    try:
        _flush_before_mutation(config, api, ident, source, auth_fp)
        running_entries = time_entries(ident, api, {"in-progress": "true"})
        if not running_entries:
            payload = fast_mutation_snapshot(config, api, ident, auth_source=source, running_raw=None)
            payload["error"] = "No timer is running"
            return payload
        existing = running_entries[0]
        if expected_id and str(existing.get("id") or "") != expected_id:
            _raise_running_mismatch("split timer", expected_id, existing)
        orig_start = parse_stamp((existing.get("timeInterval") or {}).get("start"))
        split_dt = _compute_split_dt(orig_start)
        stopped_raw = stop_running(ident, api, end_dt=split_dt, entry=existing, require_running=True, clamp_end=False)
        if not isinstance(stopped_raw, dict) or not str(stopped_raw.get("id") or "").strip():
            raise ApiError(
                "Cannot split timer: original entry %s disappeared on Clockify before it could be stopped"
                % _entry_label(str(existing.get("id") or ""), existing.get("description")),
                409,
            )
        stopped_on_server = True
        new_body = _build_split_successor_body(stopped_raw, _split_start_from_stopped(stopped_raw, utc_stamp(split_dt)))
        created_raw = _checkpointed_create(config, api, ident, auth_fp, new_body, kind="start", summary="Start split timer")
    except ApiError as err:
        if getattr(err, "checkpointed", False):
            return _unconfirmed_create_payload(config, api, ident, source, auth_fp, err, stopped_raw)
        if err.code != 429:
            raise
        if stopped_on_server and new_body is not None:
            if stopped_raw:
                _persist_stopped_entry_to_cache(config, api, ident, source, auth_fp, stopped_raw)
            op = {
                "opId": uuid.uuid4().hex,
                "kind": "start",
                "localId": "local:" + uuid.uuid4().hex,
                "stopBeforeStart": False,
                "body": new_body,
                "queuedAt": utc_stamp(now_utc()),
                "summary": "Start split timer",
            }
        else:
            orig_start = parse_stamp(
                (existing.get("timeInterval") or {}).get("start")
                if isinstance(existing, dict)
                else (local_run.get("start") if isinstance(local_run, dict) else None)
            )
            if split_dt is None:
                split_dt = _compute_split_dt(orig_start)
            target_id, target_desc = _resolve_running_target(
                expected_id,
                fetched_entry=existing,
                cached_running=local_run if isinstance(local_run, dict) else None,
            )
            if isinstance(local_run, dict):
                split_iso = utc_stamp(split_dt)
                stop_op = {
                    "opId": uuid.uuid4().hex,
                    "kind": "stop",
                    "end": split_iso,
                    "targetEntryId": target_id,
                    "queuedAt": utc_stamp(now_utc()),
                    "summary": "Stop timer at split",
                }
                if target_desc:
                    stop_op["targetDescription"] = target_desc
                enqueue_pending_op(config, ident, auth_fp, stop_op)
                split_body = {
                    "start": split_iso,
                    "description": str(local_run.get("description") or "").strip(),
                    "billable": bool(local_run.get("billable")),
                }
                if local_run.get("projectId"):
                    split_body["projectId"] = str(local_run["projectId"])
                    if local_run.get("taskId"):
                        split_body["taskId"] = str(local_run["taskId"])
                tids = [str(t) for t in (local_run.get("tagIds") or []) if t]
                if tids:
                    split_body["tagIds"] = tids
                op = {
                    "opId": uuid.uuid4().hex,
                    "kind": "start",
                    "localId": "local:" + uuid.uuid4().hex,
                    "stopBeforeStart": False,
                    "body": split_body,
                    "queuedAt": utc_stamp(now_utc()),
                    "summary": "Start split timer",
                }
            else:
                op = {
                    "opId": uuid.uuid4().hex,
                    "kind": "split-running",
                    "splitAt": utc_stamp(split_dt),
                    "newLocalId": "local:" + uuid.uuid4().hex,
                    "targetEntryId": target_id,
                    "queuedAt": utc_stamp(now_utc()),
                    "summary": "Split timer",
                }
                if target_desc:
                    op["targetDescription"] = target_desc
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Timer split locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )

    payload = fast_mutation_snapshot(
        config,
        api,
        ident,
        auth_source=source,
        running_raw=created_raw,
        upserted_raws=[stopped_raw] if stopped_raw else None,
    )
    payload["note"] = "Timer split into new entry"
    remember_host(config, api)
    return payload


def _build_entry_put_body(existing, args, keep_running=False):
    interval = existing.get("timeInterval") or {}
    orig_start = parse_stamp(interval.get("start"))
    orig_end = parse_stamp(interval.get("end"))

    if args.start is not None and str(args.start).strip() != "":
        date_hint = getattr(args, "date", "") or ""
        new_start = parse_user_datetime(args.start, date_hint=date_hint, fallback_dt=orig_start)
    else:
        new_start = orig_start

    adjust = getattr(args, "adjust_minutes", 0) or 0
    if adjust != 0 and new_start is not None:
        # Positive adjust adds elapsed minutes (moves start earlier).
        new_start = new_start - timedelta(minutes=adjust)
        now = now_utc()
        if keep_running and new_start >= now:
            new_start = now - timedelta(seconds=1)

    body = {
        "start": utc_stamp(new_start),
        "description": str(existing.get("description") or "") if args.description is None else str(args.description).strip(),
    }
    if args.billable is not None and bool(args.billable) != bool(existing.get("billable")):
        body["billable"] = bool(args.billable)

    if not keep_running:
        if getattr(args, "end", None):
            date_hint = getattr(args, "date", "") or ""
            new_end = parse_user_datetime(args.end, date_hint=date_hint, fallback_dt=orig_end or new_start)
            if new_end <= new_start and str(args.end).strip().startswith("00:"):
                new_end += timedelta(days=1)
        else:
            new_end = orig_end
        if new_end is not None:
            if new_end <= new_start:
                raise ApiError("End time must be after start time")
            body["end"] = utc_stamp(new_end)

    project_id = str(existing.get("projectId") or "") if args.project is None else str(args.project).strip()
    if project_id:
        body["projectId"] = project_id
        task_id = str(existing.get("taskId") or "") if args.task is None else str(args.task).strip()
        if task_id:
            body["taskId"] = task_id

    parsed_tags = _parse_tag_csv(args.tags)
    tag_ids = [str(t) for t in (existing.get("tagIds") or []) if t] if parsed_tags is None else parsed_tags
    body["tagIds"] = tag_ids
    return body


@_user_write
def cmd_update_running(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    expected_id = _clean_expected_id(getattr(args, "expected_id", ""))
    overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
    local_run = overlaid.get("running")
    expected_id = _guard_local_expected(
        getattr(args, "expected_id", ""), local_run, "update running timer",
        load_confirmed_ids(ident.workspace_id, ident.user_id, auth_fp),
    )
    if isinstance(local_run, dict) and str(local_run.get("id") or "").startswith("local:"):
        raw_local = _view_to_raw(local_run)
        body = _build_entry_put_body(raw_local, args, keep_running=True)
        body.setdefault("billable", bool(raw_local.get("billable")))
        local_changes = _body_changes(raw_local, body, keep_running=True)
        local_base = _entry_fields(raw_local)
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "update-running",
            "targetLocalId": str(local_run.get("id") or ""),
            "changes": local_changes,
            "base": {f: local_base.get(f) for f in local_changes},
            "body": body,
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Update running timer",
        }
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Running timer updated locally — will sync when quota resets",
            rate_limited=False,
        )

    existing = None
    try:
        _flush_before_mutation(config, api, ident, source, auth_fp)
        running_entries = time_entries(ident, api, {"in-progress": "true"})
        if not running_entries:
            payload = fast_mutation_snapshot(config, api, ident, auth_source=source, running_raw=None)
            payload["error"] = "No timer is running"
            return payload
        existing = running_entries[0]
        entry_id = str(existing.get("id") or "")
        if expected_id and entry_id != expected_id:
            _raise_running_mismatch("update running timer", expected_id, existing)
        # Three-way merge against what the panel showed (cached running view) so fields the user
        # did not touch keep any newer server value instead of being overwritten with stale ones.
        base_raw = _view_to_raw(local_run) if isinstance(local_run, dict) and str(local_run.get("id") or "") == entry_id else existing
        desired = _build_entry_put_body(base_raw, args, keep_running=True)
        changes = _body_changes(base_raw, desired, keep_running=True)
        body = _merge_entry_edit(existing, _entry_fields(base_raw), changes, "update running timer", keep_running=True)
        # Nothing changed -> no write at all (a no-op PUT could still clobber a concurrent edit).
        updated_raw = _put_entry_confirmed(ident, api, entry_id, body, "update running timer", keep_running=True) if changes else existing
    except ApiError as err:
        if err.code != 429:
            raise
        fetched_existing = existing
        if existing is None:
            if not isinstance(local_run, dict):
                raise
            existing = _view_to_raw(local_run)
        target_id, target_desc = _resolve_running_target(
            expected_id,
            fetched_entry=fetched_existing,
            cached_running=local_run if isinstance(local_run, dict) else None,
        )
        base_raw = _view_to_raw(local_run) if isinstance(local_run, dict) and str(local_run.get("id") or "") == str(existing.get("id") or "") else existing
        body = _build_entry_put_body(base_raw, args, keep_running=True)
        body.setdefault("billable", bool(base_raw.get("billable")))
        changes = _body_changes(base_raw, body, keep_running=True)
        base_fields = _entry_fields(base_raw)
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "update-running",
            "targetEntryId": target_id,
            "body": body,
            "changes": changes,
            "base": {f: base_fields.get(f) for f in changes},
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Update running timer",
        }
        if target_desc:
            op["targetDescription"] = target_desc
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Running timer updated locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )
    payload = fast_mutation_snapshot(config, api, ident, auth_source=source, running_raw=updated_raw)
    payload["note"] = "Running timer updated"
    remember_host(config, api)
    return payload


@_user_write
def cmd_add_manual(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    start_dt = parse_user_datetime(args.start, date_hint=args.date)
    end_dt = parse_user_datetime(args.end, date_hint=args.date)
    if end_dt <= start_dt and str(args.end).strip().startswith("00:"):
        end_dt += timedelta(days=1)
    if end_dt <= start_dt:
        raise ApiError("End time must be after start time")

    body = {
        "start": utc_stamp(start_dt),
        "end": utc_stamp(end_dt),
        "description": str(args.description or "").strip(),
        "billable": bool(args.billable) if args.billable is not None else _bool_pref(config, "defaultBillable", False),
    }
    project_id = str(args.project or "").strip()
    if project_id:
        body["projectId"] = project_id
        task_id = str(args.task or "").strip()
        if task_id:
            body["taskId"] = task_id
    tag_ids = _parse_tag_csv(args.tags)
    if tag_ids:
        body["tagIds"] = tag_ids

    try:
        _flush_before_mutation(config, api, ident, source, auth_fp)
        created_raw = _checkpointed_create(config, api, ident, auth_fp, body, kind="add-manual", summary="Add manual entry")
    except ApiError as err:
        if getattr(err, "checkpointed", False):
            return _unconfirmed_create_payload(config, api, ident, source, auth_fp, err)
        if err.code != 429:
            raise
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "add-manual",
            "localId": "local:" + uuid.uuid4().hex,
            "body": body,
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Add manual entry",
        }
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Manual entry saved locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )
    payload = fast_mutation_snapshot(
        config,
        api,
        ident,
        auth_source=source,
        upserted_raws=[created_raw] if isinstance(created_raw, dict) else None,
    )
    payload["note"] = "Manual entry logged"
    remember_host(config, api)
    return payload


@_user_write
def cmd_continue_entry(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    expected_running_id = _clean_expected_id(getattr(args, "expected_running_id", ""))
    overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
    expected_running_id = _guard_local_expected(
        getattr(args, "expected_running_id", ""), overlaid.get("running"), "continue timer",
        load_confirmed_ids(ident.workspace_id, ident.user_id, auth_fp),
    )
    cached_match = _find_cached_entry(overlaid, args.id)
    has_local_running = isinstance(overlaid.get("running"), dict) and str((overlaid.get("running") or {}).get("id") or "").startswith("local:")

    def _build_continue_body(raw):
        b = {
            "start": utc_stamp(now_utc()),
            "description": str(raw.get("description") or "").strip(),
            "billable": bool(raw.get("billable")),
        }
        pid = str(raw.get("projectId") or "")
        if pid:
            b["projectId"] = pid
            tid = str(raw.get("taskId") or "")
            if tid:
                b["taskId"] = tid
        tids = [str(t) for t in (raw.get("tagIds") or []) if t]
        if tids:
            b["tagIds"] = tids
        return b

    existing = None
    fetched_running = None
    stopped_raw = None
    stopped_on_server = False
    checked_no_server_running = False
    body = None
    try:
        if str(args.id).startswith("local:"):
            if not cached_match:
                raise ApiError("Local entry not found: %s" % args.id)
            existing = _view_to_raw(cached_match)
        _flush_before_mutation(config, api, ident, source, auth_fp)
        overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
        has_local_running = isinstance(overlaid.get("running"), dict) and str((overlaid.get("running") or {}).get("id") or "").startswith("local:")
        if existing is None:
            existing = api.call("GET", "/workspaces/%s/time-entries/%s" % (ident.workspace_id, args.id)) or {}
        if not has_local_running:
            # In-progress read is the last read before the stop write (keeps the window to one round trip).
            running_entries = time_entries(ident, api, {"in-progress": "true"})
            fetched_running = running_entries[0] if running_entries else None
            if fetched_running is not None and expected_running_id and str(fetched_running.get("id") or "") != expected_running_id:
                _raise_running_mismatch("continue timer", expected_running_id, fetched_running)
            if fetched_running is not None:
                stopped_raw = stop_running(ident, api, entry=fetched_running)
                stopped_on_server = True
            else:
                checked_no_server_running = True
        body = _build_continue_body(existing)
        created_raw = _checkpointed_create(
            config, api, ident, auth_fp, body, kind="start", summary="Continue entry",
            known_running_ids=_known_running_ids(has_local_running, fetched_running),
        )
    except ApiError as err:
        if getattr(err, "checkpointed", False):
            return _unconfirmed_create_payload(config, api, ident, source, auth_fp, err, stopped_raw if stopped_on_server else None)
        if err.code != 429:
            raise
        overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
        if body is None:
            if existing is not None:
                body = _build_continue_body(existing)
            elif cached_match is not None:
                body = _build_continue_body(_view_to_raw(cached_match))
            else:
                raise
        if stopped_on_server and stopped_raw:
            _persist_stopped_entry_to_cache(config, api, ident, source, auth_fp, stopped_raw)
        stop_before = (not stopped_on_server) and (not checked_no_server_running) and (overlaid.get("running") is not None or bool(expected_running_id))
        stop_target_id, stop_target_desc = (
            _resolve_running_target(
                expected_running_id,
                fetched_entry=fetched_running,
                cached_running=overlaid.get("running") if isinstance(overlaid.get("running"), dict) else None,
            )
            if stop_before
            else ("", "")
        )
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "start",
            "localId": "local:" + uuid.uuid4().hex,
            "stopBeforeStart": bool(stop_before),
            "body": body,
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Continue entry",
        }
        if stop_before:
            op["stopTargetEntryId"] = stop_target_id
            prev_run = overlaid.get("running") if isinstance(overlaid.get("running"), dict) else None
            prev_id = str((prev_run or {}).get("id") or "")
            if not stop_target_id and prev_id.startswith("local:"):
                # Bind the implied stop to the queued local timer that was displayed.
                op["stopTargetLocalId"] = prev_id
                op.pop("stopTargetEntryId", None)
            if stop_target_desc:
                op["stopTargetDescription"] = stop_target_desc
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Continued timer locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )

    payload = fast_mutation_snapshot(
        config,
        api,
        ident,
        auth_source=source,
        running_raw=created_raw,
        upserted_raws=[stopped_raw] if stopped_raw else None,
    )
    payload["note"] = "Continued time entry"
    remember_host(config, api)
    return payload


@_user_write
def cmd_duplicate_entry(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
    cached_match = _find_cached_entry(overlaid, args.id)

    def _build_dup_body(raw):
        interval = raw.get("timeInterval") or {}
        if not interval.get("start") or not interval.get("end"):
            raise ApiError("Cannot duplicate an entry without start and end times")
        b = {
            "start": interval["start"],
            "end": interval["end"],
            "description": str(raw.get("description") or ""),
            "billable": bool(raw.get("billable")),
        }
        if raw.get("projectId"):
            b["projectId"] = raw["projectId"]
            if raw.get("taskId"):
                b["taskId"] = raw["taskId"]
        if raw.get("tagIds"):
            b["tagIds"] = raw["tagIds"]
        return b

    existing = None
    created_raw = None
    try:
        if str(args.id).startswith("local:"):
            if not cached_match:
                raise ApiError("Local entry not found: %s" % args.id)
            body = _build_dup_body(_view_to_raw(cached_match))
            _flush_before_mutation(config, api, ident, source, auth_fp)
            created_raw = _checkpointed_create(config, api, ident, auth_fp, body, kind="add-manual", summary="Duplicate entry")
        else:
            _flush_before_mutation(config, api, ident, source, auth_fp)
            # Fresh source read gives the checkpoint an exact reconcile body; the source itself is
            # excluded from reconciliation because it matches that body by definition.
            existing = api.call("GET", "/workspaces/%s/time-entries/%s" % (ident.workspace_id, args.id)) or {}
            body = _build_dup_body(existing)
            try:
                created_raw = _checkpointed_create(
                    config, api, ident, auth_fp, body, kind="add-manual", summary="Duplicate entry",
                    path="/workspaces/%s/user/%s/time-entries/%s/duplicate" % (ident.workspace_id, ident.user_id, args.id),
                    exclude_ids=[str(args.id)],
                )
            except ApiError as err:
                if getattr(err, "checkpointed", False) or err.code not in (404, 405):
                    raise
                created_raw = _checkpointed_create(
                    config, api, ident, auth_fp, body, kind="add-manual", summary="Duplicate entry",
                    exclude_ids=[str(args.id)],
                )
    except ApiError as err:
        if getattr(err, "checkpointed", False):
            return _unconfirmed_create_payload(config, api, ident, source, auth_fp, err)
        if err.code != 429:
            raise
        if existing is not None:
            body = _build_dup_body(existing)
        elif cached_match is not None:
            body = _build_dup_body(_view_to_raw(cached_match))
        else:
            raise
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "add-manual",
            "localId": "local:" + uuid.uuid4().hex,
            "body": body,
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Duplicate entry",
        }
        if not str(args.id).startswith("local:"):
            op["reconcileExcludeIds"] = [str(args.id)]
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Duplicated entry locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )

    payload = fast_mutation_snapshot(
        config,
        api,
        ident,
        auth_source=source,
        upserted_raws=[created_raw] if isinstance(created_raw, dict) else None,
    )
    payload["note"] = "Entry duplicated"
    remember_host(config, api)
    return payload


@_user_write
def cmd_update_entry(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
    cached_match = _find_cached_entry(overlaid, args.id)

    if str(args.id).startswith("local:"):
        if not cached_match:
            raise ApiError("Local entry not found: %s" % args.id)
        raw_local = _view_to_raw(cached_match)
        body = _build_entry_put_body(raw_local, args, keep_running=False)
        body.setdefault("billable", bool(raw_local.get("billable")))
        local_changes = _body_changes(raw_local, body, keep_running=False)
        local_base = _entry_fields(raw_local)
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "update-entry",
            "entryId": str(args.id),
            "changes": local_changes,
            "base": {f: local_base.get(f) for f in local_changes},
            "body": body,
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Update entry",
        }
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Entry updated locally — will sync when quota resets",
            rate_limited=False,
        )

    existing = None
    try:
        _flush_before_mutation(config, api, ident, source, auth_fp)
        existing = api.call("GET", "/workspaces/%s/time-entries/%s" % (ident.workspace_id, args.id)) or {}
        # Three-way merge: base = entry as the panel showed it (cache); only changed fields are written.
        base_raw = _view_to_raw(cached_match) if cached_match else existing
        desired = _build_entry_put_body(base_raw, args, keep_running=False)
        changes = _body_changes(base_raw, desired, keep_running=False)
        body = _merge_entry_edit(existing, _entry_fields(base_raw), changes, "update entry", keep_running=False)
        updated_raw = _put_entry_confirmed(ident, api, args.id, body, "update entry", keep_running=False) if changes else existing
    except ApiError as err:
        if err.code != 429:
            raise
        base_raw = _view_to_raw(cached_match) if cached_match else existing
        if base_raw is None:
            raise
        body = _build_entry_put_body(base_raw, args, keep_running=False)
        body.setdefault("billable", bool(base_raw.get("billable")))
        changes = _body_changes(base_raw, body, keep_running=False)
        base_fields = _entry_fields(base_raw)
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "update-entry",
            "entryId": str(args.id),
            "body": body,
            "changes": changes,
            "base": {f: base_fields.get(f) for f in changes},
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Update entry",
        }
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Entry updated locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )
    payload = fast_mutation_snapshot(
        config,
        api,
        ident,
        auth_source=source,
        upserted_raws=[updated_raw] if isinstance(updated_raw, dict) else None,
    )
    payload["note"] = "Entry updated"
    remember_host(config, api)
    return payload


@_user_write
def cmd_delete_entry(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    auth_fp = _credential_fingerprint(api.credential, source)
    if str(args.id).startswith("local:"):
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "delete-entry",
            "entryId": str(args.id),
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Delete entry",
        }
        return _queued_response(config, ident, source, auth_fp, op, "Local entry deleted", rate_limited=False)

    overlaid = _cached_state_with_overlay(config, ident, source, auth_fp)
    cached_match = _find_cached_entry(overlaid, args.id)
    base_fields = _entry_fields(_view_to_raw(cached_match)) if cached_match else {}
    try:
        _flush_before_mutation(config, api, ident, source, auth_fp)
        if base_fields:
            try:
                fresh = api.call("GET", "/workspaces/%s/time-entries/%s" % (ident.workspace_id, args.id))
            except ApiError as err:
                if err.code != 404:
                    raise
                fresh = None
            if isinstance(fresh, dict):
                _require_unchanged_since(fresh, base_fields, "delete entry")
        _delete_entry_confirmed(ident, api, args.id, "delete entry")
    except ApiError as err:
        if err.code != 429:
            raise
        op = {
            "opId": uuid.uuid4().hex,
            "kind": "delete-entry",
            "entryId": str(args.id),
            "queuedAt": utc_stamp(now_utc()),
            "summary": "Delete entry",
        }
        if base_fields:
            op["base"] = base_fields
        return _queued_response(
            config,
            ident,
            source,
            auth_fp,
            op,
            "Entry deleted locally (Clockify quota reached) — will sync automatically",
            retry_after=getattr(err, "retry_after", 0),
        )
    payload = fast_mutation_snapshot(config, api, ident, auth_source=source, deleted_ids=[str(args.id)])
    payload["note"] = "Entry deleted"
    remember_host(config, api)
    return payload


@_user_write
def cmd_create_project(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    name = str(args.name or "").strip()
    if not name:
        raise ApiError("Project name cannot be empty")
    body = {
        "name": name,
        "isPublic": bool(args.public),
        "billable": bool(args.billable),
    }
    if args.client:
        body["clientId"] = str(args.client).strip()
    if args.color:
        body["color"] = str(args.color).strip()
    created = api.call("POST", "/workspaces/%s/projects" % ident.workspace_id, body=body) or {}
    if created.get("id"):
        config["defaultProjectId"] = str(created["id"])
        config["defaultTaskId"] = ""
        update_config_guarded(_auth_signature(config), {"defaultProjectId": config["defaultProjectId"], "defaultTaskId": ""})
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Project created: %s" % name
    remember_host(config, api)
    return payload


@_user_write
def cmd_archive_project(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    proj_id = str(args.id or "").strip()
    if not proj_id:
        raise ApiError("Project id cannot be empty")
    archived = _parse_bool_arg(args.archived) if args.archived is not None else True
    existing = api.call("GET", "/workspaces/%s/projects/%s" % (ident.workspace_id, proj_id)) or {}
    body = {
        "name": str(existing.get("name") or "Project"),
        "isPublic": bool(existing.get("public", True)),
        "billable": bool(existing.get("billable", False)),
        "color": str(existing.get("color") or "#039BE5"),
        "archived": bool(archived),
    }
    if existing.get("clientId"):
        body["clientId"] = str(existing["clientId"])
    api.call("PUT", "/workspaces/%s/projects/%s" % (ident.workspace_id, proj_id), body=body)
    if archived and proj_id == str(config.get("defaultProjectId") or ""):
        config["defaultProjectId"] = ""
        config["defaultTaskId"] = ""
        update_config_guarded(_auth_signature(config), {"defaultProjectId": "", "defaultTaskId": ""})
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Project archived" if archived else "Project restored"
    remember_host(config, api)
    return payload


@_user_write
def cmd_delete_project(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    proj_id = str(args.id or "").strip()
    if not proj_id:
        raise ApiError("Project id cannot be empty")
    try:
        api.call("DELETE", "/workspaces/%s/projects/%s" % (ident.workspace_id, proj_id))
    except ApiError as err:
        if err.code != 400:
            raise
        existing = api.call("GET", "/workspaces/%s/projects/%s" % (ident.workspace_id, proj_id)) or {}
        api.call(
            "PUT",
            "/workspaces/%s/projects/%s" % (ident.workspace_id, proj_id),
            body={
                "name": str(existing.get("name") or "Project"),
                "isPublic": bool(existing.get("public", True)),
                "billable": bool(existing.get("billable", False)),
                "color": str(existing.get("color") or "#039BE5"),
                "archived": True,
            },
        )
        api.call("DELETE", "/workspaces/%s/projects/%s" % (ident.workspace_id, proj_id))
    if proj_id == str(config.get("defaultProjectId") or ""):
        config["defaultProjectId"] = ""
        config["defaultTaskId"] = ""
        update_config_guarded(_auth_signature(config), {"defaultProjectId": "", "defaultTaskId": ""})
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Project deleted"
    remember_host(config, api)
    return payload


@_user_write
def cmd_create_task(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    project_id = str(args.project or "").strip()
    name = str(args.name or "").strip()
    if not project_id:
        raise ApiError("Choose a project first")
    if not name:
        raise ApiError("Task name cannot be empty")
    created = api.call(
        "POST",
        "/workspaces/%s/projects/%s/tasks" % (ident.workspace_id, project_id),
        body={"name": name, "projectId": project_id},
    ) or {}
    if created.get("id"):
        config["defaultProjectId"] = project_id
        config["defaultTaskId"] = str(created["id"])
        update_config_guarded(_auth_signature(config), {"defaultProjectId": project_id, "defaultTaskId": config["defaultTaskId"]})
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Task created: %s" % name
    remember_host(config, api)
    return payload


@_user_write
def cmd_update_task_status(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    proj_id = str(args.project or "").strip()
    task_id = str(args.id or "").strip()
    status = str(args.status or "ACTIVE").strip().upper()
    existing = api.call("GET", "/workspaces/%s/projects/%s/tasks/%s" % (ident.workspace_id, proj_id, task_id)) or {}
    body = {"name": str(existing.get("name") or "Task"), "status": status}
    if existing.get("assigneeIds"):
        body["assigneeIds"] = existing["assigneeIds"]
    api.call("PUT", "/workspaces/%s/projects/%s/tasks/%s" % (ident.workspace_id, proj_id, task_id), body=body)
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Task marked %s" % status.lower()
    remember_host(config, api)
    return payload


@_user_write
def cmd_delete_task(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    proj_id = str(args.project or "").strip()
    task_id = str(args.id or "").strip()
    api.call("DELETE", "/workspaces/%s/projects/%s/tasks/%s" % (ident.workspace_id, proj_id, task_id))
    if task_id == str(config.get("defaultTaskId") or ""):
        config["defaultTaskId"] = ""
        update_config_guarded(_auth_signature(config), {"defaultTaskId": ""})
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Task deleted"
    remember_host(config, api)
    return payload


@_user_write
def cmd_create_tag(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    name = str(args.name or "").strip()
    if not name:
        raise ApiError("Tag name cannot be empty")
    api.call("POST", "/workspaces/%s/tags" % ident.workspace_id, body={"name": name})
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Tag created: %s" % name
    remember_host(config, api)
    return payload


@_user_write
def cmd_delete_tag(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    tag_id = str(args.id or "").strip()
    api.call("DELETE", "/workspaces/%s/tags/%s" % (ident.workspace_id, tag_id))
    default_tags = [t for t in _default_tag_ids(config) if t != tag_id]
    if default_tags != (config.get("defaultTagIds") or []):
        config["defaultTagIds"] = default_tags
        update_config_guarded(_auth_signature(config), {"defaultTagIds": default_tags})
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Tag deleted"
    remember_host(config, api)
    return payload


@_user_write
def cmd_create_client(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    name = str(args.name or "").strip()
    if not name:
        raise ApiError("Client name cannot be empty")
    api.call("POST", "/workspaces/%s/clients" % ident.workspace_id, body={"name": name})
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Client created: %s" % name
    remember_host(config, api)
    return payload


@_user_write
def cmd_delete_client(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        return unconfigured(config)
    client_id = str(args.id or "").strip()
    api.call("DELETE", "/workspaces/%s/clients/%s" % (ident.workspace_id, client_id))
    payload = snapshot(config, api, ident, full=True, auth_source=source)
    payload["note"] = "Client deleted"
    remember_host(config, api)
    return payload


def cmd_switch_workspace(args):
    ws_id = str(args.workspace or "").strip()
    if not ws_id:
        raise ApiError("Workspace id cannot be empty")
    # Choosing the workspace in use keeps its unsent queue. A queue it cannot send (left by another
    # account) can be discarded this way, as the message about such a queue says.
    config, switching, name = _choose_workspace(ws_id, {}, args.discard_queue, drop_stranded=True)
    try:
        api, ident, source = open_client(config, force_identity=True)
        if not api:
            if switching:
                raise ApiError(_no_credential_reason(config))
            return unconfigured(config)
        payload = snapshot(config, api, ident, full=True, auth_source=source)
        payload["note"] = "Workspace switched" if switching else "This workspace is already in use"
        remember_host(config, api)
        return payload
    except Exception as error:
        if not switching:
            raise
        # Must not look like a refused switch.
        raise SwitchedWorkspaceNotLoaded(error, "Switched to %s, but it" % (name or ws_id), ws_id, workspaceName=name) from error


def _load_new_account(config, api, ident, source, note, saved):
    """The answer of set-key / connect-desktop once the new credential is committed. saved says so if
    the account cannot be loaded."""
    try:
        payload = snapshot(config, api, ident, full=True, auth_source=source)
        payload["note"] = note
        remember_host(config, api)
        return payload
    except Exception as error:
        raise SwitchedWorkspaceNotLoaded(error, "%s, but the workspace" % saved, ident.workspace_id, userId=ident.user_id,
                                         userName=ident.user_name, userEmail=ident.user_email) from error


def cmd_set_key(args):
    try:
        key = sys.stdin.readline().strip()
    except UnicodeDecodeError:
        key = "\ufffd"  # not text: refused below like any other unusable key
    if not key:
        raise ApiError("No API key received")
    _check_credential(key)

    initial_cfg = load_config()
    api = Api(key, "X-Api-Key", str(initial_cfg.get("apiHost") or ""), auth_source="api-key", config=initial_cfg)
    ident = identity({}, api)
    with _account_transition_lock():  # waits for (never overlaps) a replay; fails visibly on timeout
        config = load_config()
        _require_discard_confirmed(config, args.discard_queue, "connecting this API key", AccountChangeBlocked, "set-key")
        config["apiKey"] = key
        config.pop("useDesktopSession", None)
        config.pop("desktopAccessToken", None)
        config.pop("desktopRefreshToken", None)
        config["authEpoch"] = uuid.uuid4().hex
        config["workspaceId"] = ident.workspace_id
        if ident.week_start and "weekStart" not in config:
            config["weekStart"] = ident.week_start
        commit_account_transition(config)  # old queue stays recoverable until the new config is committed

    return _load_new_account(config, api, ident, "api-key", "Connected via API key as %s" % (ident.user_name or "Clockify user"),
                             "The new API key was saved")


def cmd_connect_desktop(args):
    tok = _discover_desktop_access_token()
    if not tok:
        raise ApiError("No active Clockify Desktop session found. Sign in to Clockify Desktop first or paste an API key.")

    initial_cfg = load_config()
    api = Api(tok, "X-Auth-Token", str(initial_cfg.get("apiHost") or ""), auth_source="desktop-app", config=initial_cfg)
    ident = identity({}, api)
    with _account_transition_lock():  # waits for (never overlaps) a replay; fails visibly on timeout
        config = load_config()
        _require_discard_confirmed(config, args.discard_queue, "connecting the Clockify Desktop session", AccountChangeBlocked, "connect-desktop")
        config["useDesktopSession"] = True
        config.pop("apiKey", None)
        config.pop("desktopAccessToken", None)
        config.pop("desktopRefreshToken", None)
        config["authEpoch"] = uuid.uuid4().hex
        config["workspaceId"] = ident.workspace_id
        if ident.week_start and "weekStart" not in config:
            config["weekStart"] = ident.week_start
        commit_account_transition(config)  # old queue stays recoverable until the new config is committed

    return _load_new_account(config, api, ident, "desktop-app", "Connected to Clockify Desktop session", "Connected to Clockify Desktop")


def cmd_clear_key(args):
    kept = None
    with _account_transition_lock():  # waits for (never overlaps) a replay; fails visibly on timeout
        config = load_config()
        try:
            _require_discard_confirmed(config, args.discard_queue, "disconnecting", AccountChangeBlocked, "clear-key")
        except DamagedQueueError:
            kept = _keep_damaged_queue()  # a stored key can always be removed; the file is not deleted
        config.pop("apiKey", None)
        config.pop("useDesktopSession", None)
        config.pop("desktopAccessToken", None)
        config.pop("desktopRefreshToken", None)
        config["authEpoch"] = uuid.uuid4().hex
        try:
            commit_account_transition(config)  # old queue stays recoverable until the new config is committed
        except Exception:
            if kept:
                _put_back_damaged_queue(kept)
            raise
    payload = unconfigured(config, note="Disconnected; the damaged queue file was kept as %s" % kept if kept else "Disconnected")
    _attach_quota_and_pending(payload, config)
    return payload


def cmd_sync_pending(args):
    config = load_config()
    api, ident, source = open_client(config)
    if not api:
        payload = unconfigured(config)
        _attach_quota_and_pending(payload, config)
        return payload
    auth_fp = _credential_fingerprint(api.credential, source)
    flush_res = flush_pending(
        config,
        api,
        ident,
        source,
        user_retry=bool(getattr(args, "user_retry", False)),
        adopt_entry_id=str(getattr(args, "adopt_entry", "") or ""),
        expected_op=str(getattr(args, "expected_op", "") or ""),
        conflict_token_arg=str(getattr(args, "conflict_token", "") or ""),
        user_sync=bool(getattr(args, "user_sync", False)),
        queue_token_arg=str(getattr(args, "queue_token", "") or ""),
    )
    if flush_res["remaining"] > 0:
        default_err = "Clockify quota still reached" if flush_res["rateLimited"] else "Failed to sync queued changes"
        return _pending_flush_incomplete_payload(
            config,
            api,
            ident,
            source,
            auth_fp,
            flush_res,
            default_err,
        )

    try:
        payload = snapshot(config, api, ident, full=False, auth_source=source)
    except ApiError as err:
        if err.code != 429:
            raise
        payload = _cached_state_with_overlay(config, ident, source, auth_fp)
        payload["rateLimited"] = True
        if getattr(err, "retry_after", 0) > 0:
            payload["retryAfterSec"] = int(err.retry_after)
    if flush_res["synced"] > 0:
        payload["note"] = "Synced %d queued change%s" % (flush_res["synced"], "" if flush_res["synced"] == 1 else "s")
    else:
        payload["note"] = "All changes synced"
    remember_host(config, api)
    return payload


def _local_state_payload(config):
    """A payload from local state only (no request): cached view if any, plus queue and quota."""
    cred, _, source = resolve_auth(config)
    if not cred:
        payload = unconfigured(config)
        _attach_quota_and_pending(payload, config)
        return payload
    fp = _credential_fingerprint(cred, source)
    payload = _payload_from_cache(config, source, fp)
    if payload is not None:
        _attach_quota_and_pending(payload, config, payload.get("workspaceId"), payload.get("userId"), fp)
        return payload
    payload = base_payload()
    _apply_prefs_to_payload(payload, config)
    payload["configured"] = True
    payload["authSource"] = source
    payload["workspaceId"] = str(config.get("workspaceId") or "")
    _attach_quota_and_pending(payload, config)
    return payload


def cmd_set_aside_queue(args):
    """The user's explicit decision on a set-aside queue, bound to the token of what was shown,
    run as a journaled, resumable operation:
    1. validate (token; for restore: that account's settings active, nothing else queued) and
       durably write the journal (action, token, count);
    2. each step is idempotent: restore moves each set-aside file back (queue first, marker copies
       last; a file already moved is skipped, a foreign file at the destination stops it); discard
       removes each set-aside file;
    3. fsync every directory touched; 4. remove the set-aside record, fsync; 5. remove the journal,
       fsync. Any failure keeps the journal: the panel shows "incomplete — Retry", and the same
       command with the journal's token resumes from where it stopped."""
    action = str(args.action or "")
    token = str(args.token or "")
    with _account_transition_lock():
        _finish_completed_records(migrate=False)  # the token shown stays valid for this decision
        op = _bound_set_aside_op()
        if op is not None and op.get("state") == "completed":
            raise ApiError("That %s already finished; only its cleanup is pending and completes automatically — "
                           "nothing was changed" % op["action"], 409)
        if op is not None:
            if token != op["token"] or action != op["action"]:
                raise ApiError("%s — nothing was changed" % SET_ASIDE_INCOMPLETE_MSG, 409)
            count = int(op.get("count") or 0)
            identity = {k: op[k] for k in ("setAsideId", "recordDigest") if op.get(k)}
        else:
            state = set_aside_state()
            if not state:
                raise ApiError("No queued changes are set aside — nothing was changed", 409)
            if not token or token != state["token"]:
                raise ApiError("The set-aside changes are not the ones shown — nothing was changed; review them again", 409)
            if action == "restore" and not state["restorable"]:
                raise ApiError(
                    "These changes can be restored only while the settings of the account they were queued for are "
                    "active and no other changes are queued — nothing was changed",
                    409,
                )
            count = state["count"]
            raw, record = _current_set_aside_record()
            if _is_instance_id(record.get("id")):
                identity = {"setAsideId": record["id"]}
            else:  # not migrated yet: a fresh id, bound to this record's exact bytes
                identity = {"setAsideId": uuid.uuid4().hex, "recordDigest": hashlib.sha256(raw or b"").hexdigest()}
            if os.path.lexists(set_aside_op_path()):
                try:
                    stale = _read_set_aside_op()
                except ApiError:
                    stale = None
                finished = isinstance(stale, dict) and stale.get("state") == "completed"  # nothing to keep
                if not _preserve_stale_journal(stale) and not finished:
                    raise PendingStoreError("Could not move aside an unfinished decision record of an earlier "
                                            "set-aside (%s) — nothing was changed" % set_aside_op_path(), 0)
            try:
                _write_private_json(set_aside_op_path(), dict({"version": 1, "action": action, "token": token, "count": count,
                                                               "reason": state["reason"], "at": utc_stamp(now_utc())}, **identity),
                                    indent=None, durable=True)
            except OSError as error:
                try:
                    set_aside_op_path().unlink()  # not durable: nothing has been moved yet
                except OSError:
                    pass
                raise PendingStoreError("Could not start: %s — nothing was changed" % (error,), 0) from error
        verb = "Restore" if action == "restore" else "Discard"
        touched = []
        for path in _queue_state_paths():  # queue first, marker copies last
            source = _set_aside_path(path)
            touched += [source, path]
            if not os.path.lexists(source):
                continue  # already moved / removed by an earlier attempt (or never set aside)
            try:
                if action == "restore":
                    if os.path.lexists(path):
                        raise OSError(17, "%s exists and was not restored from %s" % (path.name, source.name))
                    os.replace(source, path)
                else:
                    source.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                raise PendingStoreError("%s incomplete: %s (%s) — press Retry to finish" % (verb, source, error), 0) from error
        try:
            _fsync_dirs(touched)
        except OSError as error:
            # The journal is still resumable: Retry redoes the (idempotent) steps and this sync.
            raise PendingStoreError("%s incomplete: not yet durable (%s) — press Retry to finish" % (verb, error), 0) from error
        completed = dict({"version": 1, "state": "completed", "action": action, "count": count,
                          "at": utc_stamp(now_utc())}, **identity)
        try:
            _write_private_json(set_aside_op_path(), completed, indent=None, durable=True)
        except WriteNotDurable:
            pass  # visible; if a crash undoes it, the resumable journal comes back and Retry is valid
        except OSError as error:
            raise PendingStoreError("%s incomplete: could not record completion (%s) — press Retry to finish" % (verb, error), 0) from error
        # Finished. From here on nothing can fail the decision; cleanup that is not confirmed is
        # reported as such (no Retry) and finished silently by the next command.
        cleanup = ""
        try:
            set_aside_manifest_path().unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            cleanup = "cleanup of %s is pending (%s); it finishes automatically on the next action" % (set_aside_manifest_path().name, error)
        if not cleanup:
            cleanup = _retire_record(set_aside_op_path(), completed)
    payload = _local_state_payload(load_config())
    payload["note"] = ("Restored %d set-aside change%s" if action == "restore" else "Discarded %d set-aside change%s") % (
        count, "" if count == 1 else "s")
    if cleanup:
        payload["note"] += " — %s finished; %s" % (verb, cleanup)
        payload["cleanupPending"] = True
    return payload


def cmd_clear_pending(args):
    config = load_config()
    expected_queue = getattr(args, "queue_token", None)
    failure = None
    block_error = None
    marker_left = ""
    attempted = False
    with _sync_lock():
        with _state_lock():
            # --queue-token: the panel's Clear drops only the queue it showed; a changed queue is refused.
            if expected_queue is not None and str(expected_queue) and str(expected_queue) != pending_queue_token():
                raise ApiError("Queued changes changed since they were shown — nothing was cleared; review them again", 409)
            # An empty token means the panel showed no queued changes: nothing of this queue to clear.
            if expected_queue is None or str(expected_queue):
                attempted = True
                try:
                    clear_pending()
                except PendingStoreError as error:
                    failure = error
                    # Fail closed: the user asked to drop these ops; hold the queue while any remains.
                    block_error = hold_queue_after_failed_clear()
                else:
                    # Lift the hold only once the queue is confirmed gone.
                    if pending_path().exists() or load_pending():
                        failure = PendingStoreError("Could not remove the local queue file %s (it is still present)" % pending_path(), 0)
                        block_error = hold_queue_after_failed_clear()
                    else:
                        marker_left = remove_clear_block()
    cred, _, source = resolve_auth(config)
    if not cred:
        payload = unconfigured(config)
        _attach_quota_and_pending(payload, config)
    else:
        fp = _credential_fingerprint(cred, source)
        payload = _payload_from_cache(config, source, fp)
        if payload is not None:
            _attach_quota_and_pending(payload, config, payload.get("workspaceId"), payload.get("userId"), fp)
        else:
            payload = base_payload()
            _apply_prefs_to_payload(payload, config)
            payload["configured"] = True
            payload["authSource"] = source
            payload["workspaceId"] = str(config.get("workspaceId") or "")
            _attach_quota_and_pending(payload, config)
    # Acknowledge only once the queue is gone: the payload above re-read it (one snapshot).
    if failure is None and attempted and (int(payload.get("pendingCount") or 0) > 0 or pending_path().exists()):
        failure = PendingStoreError("Could not remove the local queue file %s (it is still present)" % pending_path(), 0)
        with _sync_lock():
            with _state_lock():
                block_error = hold_queue_after_failed_clear()
        _attach_quota_and_pending(payload, config, payload.get("workspaceId"), payload.get("userId"),
                                  _credential_fingerprint(cred, source) if cred else "")
    if failure is not None:
        payload["ok"] = False
        payload["clearFailed"] = True
        if block_error is None:
            payload["error"] = (
                "Could not clear queued changes: %s. They are still queued but will not be sent until you press "
                "Sync Now / Retry Sync or Clear succeeds" % (failure,)
            )
        else:
            payload["error"] = (
                "Could not clear queued changes: %s. Automatic sync could not be blocked either (%s): the queue may "
                "be sent on the next sync or action — fix the file and press Clear again" % (failure, block_error)
            )
        payload.pop("note", None)
        return payload
    if marker_left.startswith(QUEUE_NOT_DURABLE_PREFIX):
        payload["ok"] = False
        payload["error"] = (
            "Cleared the local queue, but %s; the failed-Clear hold stays in place (so nothing that reappears is "
            "sent) and is lifted automatically once the removal is confirmed" % marker_left
        )
        return payload
    if marker_left:
        payload["ok"] = False
        payload["error"] = (
            "Cleared local pending queue, but the earlier failed-Clear marker %s could not be removed; new queued "
            "changes stay held until it is removed" % marker_left
        )
        return payload
    payload["note"] = "Cleared local pending queue" if attempted else "No queued changes to clear"
    return payload


def _parse_bool_arg(val):
    if val is None:
        return None
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    raise ApiError("Expected boolean value, got: %s" % val)


def _target_hours(value, label, hi):
    if not math.isfinite(value):
        raise ApiError("%s must be a number of hours from 0 to %d" % (label, hi))
    return round(max(0.0, min(float(hi), value)), 2)


def _set_config_updates(args):
    """The settings a set-config command asks for, all validated before anything is locked or read:
    one bad value refuses the whole command. --workspace is not included (see cmd_set_config)."""
    updates = {}
    if args.project is not None:
        updates["defaultProjectId"] = str(args.project).strip()
        if not updates["defaultProjectId"]:
            updates["defaultTaskId"] = ""
    if args.task is not None:
        updates["defaultTaskId"] = str(args.task).strip()
    if args.tags is not None:
        updates["defaultTagIds"] = _parse_tag_csv(args.tags) or []
    if args.week_start is not None:
        updates["weekStart"] = str(args.week_start).strip().lower()
    if args.duration_format is not None:
        updates["durationFormat"] = str(args.duration_format).strip().lower()
    for key, value in (
        ("defaultBillable", args.billable),
        ("wrapText", args.wrap_text),
        ("groupSimilarEntries", args.group_similar),
        ("pomodoroEnabled", args.pomodoro),
        ("pomodoroAutoTimer", args.pomodoro_auto_timer),
        ("stopOnIdle", args.stop_on_idle),
        ("remindWhenIdle", args.remind_when_idle),
        ("showQuotaInFooter", args.show_quota_footer),
    ):
        if value is not None:
            updates[key] = _parse_bool_arg(value)
    for key, value, lo, hi in (
        ("panelWidth", args.panel_width, 380, 1000),
        ("panelHeight", args.panel_height, 420, 1200),
        ("timeStepMinutes", args.time_step_min, 1, 60),
        ("quickStepMinutes", args.quick_step_min, 1, 60),
        ("pomodoroWorkMin", args.pomodoro_work, 1, 180),
        ("pomodoroBreakMin", args.pomodoro_break, 1, 60),
        ("idleStopMin", args.idle_stop_min, 5, 1440),
        ("idleRemindMin", args.idle_remind_min, 5, 480),
        ("refreshRequestsPerHour", args.refresh_per_hour, 0, 60),
        ("hourlyRequestLimit", args.hourly_limit, 0, 5000),
    ):
        if value is not None:
            updates[key] = max(lo, min(hi, int(value)))
    if args.daily_target_hours is not None:
        updates["dailyTargetHours"] = _target_hours(args.daily_target_hours, "Daily target", 24)
    if args.weekly_target_hours is not None:
        updates["weeklyTargetHours"] = _target_hours(args.weekly_target_hours, "Weekly target", 168)
    return updates


def _stored_workspace(config):
    return str(config.get("workspaceId") or "").strip()


def _workspace_in_use(config):
    """The workspace the local state belongs to: the saved one, else (a key from $CLOCKIFY_API_KEY
    with nothing saved) the one the unsent queue, or without a queue the cache, was written under for
    this credential. "" if unknown."""
    if _stored_workspace(config):
        return _stored_workspace(config)
    fp = _active_auth_fingerprint(config)
    queue = _read_json_dict(pending_path())
    if _scope_pending_data(queue, auth_fingerprint=fp) and str(queue.get("workspaceId") or ""):
        return str(queue["workspaceId"])
    return str(load_cache(auth_fingerprint=fp).get("workspaceId") or "")


def _is_workspace_switch(config, ws_id):
    """The one decision whether choosing ws_id leaves the current workspace, which discards the unsent
    queue. An unknown current workspace counts as another one."""
    return ws_id != _workspace_in_use(config)


def _queue_is_stranded(ws_id, config):
    """True if the queue file holds changes that ws_id with the current credential can never send."""
    data = _read_json_dict(pending_path())
    return bool(data.get("ops")) and not _scope_pending_data(data, ws_id, auth_fingerprint=_active_auth_fingerprint(config))


def _enter_workspace(config, ws_id):
    """Point config at another workspace as a new account generation: the old workspace's default
    project, task and tags do not exist there. The caller commits it (commit_account_transition)."""
    config["workspaceId"] = ws_id
    config["defaultProjectId"] = ""
    config["defaultTaskId"] = ""
    config["defaultTagIds"] = []
    config["authEpoch"] = uuid.uuid4().hex


def _no_credential_reason(config):
    return "the Clockify Desktop session has expired" if _is_desktop_session_expired(config) else "no Clockify account is connected"


def _verify_workspace(config, ws_id):
    """Ask Clockify, with the credential of config, whether exactly ws_id is one of its workspaces;
    raises ApiError otherwise. Called without any lock, as it uses the network. Returns the account
    generation that was checked (_account_generation), to compare again under the lock, and the
    workspace's name ("" if not given)."""
    cred, header, source = resolve_auth(config)
    if not cred:
        raise ApiError("The workspace could not be checked because %s — nothing was changed" % _no_credential_reason(config))
    try:
        api = Api(cred, header, str(config.get("apiHost") or ""), auth_source=source, config=config)
        listed = api.call("GET", "/workspaces")
    except ApiError as error:
        raise ApiError("The workspace could not be checked: %s — nothing was changed" % (error,),
                       error.code, retry_after=error.retry_after) from error
    if not isinstance(listed, list):
        raise ApiError("The workspace could not be checked: unexpected answer from Clockify — nothing was changed")
    found = next((ws for ws in listed if isinstance(ws, dict) and ws.get("id") == ws_id), None)
    if found is None:
        raise ApiError("Workspace %s does not exist or this account has no access to it — nothing was changed" % ws_id[:80], 404)
    return _account_generation(config, cred, source), str(found.get("name") or "")


def _account_generation(config, cred, source):
    return _credential_fingerprint(cred, source), str(config.get("authEpoch") or ""), str(config.get("apiHost") or "")


def _require_discard_confirmed(config, token, doing, blocked, subject):
    """Refuse a change of workspace or account while pending.json holds any unsent change, whoever it
    belongs to, unless token names exactly that queue (raises blocked, given subject). A damaged file
    is refused too (DamagedQueueError): what is in it cannot be shown. config is still the old one;
    the caller holds the transition lock and commits before releasing it."""
    failed = resolve_transition_archive()  # an interrupted change may still hold the queue
    if failed:
        raise PendingStoreError("An interrupted account change could not be settled: %s — nothing was changed" % failed, 0)
    data = _read_pending_for_write()
    if not data:
        return
    ops = data.get("ops")
    if not isinstance(ops, list):
        raise DamagedQueueError(
            "The local queue file %s is damaged (not a valid queue); nothing was changed — move it aside to continue" % pending_path(), 0)
    current = pending_queue_token()
    token = str(token or "").strip()
    if not ops or (token and token == current):
        return
    one = len(ops) == 1
    raise blocked(
        "%s%d change%s not been sent to Clockify and would be deleted by %s — nothing was changed. %s, or confirm deleting %s "
        "with --discard-queue <token> (the %s of this answer)"
        % ("The unsent changes are no longer the ones you confirmed: " if token else "", len(ops), " has" if one else "s have", doing,
           ("Clear %s first (queued under another account or workspace, so not syncable here)" if _queue_is_stranded(_workspace_in_use(config), config)
            else "Sync or clear %s first") % ("it" if one else "them"),
           "it" if one else "them", blocked.TOKEN_FIELD),
        subject, len(ops), current)


def _keep_damaged_queue():
    """Give a damaged pending.json a name of its own, which nothing sends, deletes or reads again, so
    that disconnecting does not depend on it. Returns that path."""
    path = pending_path()
    kept = path.with_name("%s.damaged-%s" % (path.name, uuid.uuid4().hex[:12]))
    try:
        os.replace(path, kept)
        _fsync_dirs([path])
    except OSError as error:
        _put_back_damaged_queue(kept)
        raise PendingStoreError("Could not set aside the damaged local queue file %s (%s) — nothing was changed" % (path, error), 0) from error
    return kept


def _put_back_damaged_queue(kept):
    try:
        os.replace(kept, pending_path())
    except OSError:
        pass  # not moved, or it stays under the other name: kept either way


WORKSPACE_CHOICE_ATTEMPTS = 3


def _choose_workspace(ws_id, updates, discard_token, drop_stranded=False):
    """The one path of switch-workspace and set-config: save updates and, unless ws_id is None, make
    ws_id the workspace. Leaving the workspace in use is an account transition; it needs Clockify to
    list ws_id, and unsent changes to be confirmed by discard_token. The one in use is only written
    down, without a request. drop_stranded: a queue that ws_id cannot send makes choosing the
    workspace in use a transition too. Returns (config, switched, name of ws_id if switched); on any
    error nothing was saved."""

    def _changes_stored(config):
        return ws_id is not None and ws_id != _stored_workspace(config)

    def _leaves(config):
        return ws_id is not None and (_is_workspace_switch(config, ws_id) or (drop_stranded and _queue_is_stranded(ws_id, config)))

    try:
        config = _load_config_for_write()
        for _ in range(WORKSPACE_CHOICE_ATTEMPTS):
            # Decided first without a lock, as the check uses the network, and again inside.
            verified, name = _verify_workspace(config, ws_id) if _leaves(config) else (None, "")
            # The sync lock (waiting for a replay, which is bound to the saved workspace) is needed to
            # change that and always taken before the state lock.
            locked = drop_stranded or _changes_stored(config)
            with (_account_transition_lock() if locked else _state_lock()):
                config = _load_config_for_write()
                if _changes_stored(config) and not locked:
                    continue  # the workspace changed meanwhile: start over with both locks
                if not _leaves(config):
                    if updates or _changes_stored(config):
                        if ws_id is not None:
                            config["workspaceId"] = ws_id
                        config.update(updates)
                        save_config(config)
                    return config, False, ""
                cred, _, source = resolve_auth(config)
                if verified is None or verified != _account_generation(config, cred, source):
                    continue  # not what Clockify was asked about: start over with the account saved now
                _require_discard_confirmed(config, discard_token, "switching workspace", WorkspaceSwitchBlocked, ws_id)
                _enter_workspace(config, ws_id)
                config.update(updates)
                commit_account_transition(config)  # old queue stays recoverable until the new config is committed
                return config, True, name
    except OSError as error:
        raise ApiError("Could not save the preferences (%s) — nothing was changed" % (error,)) from error
    raise ApiError("The Clockify account changed while the workspace was checked — nothing was changed; try again", 409)


def cmd_set_config(args):
    """Save local preferences. A --workspace other than the one in use is a workspace switch
    (_choose_workspace): if that is refused, no preference is saved either. An empty one is refused,
    as by switch-workspace."""
    updates = _set_config_updates(args)
    ws_id = None if args.workspace is None else str(args.workspace).strip()
    if ws_id == "":
        raise ApiError("Workspace id cannot be empty")

    config, switching, _ = _choose_workspace(ws_id, updates, args.discard_queue)
    payload = base_payload()
    _apply_prefs_to_payload(payload, config)
    payload["note"] = "Preferences saved; workspace switched" if switching else "Preferences saved"
    payload["workspaceId"] = str(config.get("workspaceId") or "")
    cred, _, source = resolve_auth(config)
    payload["configured"] = bool(cred)
    payload["authSource"] = source
    payload["desktopSessionExpired"] = (not bool(cred)) and _is_desktop_session_expired(config)
    fp = _credential_fingerprint(cred, source) if cred else ""
    cache = load_cache(payload["workspaceId"], auth_fingerprint=fp) if fp else {}
    uid = str(cache.get("userId") or "")
    if not payload["workspaceId"] and cache.get("workspaceId"):
        payload["workspaceId"] = str(cache.get("workspaceId") or "")
    _attach_quota_and_pending(payload, config, payload["workspaceId"], uid, fp)
    return payload


class _Parser(argparse.ArgumentParser):
    """argparse, except that after a bad command line is reported as usual (usage and message on
    stderr, exit status 2) main() can still print its JSON. Subcommand parsers use the same class."""

    def error(self, message):
        try:
            super().error(message)
        except SystemExit as stop:
            raise UsageError(message, exit_status=stop.code) from None


def _add_expected_account(command):
    command.add_argument("--expected-workspace", default=None, help="for automation: skip unless this workspace ID is in use")
    command.add_argument("--expected-user", default=None, help="for automation: skip unless this user ID is connected")


def build_parser():
    parser = _Parser(description="Clockify Control CLI & Omarchy shell bridge")
    commands = parser.add_subparsers(dest="command", required=True)
    discard_help = ("token of the unsent changes that this deletes (pendingQueueToken, or workspaceSwitchToken / "
                    "accountChangeToken of the refusal); refused if they changed")

    status = commands.add_parser("status", help="current timer, totals, recent entries, and optional workspace metadata")
    status.add_argument("--full", "--projects", dest="full", action="store_true", help="include workspaces, projects, tasks, tags, clients")
    status.add_argument("--from-cache", action="store_true", help="return cached workspace metadata and recent history without network I/O")
    status.add_argument("--start-date", default="", help="optional YYYY-MM-DD start date")
    status.add_argument("--end-date", default="", help="optional YYYY-MM-DD end date")
    status.set_defaults(handler=cmd_status)

    exp = commands.add_parser("export-csv", help="export filtered time entries to CSV")
    exp.add_argument("--start-date", default="")
    exp.add_argument("--end-date", default="")
    exp.add_argument("--project", default="")
    exp.add_argument("--task", default="")
    exp.add_argument("--tag", default="")
    exp.add_argument("--billable", default="all", choices=["all", "billable", "non-billable"])
    exp.add_argument("--query", default="")
    exp.add_argument("--output", default="")
    exp.add_argument("--overwrite", action="store_true", help="overwrite an existing export file")
    exp.set_defaults(handler=cmd_export_csv)

    start = commands.add_parser("start", help="stop any running entry and start a new timer")
    start.add_argument("--description", default="")
    start.add_argument("--project", default=None)
    start.add_argument("--task", default=None)
    start.add_argument("--tags", default=None, help="comma-separated tag ids")
    start.add_argument("--start", default=None, help="optional ISO timestamp or HH:MM")
    start.add_argument("--billable", dest="billable", action="store_const", const=True, default=None)
    start.add_argument("--no-billable", dest="billable", action="store_const", const=False)
    start.add_argument("--expected-id", default="")
    start.add_argument("--only-if-idle", action="store_true",
                       help="for automation: start only if no timer is running; never stops one, never queues the start")
    _add_expected_account(start)
    start.set_defaults(handler=cmd_start)

    stop = commands.add_parser("stop", help="stop the running entry")
    stop.add_argument("--minutes-ago", type=int, default=0)
    stop.add_argument("--at", default=None, help="optional HH:MM or ISO stop time")
    stop.add_argument("--expected-id", default="")
    _add_expected_account(stop)
    stop.set_defaults(handler=cmd_stop)

    discard = commands.add_parser("discard", help="delete the currently running entry without saving")
    discard.add_argument("--expected-id", default="")
    discard.set_defaults(handler=cmd_discard)

    split = commands.add_parser("split-running", help="split the running timer at now or an earlier time")
    split.add_argument("--minutes-ago", type=int, default=0)
    split.add_argument("--at", default=None)
    split.add_argument("--expected-id", default="")
    split.set_defaults(handler=cmd_split_running)

    up_run = commands.add_parser("update-running", help="live-edit the currently running entry")
    up_run.add_argument("--description", default=None)
    up_run.add_argument("--project", default=None)
    up_run.add_argument("--task", default=None)
    up_run.add_argument("--tags", default=None)
    up_run.add_argument("--start", default=None)
    up_run.add_argument("--adjust-minutes", type=int, default=0)
    up_run.add_argument("--billable", dest="billable", action="store_const", const=True, default=None)
    up_run.add_argument("--no-billable", dest="billable", action="store_const", const=False)
    up_run.add_argument("--expected-id", default="")
    up_run.set_defaults(handler=cmd_update_running)

    manual = commands.add_parser("add-manual", help="add a completed manual time entry")
    manual.add_argument("--start", required=True)
    manual.add_argument("--end", required=True)
    manual.add_argument("--date", default="today", help="today, yesterday, or YYYY-MM-DD")
    manual.add_argument("--description", default="")
    manual.add_argument("--project", default="")
    manual.add_argument("--task", default="")
    manual.add_argument("--tags", default="")
    manual.add_argument("--billable", dest="billable", action="store_const", const=True, default=None)
    manual.add_argument("--no-billable", dest="billable", action="store_const", const=False)
    manual.set_defaults(handler=cmd_add_manual)

    cont = commands.add_parser("continue-entry", help="start a new running timer from an existing entry")
    cont.add_argument("--id", required=True)
    cont.add_argument("--expected-running-id", default="")
    cont.set_defaults(handler=cmd_continue_entry)

    dup = commands.add_parser("duplicate-entry", help="duplicate an existing time entry")
    dup.add_argument("--id", required=True)
    dup.set_defaults(handler=cmd_duplicate_entry)

    up_ent = commands.add_parser("update-entry", help="update an existing time entry")
    up_ent.add_argument("--id", required=True)
    up_ent.add_argument("--description", default=None)
    up_ent.add_argument("--project", default=None)
    up_ent.add_argument("--task", default=None)
    up_ent.add_argument("--tags", default=None)
    up_ent.add_argument("--date", default="")
    up_ent.add_argument("--start", default=None)
    up_ent.add_argument("--end", default=None)
    up_ent.add_argument("--billable", dest="billable", action="store_const", const=True, default=None)
    up_ent.add_argument("--no-billable", dest="billable", action="store_const", const=False)
    up_ent.set_defaults(handler=cmd_update_entry)

    del_ent = commands.add_parser("delete-entry", help="delete a time entry")
    del_ent.add_argument("--id", required=True)
    del_ent.set_defaults(handler=cmd_delete_entry)

    c_proj = commands.add_parser("create-project", help="create a project")
    c_proj.add_argument("--name", required=True)
    c_proj.add_argument("--client", default="")
    c_proj.add_argument("--color", default="#039BE5")
    c_proj.add_argument("--billable", dest="billable", action="store_true", default=True)
    c_proj.add_argument("--no-billable", dest="billable", action="store_false")
    c_proj.add_argument("--public", dest="public", action="store_true", default=True)
    c_proj.add_argument("--private", dest="public", action="store_false")
    c_proj.set_defaults(handler=cmd_create_project)

    a_proj = commands.add_parser("archive-project", help="archive or restore a project")
    a_proj.add_argument("--id", required=True)
    a_proj.add_argument("--archived", default="true")
    a_proj.set_defaults(handler=cmd_archive_project)

    d_proj = commands.add_parser("delete-project", help="delete a project")
    d_proj.add_argument("--id", required=True)
    d_proj.set_defaults(handler=cmd_delete_project)

    c_task = commands.add_parser("create-task", help="create a task on a project")
    c_task.add_argument("--project", required=True)
    c_task.add_argument("--name", required=True)
    c_task.set_defaults(handler=cmd_create_task)

    u_task = commands.add_parser("update-task-status", help="mark a project task ACTIVE or DONE")
    u_task.add_argument("--project", required=True)
    u_task.add_argument("--id", required=True)
    u_task.add_argument("--status", required=True, choices=["ACTIVE", "DONE"])
    u_task.set_defaults(handler=cmd_update_task_status)

    d_task = commands.add_parser("delete-task", help="delete a project task")
    d_task.add_argument("--project", required=True)
    d_task.add_argument("--id", required=True)
    d_task.set_defaults(handler=cmd_delete_task)

    c_tag = commands.add_parser("create-tag", help="create a workspace tag")
    c_tag.add_argument("--name", required=True)
    c_tag.set_defaults(handler=cmd_create_tag)

    d_tag = commands.add_parser("delete-tag", help="delete a workspace tag")
    d_tag.add_argument("--id", required=True)
    d_tag.set_defaults(handler=cmd_delete_tag)

    c_client = commands.add_parser("create-client", help="create a workspace client")
    c_client.add_argument("--name", required=True)
    c_client.set_defaults(handler=cmd_create_client)

    d_client = commands.add_parser("delete-client", help="delete a workspace client")
    d_client.add_argument("--id", required=True)
    d_client.set_defaults(handler=cmd_delete_client)

    sw_ws = commands.add_parser("switch-workspace", help="switch active workspace")
    sw_ws.add_argument("--workspace", required=True)
    sw_ws.add_argument("--discard-queue", default="", help=discard_help)
    sw_ws.set_defaults(handler=cmd_switch_workspace)

    set_key = commands.add_parser("set-key", help="read an API key from stdin and store it")
    set_key.add_argument("--discard-queue", default="", help=discard_help)
    set_key.set_defaults(handler=cmd_set_key)

    conn_desk = commands.add_parser("connect-desktop", help="explicitly opt in to read-only Clockify Desktop session")
    conn_desk.add_argument("--discard-queue", default="", help=discard_help)
    conn_desk.set_defaults(handler=cmd_connect_desktop)

    clear_key = commands.add_parser("clear-key", help="disconnect Clockify credentials")
    clear_key.add_argument("--discard-queue", default="", help=discard_help)
    clear_key.set_defaults(handler=cmd_clear_key)

    sync_pend = commands.add_parser("sync-pending", help="replay locally queued Clockify changes")
    sync_pend.add_argument(
        "--user-retry",
        action="store_true",
        help="explicit user retry: re-send creates that could not be confirmed and apply untracked legacy edits",
    )
    sync_pend.add_argument(
        "--adopt-entry",
        default="",
        help="user confirmation that this Clockify entry ID (one of the listed candidates) is the unconfirmed create",
    )
    sync_pend.add_argument(
        "--user-sync",
        action="store_true",
        help="explicit Sync Now / Retry Sync from the user: lifts a failed-Clear block on the queue",
    )
    sync_pend.add_argument("--queue-token", default="", help="token of the queue the user saw (pendingQueueToken); required to lift a failed-Clear hold")
    sync_pend.add_argument("--expected-op", default="", help="opId of the conflict the user answered (pendingConflictOpId)")
    sync_pend.add_argument("--conflict-token", default="", help="token of the conflict the user answered (pendingConflictToken)")
    sync_pend.set_defaults(handler=cmd_sync_pending)

    clr_pend = commands.add_parser("clear-pending", help="clear locally queued Clockify changes")
    clr_pend.add_argument("--queue-token", default=None, help="token of the queue the user saw (pendingQueueToken); refuse if it changed")
    clr_pend.set_defaults(handler=cmd_clear_pending)

    set_aside = commands.add_parser("set-aside-queue", help="discard or restore queued changes set aside by an interrupted account change")
    set_aside.add_argument("--action", choices=("discard", "restore"), required=True)
    set_aside.add_argument("--token", default="", help="token of the set-aside changes the user saw (setAsideToken)")
    set_aside.set_defaults(handler=cmd_set_aside_queue)

    set_cfg = commands.add_parser("set-config", help="update local preferences")
    set_cfg.add_argument("--project", default=None)
    set_cfg.add_argument("--task", default=None)
    set_cfg.add_argument("--tags", default=None)
    set_cfg.add_argument("--billable", default=None)
    set_cfg.add_argument("--workspace", default=None)
    set_cfg.add_argument("--discard-queue", default="", help=discard_help)
    set_cfg.add_argument("--week-start", default=None, choices=["monday", "sunday"])
    set_cfg.add_argument("--panel-width", type=int, default=None)
    set_cfg.add_argument("--panel-height", type=int, default=None)
    set_cfg.add_argument("--wrap-text", default=None)
    set_cfg.add_argument("--time-step-min", type=int, default=None)
    set_cfg.add_argument("--quick-step-min", type=int, default=None)
    set_cfg.add_argument("--duration-format", default=None, choices=["compact", "full", "decimal"])
    set_cfg.add_argument("--group-similar", default=None)
    set_cfg.add_argument("--pomodoro", default=None)
    set_cfg.add_argument("--pomodoro-auto-timer", default=None)
    set_cfg.add_argument("--pomodoro-work", type=int, default=None)
    set_cfg.add_argument("--pomodoro-break", type=int, default=None)
    set_cfg.add_argument("--daily-target-hours", type=float, default=None)
    set_cfg.add_argument("--weekly-target-hours", type=float, default=None)
    set_cfg.add_argument("--stop-on-idle", default=None)
    set_cfg.add_argument("--idle-stop-min", type=int, default=None)
    set_cfg.add_argument("--remind-when-idle", default=None)
    set_cfg.add_argument("--idle-remind-min", type=int, default=None)
    set_cfg.add_argument("--refresh-per-hour", type=int, default=None)
    set_cfg.add_argument("--hourly-limit", type=int, default=None)
    set_cfg.add_argument("--show-quota-footer", default=None)
    set_cfg.set_defaults(handler=cmd_set_config)

    return parser


def _state_file_paths():
    paths = [config_path(), cache_path(), quota_path(), confirmed_ids_path(), transition_manifest_path(),
             set_aside_manifest_path(), set_aside_op_path()]
    for path in _queue_state_paths():
        paths += [path, _archive_path(path), _set_aside_path(path)]
    return paths


def _preflight_state_files(queue_only=False):
    """Before every command: each state file that exists must be a regular file within its size cap
    (checked with a non-blocking, non-following open and fstat; nothing is read). A refused file is
    reported by name and left as it is; it is never treated as missing. queue_only (the set-aside
    decision) skips the disposable cache and quota files so that decision is never blocked by them."""
    disposable = {cache_path(), quota_path()}
    for path in _state_file_paths():
        if queue_only and path in disposable:
            continue
        _check_state_file(path)


def _error_payload(message):
    """An ok:false payload with the saved preferences, connection, quota and queue as they are now, so
    a failed command never looks like a disconnected account. Never raises, as any of these may be
    what failed: a part that cannot be determined is left out, so the panel keeps what it shows."""
    payload = base_payload()
    payload["ok"] = False
    payload["error"] = message

    def _leave_out(*prefixes):
        for key in [k for k in payload if k.startswith(prefixes)]:
            del payload[key]

    config, fp = {}, ""
    try:
        config = load_config()
        _apply_prefs_to_payload(payload, config)
    except Exception:
        pass  # the panel takes no preferences from a failed command
    try:
        cred, _, source = resolve_auth(config)
        fp = _credential_fingerprint(cred, source) if cred else ""
        payload["configured"] = bool(cred)
        payload["authSource"] = source
        payload["desktopSessionExpired"] = not cred and _is_desktop_session_expired(config)
    except Exception:
        _leave_out("configured", "authSource", "desktopSessionExpired")
    try:
        # Only the cache of the saved workspace: one left by another workspace says nothing about it.
        cache = load_cache(_stored_workspace(config), auth_fingerprint=fp) if fp else {}
        _attach_quota_and_pending(payload, config, cache.get("workspaceId") or config.get("workspaceId") or "", cache.get("userId") or "", fp)
    except Exception:
        _leave_out("quota", "pending")
    return payload


def main(argv):
    del _CLEANUP_NOTES[:]  # notes belong to this command only
    status = 0
    try:
        args = build_parser().parse_args(argv)
        sweep_orphan_temp_files()
        _preflight_state_files(queue_only=args.handler is cmd_set_aside_queue)
        if any(os.path.lexists(p) for p in [set_aside_op_path()] + list(clear_block_paths())) or _set_aside_record_unsettled():
            with _account_transition_lock():
                _finish_completed_records(migrate=args.handler is not cmd_set_aside_queue)
        if args.handler is not cmd_set_aside_queue:
            # The decision on an earlier set-aside queue must stay possible even while a later
            # interrupted change waits for it ("discard or restore them first").
            recover_interrupted_transition()
        payload = args.handler(args)
    except ApiError as error:
        payload = _error_payload(str(error))
        payload.update(error.fields)
        if isinstance(error, UsageError):
            status = error.exit_status
        if error.code is not None:
            payload["httpStatus"] = int(error.code)
        if error.code == 429:
            payload["rateLimited"] = True
            if getattr(error, "retry_after", 0) > 0:
                payload["retryAfterSec"] = int(error.retry_after)
    except Exception as error:
        payload = _error_payload("Clockify helper failed: %s" % (error,))
    if isinstance(payload, dict):
        try:
            _attach_set_aside(payload)
        except Exception:
            pass
        if _CLEANUP_NOTES:
            notes = "; ".join(dict.fromkeys(_CLEANUP_NOTES))
            payload["cleanupNote"] = notes
            payload["note"] = ("%s — %s" % (payload["note"], notes)) if payload.get("note") else notes
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
