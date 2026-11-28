"""A short in-memory trace of what the phone and the server did.

It exists to track down a white screen that only shows on an iPhone. The
events and requests are not stored on disk: a restart or deploy clears them,
and `started_at` says when that last happened, which is itself a clue. The one
exception is the trace below: a few lines written to the data volume as the
server works, so that a crash which wipes everything else still says what it
was doing.
"""
from __future__ import annotations

import os
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

from app.config import database_path

MAX_EVENTS = 1500
MAX_REQUESTS = 400
MAX_BODY_BYTES = 64_000
MAX_BATCH = 100
MAX_PAGE_FETCHES = 100
TRACE_MAX_BYTES = 30_000
TRACE_KEEP_LINES = 100

# Paths that would only add noise to the request trace.
QUIET_PATHS = {"/health", "/diag", "/diagnostics", "/sw.js", "/manifest.webmanifest", "/favicon.ico"}

_started = datetime.now(UTC)
_events: deque[dict] = deque()
_seen: set[tuple[str, int]] = set()
_requests: deque[dict] = deque(maxlen=MAX_REQUESTS)
_page_fetches: deque[dict] = deque(maxlen=MAX_PAGE_FETCHES)
_in_flight = 0


def reset() -> None:
    global _in_flight
    _events.clear()
    _seen.clear()
    _requests.clear()
    _page_fetches.clear()
    _in_flight = 0


def _text(value: object, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _clean(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    return {
        "s": _number(raw.get("s")),
        "t": _number(raw.get("t")),
        "e": _text(raw.get("e"), 40),
        "p": _text(raw.get("p"), 80),
        "d": _text(raw.get("d"), 200),
        "n": _text(raw.get("n"), 12),
        "l": _text(raw.get("l"), 12),
    }


def record_events(batch: list) -> None:
    """Keep what the phone reports, skipping junk and anything already seen."""
    for raw in batch[:MAX_BATCH]:
        event = _clean(raw)
        if event is None:
            continue
        key = (event["l"], event["s"])
        if key in _seen:
            continue
        _seen.add(key)
        _events.append(event)
        while len(_events) > MAX_EVENTS:
            old = _events.popleft()
            _seen.discard((old["l"], old["s"]))


def note(event: str, detail: str) -> None:
    """Something the server itself did or failed to do, shown with the phone's
    events."""
    moment = int(datetime.now(UTC).timestamp() * 1000)
    _events.append(
        {
            "s": moment,
            "t": moment,
            "e": _text(event, 40),
            "p": "",
            "d": _text(detail, 200),
            "n": "server",
            "l": "server",
        }
    )
    while len(_events) > MAX_EVENTS:
        _events.popleft()


def _trace_file() -> Path:
    return database_path().parent / "trace.log"


def trace(step: str, detail: str = "") -> None:
    """Write one line to disk now, before whatever comes next, so it is still
    there if the machine kills the server straight after. Never raises."""
    try:
        path = _trace_file()
        line = f"{datetime.now(UTC).strftime('%d %H:%M:%S')} {_rss_mb()}MB {step} {detail}".rstrip()
        if path.exists() and path.stat().st_size > TRACE_MAX_BYTES:
            kept = path.read_text(errors="replace").splitlines()[-TRACE_KEEP_LINES // 2 :]
            path.write_text("\n".join(kept) + "\n")
        with open(path, "a") as handle:
            handle.write(line[:300] + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        pass


def trace_lines() -> list[str]:
    try:
        lines = _trace_file().read_text(errors="replace").splitlines()
    except OSError:
        return []
    return lines[-TRACE_KEEP_LINES:]


def _rss_mb() -> int:
    kilobytes = _proc_number("/proc/self/status", "VmRSS")
    return round(kilobytes / 1024) if kilobytes is not None else -1


def request_started() -> tuple[float, int]:
    """Note a request arriving; returns what `request_finished` needs."""
    global _in_flight
    busy = _in_flight
    _in_flight += 1
    return time.monotonic(), busy


def request_finished(method: str, path: str, status: int, started: tuple[float, int]) -> None:
    global _in_flight
    _in_flight = max(0, _in_flight - 1)
    began, busy = started
    _requests.append(
        {
            "at": datetime.now(UTC).strftime("%H:%M:%S"),
            "method": method,
            "path": path[:80],
            "status": status,
            "ms": int((time.monotonic() - began) * 1000),
            "busy": busy,
        }
    )


def record_page_fetch(url: str, outcome: str) -> None:
    """Note what became of fetching a feed post's own page, because a sync
    that fetches none must say why: the sync itself never fails over it."""
    _page_fetches.append(
        {
            "at": datetime.now(UTC).strftime("%H:%M:%S"),
            "url": _text(url, 120),
            "outcome": _text(outcome, 200),
        }
    )


def _proc_number(path: str, key: str) -> int | None:
    """One number from a /proc file ("Key:   123 kB" or "key 123"), else None."""
    try:
        with open(path) as handle:
            for line in handle:
                if line.startswith(key):
                    return int(line.replace(":", " ").split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def system() -> dict:
    """How big the server is and whether the machine ever killed it for memory."""

    def mb(kilobytes: int | None) -> int:
        return round(kilobytes / 1024) if kilobytes is not None else -1

    try:
        with open("/proc/uptime") as handle:
            machine_up = int(float(handle.read().split()[0]))
    except (OSError, ValueError, IndexError):
        machine_up = -1
    oom = _proc_number("/proc/vmstat", "oom_kill")
    return {
        "rss_mb": max(mb(_proc_number("/proc/self/status", "VmRSS")), 1),
        "peak_rss_mb": max(mb(_proc_number("/proc/self/status", "VmHWM")), 1),
        "available_mb": mb(_proc_number("/proc/meminfo", "MemAvailable")),
        "total_mb": mb(_proc_number("/proc/meminfo", "MemTotal")),
        "machine_up_s": machine_up,
        "oom_kills": oom if oom is not None else -1,
    }


def snapshot() -> dict:
    now = datetime.now(UTC)
    return {
        "system": system(),
        "started_at": _started.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "uptime_s": int((now - _started).total_seconds()),
        "events": list(_events),
        "requests": list(_requests),
        "page_fetches": list(_page_fetches),
        "trace": trace_lines(),
    }
