"""Database backend helpers shared by settings and the setup wizard."""

from __future__ import annotations

import os


def sqlite_options() -> dict:
    """Return connection options that keep SQLite usable under concurrency.

    The server runs several processes that write concurrently (Daphne, the
    Celery prefork pool, beat, the browser daemon), while SQLite allows only one
    writer at a time.  The stock Django configuration fails under that load:

    * A ``DEFERRED`` transaction that reads first and writes later must upgrade
      its lock.  SQLite deliberately does *not* run the busy handler for that
      upgrade (it avoids deadlock), so the write fails immediately with
      ``OperationalError: database is locked`` even though ``timeout`` is set.
      ``transaction_mode = IMMEDIATE`` takes the write lock up front instead, so
      competing writers wait their turn.
    * WAL lets readers proceed while a writer holds the write lock.  The mode is
      persisted in the database file, so setting it per connection is cheap.
    * The default busy timeout is 5s; a scheduler tick plus several workers can
      hold the writer longer than that, so wait longer before giving up.

    ``transaction_mode``/``init_command`` require Django 5.1+.  Override the
    timeout with ``AGENTONE_SQLITE_TIMEOUT`` (seconds).
    """
    options = {"timeout": int(os.environ.get("AGENTONE_SQLITE_TIMEOUT", "30"))}
    import django  # pylint: disable=import-outside-toplevel

    if django.VERSION >= (5, 1):
        options["transaction_mode"] = "IMMEDIATE"
        options["init_command"] = (
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"
        )
    return options


def apply_connection_defaults(databases: dict) -> None:
    """Pin connection lifetime/health for ASGI thread reuse.

    Daphne (Channels/ASGI) reuses sync threads through ``sync_to_async`` and
    htmx swaps/cancellations routinely abandon a request mid-flight. With a
    long ``CONN_MAX_AGE`` an abandoned thread keeps its connection open
    indefinitely (observed 2026-12-16: 57 leaked ``Sleep`` connections, then
    MariaDB error 1040 "Too many connections" at the default 151 cap).
    ``CONN_MAX_AGE=0`` makes the ``close_old_connections()`` calls in the
    webui middleware / Celery task signals close the connection at the end of
    every unit of work in that thread, so a cancelled request cannot strand
    one; the reconnect cost is a local socket connect. Health checks cover
    the remaining long-lived threads (Celery prefork children, the browser
    daemon) whose connections may outlive the server-side ``wait_timeout``.
    Explicit values in ``settings_local.py`` still win (``setdefault``).

    MySQL connections additionally get a 600 s *session* idle timeout via
    ``init_command`` so a connection stranded in a pooled ASGI thread is
    reaped by the server instead of the 8 h MariaDB default. Session-scoped
    on purpose: the global ``wait_timeout`` also governs other apps sharing
    this MariaDB server. (It was 120 s until 2026-12-16 later that day: with
    the bounded shared ASGI pool in ``config/asgi.py`` capping connections
    per process, 120 s mostly bought stale-connection ``2006`` errors on
    pooled-thread reuse; 600 s matches the server global.)
    """
    for config in databases.values():
        config.setdefault("CONN_MAX_AGE", 0)
        config.setdefault("CONN_HEALTH_CHECKS", True)
        if str(config.get("ENGINE", "")).endswith("mysql"):
            options = config.setdefault("OPTIONS", {})
            init_command = str(options.get("init_command", "") or "")
            if "wait_timeout" not in init_command and ";" not in init_command:
                # Single multi-variable SET (multi-statements are rejected
                # without CLIENT_MULTI_STATEMENTS).
                suffix = "wait_timeout=600, interactive_timeout=600"
                if init_command.strip():
                    options["init_command"] = f"{init_command.strip()}, {suffix}"
                else:
                    options["init_command"] = f"SET SESSION {suffix}"


def close_request_connections() -> None:
    """Close this thread's connections that are safe to drop after a request.

    Like ``django.db.close_old_connections`` (with ``CONN_MAX_AGE=0`` that
    means: every connection), but never touches a connection inside an
    atomic block. Production requests have exited any ``transaction.atomic``
    by the time this runs; pytest-django's per-test transaction (and any
    other outer transaction spanning requests) must survive the request
    boundary. Leftover atomic-block connections are still reaped by the
    server-side ``wait_timeout``.
    """
    from django.db import connections  # pylint: disable=import-outside-toplevel

    for conn in connections.all(initialized_only=True):
        if conn.in_atomic_block:
            continue
        # Best-effort only: this runs in a middleware ``finally``, so it must
        # never raise into an otherwise-valid response. A dead connection
        # makes the autocommit probe inside close_if_unusable_or_obsolete()
        # raise OperationalError (and Django's SimpleTestCase blocks DB
        # access outright) — drop the socket directly in that case.
        try:
            conn.close_if_unusable_or_obsolete()
        except Exception:  # pylint: disable=broad-except
            try:
                conn.close()
            except Exception:  # pylint: disable=broad-except
                pass


def apply_sqlite_defaults(databases: dict) -> None:
    """Merge the SQLite tuning into a ``DATABASES`` mapping in place.

    ``settings_local.py`` files generated by older versions (and hand-written
    configs) often only set ``ENGINE``/``NAME``.  Merging here means upgrading
    the code fixes those existing installs without editing their local settings,
    while explicit values in ``OPTIONS`` still win (``setdefault``).
    """
    for config in databases.values():
        if not str(config.get("ENGINE", "")).endswith(".sqlite3"):
            continue
        options = dict(config.get("OPTIONS") or {})
        for key, value in sqlite_options().items():
            options.setdefault(key, value)
        config["OPTIONS"] = options
