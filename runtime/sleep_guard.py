"""
Worker-independent sleep-guard manager for local AI on macOS laptops.

``caffeinate`` state cannot live in a Celery worker — prefork workers execute
``call_llm`` in *whatever* process is free, so a per-process reference count
(PID / refcount in module globals) is scattered and unreliable.  Instead the
guard is owned by a single manager that runs on the 60-second recovery
scheduler:

* :func:`manage_sleep_guard` reconciles the *desired* state once per minute:
  keep a single ``caffeinate -i`` running while local models have been used
  within the ``sleep_guard_release_delay_minutes`` grace window **and** power
  conditions allow it (AC, or battery >= ``min_battery_pct_for_caffeinate``).
  ``-i`` blocks *idle* sleep only: lid close and manual Sleep still work.
* The guard process is tracked by a pidfile (``~/.agentone/var/run/sleep_guard.pid``),
  and its pin is validated via ``ps`` so a recycled PID is never killed.
* A spawn is only recorded as successful once ``caffeinate`` survived a short
  settle window **and** ``pmset -g assertions`` shows an assertion owned by
  that PID.  macOS can refuse assertions (e.g. ``kIOReturnInternalError``), in
  which case ``caffeinate`` exits immediately — a bare ``Popen()`` success is
  not enough.  The outcome is written to a status sidecar next to the pidfile
  so the UI process can show the failure even though the attempt ran in a
  Celery worker.

The low-battery *pause* gate (parking local calls) is independent and lives
in ``runtime.power`` / ``call_llm``; this module only decides keep-awake.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from runtime.power import caffeinate_allowed
from runtime.settings.settings import (
    get_prevent_sleep_when_local_ai,
    get_sleep_guard_release_delay_minutes,
)

def _pid_file() -> Path:
    """Return the pidfile path (new ``var/run``, legacy home fallback)."""
    from runtime.paths import legacy_pid_file, run_base

    new = run_base() / "sleep_guard.pid"
    legacy = legacy_pid_file()
    if new.exists() or not legacy.exists():
        return new
    return legacy


#: Where the running ``caffeinate`` process id is persisted so any worker —
#: or the UI process — can find and stop it.
PID_FILE = _pid_file()

#: Serializes spawn/kill/read within a single process; pidfile writes are
#: atomic enough for the (already serialized) 60s recovery cadence.
_LOCK = threading.Lock()

#: Let ``caffeinate`` settle before deciding the spawn worked.  macOS fails
#: assertion creation synchronously, so this only needs to cover process
#: startup, not a long wait.
_SPAWN_SETTLE_SECONDS = 0.75
_SPAWN_POLL_INTERVAL = 0.02

#: Diagnostic from the most recent spawn attempt in *this* process.  A dict
#: keeps it mutable without a module-level ``global``; the durable copy for
#: other processes is the status sidecar (see below).
_LAST_SPAWN = {"error": ""}


def desired_state(recent_activity: bool) -> tuple[bool, str]:
    """Whether the sleep guard *should* be running right now.

    ``recent_activity`` is decided by the caller (a DB query here,
    a mock in tests) so this stays pure and testable.
    """
    if sys.platform != "darwin":
        return False, "not macOS"
    if not get_prevent_sleep_when_local_ai():
        return False, "preference disabled"
    if not caffeinate_allowed():
        return False, "battery too low"
    if not recent_activity:
        return False, "no recent local activity"
    return True, "local activity in grace window"


def has_recent_local_activity(minutes: int | None = None) -> bool:
    """Whether a local model produced a Response within the grace window.

    Uses ``sleep_guard_release_delay_minutes`` when *minutes* is omitted.  A
    window of 0 disables the guard entirely (release immediately).
    """
    from datetime import timedelta

    from django.utils import timezone

    window = minutes if minutes is not None else get_sleep_guard_release_delay_minutes()
    if window <= 0:
        return False
    from server.models.queries.response import Response

    threshold = timezone.now() - timedelta(minutes=window)
    return Response.objects.filter(
        created_at__gte=threshold,
    ).filter(
        aimodel__is_cloud=False,
    ).exists()


# ---------------------------------------------------------------------------
# Pidfile / process helpers
# ---------------------------------------------------------------------------


def _read_pid() -> int | None:
    try:
        return int(PID_FILE.read_text().strip())
    except Exception:
        return None


def _write_pid(pid: int) -> None:
    try:
        PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        PID_FILE.write_text(str(pid))
    except Exception:
        pass


def _clear_pid() -> None:
    try:
        PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _status_file() -> Path:
    """Status sidecar next to the pidfile (follows a patched PID_FILE in tests)."""
    return PID_FILE.with_suffix(".status")


def _write_status(state: str, detail: str = "") -> None:
    """Persist the last reconciliation outcome for the UI process."""
    try:
        path = _status_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"state": state, "detail": detail, "at": time.time()}))
    except Exception:
        pass


def last_guard_error() -> str:
    """Last spawn failure recorded by any process, for UI display.

    Empty unless the most recent reconciliation actually failed to start the
    guard, so a healthy or disabled guard never shows a stale error.
    """
    try:
        payload = json.loads(_status_file().read_text())
    except Exception:
        return ""
    if payload.get("state") != "start_failed":
        return ""
    return str(payload.get("detail") or "caffeinate spawn failed")


def _holds_sleep_assertion(pid: int) -> bool:
    """Whether ``pmset`` lists a power assertion owned by ``pid``.

    A live ``caffeinate`` is not proof on its own: it can stay alive while
    macOS declines the assertion.  If ``pmset`` cannot be queried at all we
    fall back to the process-liveness check instead of reporting a false
    failure.
    """
    pattern = re.compile(rf"\bpid\s+{pid}\s*\(caffeinate\)", re.IGNORECASE)
    for attempt in range(2):
        try:
            proc = subprocess.run(
                ["pmset", "-g", "assertions"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            return True
        output = (proc.stdout or "").strip()
        if proc.returncode != 0 or not output:
            return True
        if pattern.search(output):
            return True
        if attempt == 0:
            time.sleep(0.2)
    return False


def _is_caffeinate_process(pid: int) -> bool:
    """True only if the given pid is a live ``caffeinate`` process."""
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False
    return "caffeinate" in (proc.stdout or "").strip()


def guard_is_active() -> bool:
    """Whether a managed ``caffeinate`` is currently running."""
    pid = _read_pid()
    if pid is None:
        return False
    return _is_caffeinate_process(pid)


def _spawn_caffeinate() -> bool:
    """Start ``caffeinate -i`` and verify it actually holds an assertion."""
    _LAST_SPAWN["error"] = ""

    binary = shutil.which("caffeinate")
    if not binary:
        _LAST_SPAWN["error"] = "caffeinate binary not found on PATH"
        return False
    try:
        proc = subprocess.Popen(
            [binary, "-i"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except Exception as e:
        _LAST_SPAWN["error"] = f"could not start caffeinate: {e}"
        return False

    deadline = time.monotonic() + _SPAWN_SETTLE_SECONDS
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(_SPAWN_POLL_INTERVAL)

    if proc.poll() is not None:
        try:
            _, stderr = proc.communicate(timeout=1)
        except Exception:
            stderr = ""
        _LAST_SPAWN["error"] = (
            (stderr or "").strip() or f"caffeinate exited with status {proc.returncode}"
        )
        return False

    if not _holds_sleep_assertion(proc.pid):
        _LAST_SPAWN["error"] = "caffeinate is running but macOS registered no sleep assertion"
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            pass
        return False

    _write_pid(proc.pid)
    return True


def _stop_caffeinate() -> bool:
    pid = _read_pid()
    if pid is None:
        return False
    if _is_caffeinate_process(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    _clear_pid()
    return True


# ---------------------------------------------------------------------------
# Public reconciliation API
# ---------------------------------------------------------------------------


def manage_sleep_guard() -> dict:
    """Reconcile the guard with recent activity + power state. Call on the 60s
    recovery pass (and at startup). Returns a status dict for logging/tests.
    """
    with _LOCK:
        _LAST_SPAWN["error"] = ""
        has_recent = has_recent_local_activity()
        on, reason = desired_state(has_recent)
        active = guard_is_active()
        detail = ""

        if on and not active:
            started = _spawn_caffeinate()
            if started:
                state = "started"
            else:
                state = "start_failed"
                detail = _LAST_SPAWN["error"] or "caffeinate spawn failed"
                _clear_pid()  # never leave a dead PID behind for the next tick
        elif (not on) and active:
            _stop_caffeinate()
            state = "stopped"
        elif on and active:
            state = "running"
        else:
            state = "off"

        _write_status(state, detail)
        return {
            "state": state,
            "reason": reason,
            "active": on,
            "pid": _read_pid(),
            "detail": detail,
        }
