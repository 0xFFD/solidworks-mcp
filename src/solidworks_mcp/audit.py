"""Tamper-evident audit trail.

Every tool call is appended to a JSON Lines file. Each record carries the SHA-256 hash of the previous
record, so editing or reordering lines, or deleting one that others follow, breaks the chain, which
`solidworks-mcp verify-audit` detects. This gives a traceable record of what an AI agent did to which document and when.

The chain alone cannot show that records were cut off its end, or that the whole log was written anew: what is left
is a valid chain. For that, note the last record's number and hash (its head: verify-audit prints it, and each
release manifest holds it) somewhere else, and give it to a later check.

Several servers can write to one log (each MCP client starts its own, and they share the default workspace):
a lock file beside the log makes them take turns, and every record is chained to the last one in the file,
whichever server wrote it.
"""

from __future__ import annotations

import contextlib
import getpass
import hashlib
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GENESIS = "0" * 64
LOCK_TIMEOUT = 15.0  # seconds to wait for another server that is writing


def _canonical(record: dict) -> str:
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _digest(prev: str, record: dict) -> str:
    return hashlib.sha256((prev + _canonical(record)).encode("utf-8", "surrogatepass")).hexdigest()


@contextlib.contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    """Hold the lock file of a log, against other processes. The system drops the lock if this process dies."""
    lock = path.with_name(path.name + ".lock")
    with open(lock, "a+b") as f:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                _lock_byte(f)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"another process has held {lock} for {LOCK_TIMEOUT:.0f} s") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            _unlock_byte(f)


try:
    import msvcrt

    def _lock_byte(f: Any) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock_byte(f: Any) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)

except ImportError:  # the server needs Windows, but the log can be written and verified anywhere
    import fcntl

    def _lock_byte(f: Any) -> None:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_byte(f: Any) -> None:
        fcntl.flock(f, fcntl.LOCK_UN)


def _lines_from_the_end(path: Path, block: int = 1 << 16) -> Iterator[bytes]:
    """The non-empty lines of a file, last first, without reading a long log from the start."""
    with open(path, "rb") as f:
        pos = f.seek(0, os.SEEK_END)
        rest = b""
        while pos > 0:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            parts = (f.read(step) + rest).split(b"\n")
            rest = parts[0]
            yield from (p for p in reversed(parts[1:]) if p.strip())
        if rest.strip():
            yield rest


class AuditLog:
    def __init__(self, path: Path | None):
        self.path = path
        self._lock = threading.Lock()
        self._prev = GENESIS
        self._seq = 0
        self._size = -1  # size of the log after our last record; a different size means another server has written
        self._user = _user()
        self._host = socket.gethostname()

    def _tail(self) -> None:
        """Load the hash and sequence number of the last whole record. A line cut short by an interrupted write is
        left as it is (verify reports it) and the chain goes on from the record before it."""
        self._prev, self._seq = GENESIS, 0
        if self.path is None or not self.path.exists():
            return
        for line in _lines_from_the_end(self.path):
            try:
                rec = json.loads(line)
                self._prev, self._seq = str(rec["hash"]), int(rec["seq"])
                return
            except (ValueError, KeyError, TypeError):
                continue

    def head(self) -> dict | None:
        """Number, time and hash of the last record: noted elsewhere, it pins down everything recorded up to it."""
        if self.path is None or not self.path.exists():
            return None
        with self._lock, _exclusive(self.path):
            for line in _lines_from_the_end(self.path):
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    rec = json.loads(line)
                    return {"seq": int(rec["seq"]), "time": str(rec["time"]), "hash": str(rec["hash"])}
        return None

    def check(self) -> None:
        """Raise OSError when the log cannot be written, so that a call which could not be recorded is not made."""
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "ab"):
            pass

    def record(self, tool: str, args: dict, ok: bool, result: Any = None, error: str | None = None, document: str | None = None,
               document_after: str | None = None, note: str | None = None) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, _exclusive(self.path):
            size = self.path.stat().st_size if self.path.exists() else 0
            if size != self._size:
                self._tail()
            rec = {
                "seq": self._seq + 1,
                "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "user": self._user,
                "host": self._host,
                "pid": os.getpid(),
                "tool": tool,
                "args": args,
                "document": document,
                "ok": ok,
            }
            if document_after != document:  # the call opened, closed, saved under a new name or switched to another document
                rec["document_after"] = document_after
            if error:
                rec["error"] = error[:2000]
            if note:
                rec["note"] = note
            if result is not None:
                rec["result"] = _summary(result)
            rec["prev"] = self._prev
            rec = json.loads(json.dumps(rec, default=str))  # hash what a reader of the file gets back (keys as text, tuples as lists)
            rec["hash"] = _digest(self._prev, rec)
            data = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8", "surrogatepass")
            with open(self.path, "a+b") as f:
                if size:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":  # an interrupted write left half a line: do not add to it
                        data = b"\n" + data
                f.write(data)
            self._prev, self._seq, self._size = rec["hash"], rec["seq"], size + len(data)


