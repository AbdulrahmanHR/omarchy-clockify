#!/usr/bin/env python3
"""Bounded clipboard read for the Clockify panel's text fields.

Qt's native paste reads the whole clipboard synchronously on the shell's GUI
thread, so a huge or slow clipboard source could stall the desktop shell. The
panel's fields never use it: they run this helper as a separate process and
insert what it prints. The read has a hard byte cap and a hard deadline; the
paste command (wl-paste) runs in its own process group and is killed on
either limit, and nothing is inserted unless the whole text arrived in time.

Prints one JSON object on stdout and always exits 0:
  {"ok": true, "text": "..."}
  {"ok": false, "reason": "too_large" | "timeout" | "not_text" | "empty" | "unavailable"}
"""

import argparse
import json
import os
import re
import select
import signal
import subprocess
import sys
import time

DEFAULT_MAX_BYTES = 16 * 1024
HARD_MAX_BYTES = 64 * 1024
DEFAULT_TIMEOUT_SEC = 2.0
HARD_MAX_TIMEOUT_SEC = 5.0
READ_CHUNK = 64 * 1024

# Single-line fields: line breaks and tabs become one space each, every other
# control character is dropped.
_BREAKS = re.compile("\r\n|[\r\n\t\v\f\x85\u2028\u2029]")
_CONTROLS = re.compile("[\x00-\x1f\x7f-\x9f]")


def paste_command(primary=False):
    cmd = ["wl-paste", "--no-newline", "--type", "text"]
    if primary:
        cmd.insert(1, "--primary")
    return cmd


def normalize(text):
    text = text.lstrip("\ufeff").strip("\r\n")
    text = _BREAKS.sub(" ", text)
    return _CONTROLS.sub("", text)


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.stdout.close()
    except OSError:
        pass


def read_clipboard(max_bytes=DEFAULT_MAX_BYTES, timeout=DEFAULT_TIMEOUT_SEC, primary=False, command=None):
    """Read at most max_bytes of clipboard text within timeout seconds."""
    max_bytes = max(1, min(int(max_bytes), HARD_MAX_BYTES))
    timeout = max(0.05, min(float(timeout), HARD_MAX_TIMEOUT_SEC))
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(
            command or paste_command(primary),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        return {"ok": False, "reason": "unavailable"}

    fd = proc.stdout.fileno()
    chunks = []
    total = 0
    reason = None
    returncode = None
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = "timeout"
                break
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                reason = "timeout"
                break
            # Never read past the cap: one byte over is enough to refuse.
            chunk = os.read(fd, min(READ_CHUNK, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                reason = "too_large"
                break
        if reason is None:
            try:
                returncode = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                reason = "timeout"
    finally:
        _kill(proc)

    if reason is not None:
        return {"ok": False, "reason": reason}
    data = b"".join(chunks)
    if returncode != 0:
        # wl-paste exits 1 for "nothing is copied" / "no text type offered".
        return {"ok": False, "reason": "empty" if not data else "unavailable"}
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return {"ok": False, "reason": "not_text"}
    text = normalize(text)
    if text == "":
        return {"ok": False, "reason": "empty"}
    return {"ok": True, "text": text}


def main(argv):
    parser = argparse.ArgumentParser(description="bounded clipboard text read")
    parser.add_argument("--primary", action="store_true", help="read the primary selection (middle-click paste)")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC)
    args = parser.parse_args(argv)
    result = read_clipboard(args.max_bytes, args.timeout, args.primary)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