def _summary(result: Any) -> Any:
    """Keep audit records small: the result text up to 1000 characters."""
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    return text if len(text) <= 1000 else text[:997] + "..."


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USERNAME", "unknown")


def verify(path: Path, expect: tuple[int, str] | None = None, heads: dict[str, dict] | None = None) -> tuple[bool, int, str]:
    """Check the hash chain. Returns (ok, records checked, message).

    `expect` is the number and hash (or its first characters) of a record noted earlier, which must still be there:
    without it, records cut off the end and a log written anew go unnoticed. `heads` are such records as release
    manifests hold them, by the name of the release."""
    if not path.exists():
        return False, 0, f"{path} does not exist"
    prev, n, last, broken = GENESIS, 0, {}, []
    met = expect is None
    noted, seen = {head.get("hash") for head in (heads or {}).values()}, set()
    with open(path, "rb") as f:
        for lineno, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line.decode("utf-8", "surrogatepass"))
            except ValueError:
                broken.append(lineno)  # harmless if the next record follows the last whole one: then this was never recorded
                continue
            if not isinstance(rec, dict):
                return False, n, f"line {lineno}: not an audit record"
            stored = rec.pop("hash", None)
            if rec.get("prev") != prev:
                return False, n, f"line {lineno}: chain broken (record {rec.get('seq')} does not follow the previous record)"
            if _digest(prev, rec) != stored:
                return False, n, f"line {lineno}: record {rec.get('seq')} was modified"
            if expect and rec.get("seq") == expect[0]:
                if not stored.startswith(expect[1].strip().lower()):
                    return False, n, f"record {expect[0]} is not the one noted: its hash is {stored} (the log was written anew)"
                met = True
            if stored in noted:
                seen.add(stored)
            prev, n, last, end = stored, n + 1, rec, lineno
    if broken and broken[-1] > (end if n else 0):
        return False, n, f"line {broken[-1]}: not valid JSON (an edited line, or a write that was interrupted)"
    if not met:
        return False, n, f"record {expect[0]} is missing: the log ends at record {last.get('seq', 0)} (records were cut off the end)"
    if lost := {name: head for name, head in (heads or {}).items() if head.get("hash") not in seen}:
        named = ", ".join(f"{name} (record {head.get('seq')} of {head.get('time')})" for name, head in lost.items())
        return False, n, (f"the chain is intact and ends at record {last.get('seq', 0)}, but the record noted in the manifest of {named} is "
                          "not in this log: records were cut off, or the log was written or started anew")
    msg = f"{n} records, chain intact"
    if n:
        msg += f"; last record {last.get('seq')} at {last.get('time')}, hash {prev}"
    if broken:
        msg += f". Line {', '.join(map(str, broken))} holds no record: an interrupted write, after which the chain goes on"
    return True, n, msg
