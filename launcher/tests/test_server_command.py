"""The ``manage.py server update`` CLI front-end."""

# pylint: disable=protected-access

from __future__ import annotations

import runpy
from io import StringIO

from django.core.management import call_command

from config.database import sqlite_options
from launcher.management.commands.server import Command


def test_update_check_only_never_runs_pipeline(monkeypatch):
    from runtime import version

    monkeypatch.setattr(version, "update_status", lambda refresh=False: {
        "version": "0.1.0+abc1234",
        "short_commit": "abc1234",
        "branch": "main",
        "dirty": False,
        "remote_short_commit": "def5678",
        "available": True,
    })
    called = []
    monkeypatch.setattr("launcher.updates.run_update", lambda **kwargs: called.append(kwargs) or {})

    out = StringIO()
    call_command("server", "update", check=True, stdout=out)

    assert "0.1.0+abc1234" in out.getvalue()
    assert "available" in out.getvalue()
    assert called == []


def test_update_passes_cli_flags_to_pipeline(monkeypatch):
    from runtime import version

    monkeypatch.setattr(version, "update_status", lambda refresh=False: {
        "version": "0.1.0+abc1234", "short_commit": "abc1234", "branch": "main",
        "dirty": False, "remote_short_commit": "", "available": False,
    })
    monkeypatch.setattr(version, "get_version_info", lambda refresh=False: {"version": "0.1.0+def5678"})
    captured = {}

    def fake_run_update(**kwargs):
        captured.update(kwargs)
        return {
            "status": "updated", "before": "0.1.0+abc", "after": "0.1.0+def",
            "restart": "scheduled" if kwargs.get("restart") else "skipped",
        }

    monkeypatch.setattr("launcher.updates.run_update", fake_run_update)

    out = StringIO()
    call_command(
        "server", "update",
        allow_dirty=True, force=True, no_restart=True, branch="release",
        stdout=out,
    )

    assert captured["allow_dirty"] is True
    assert captured["force"] is True
    assert captured["restart"] is False
    assert captured["branch"] == "release"
    assert "will restart" not in out.getvalue()


def _command() -> Command:
    return Command(stdout=StringIO(), stderr=StringIO())


def _write_config(tmp_path, settings, db_config):
    (tmp_path / "config").mkdir()
    settings.BASE_DIR = str(tmp_path)
    _command()._write_local_config(
        db_config,
        "redis://localhost:6379/1",
        "0.0.0.0",
        "7999",
        "secret-key",
        "client-key",
    )
    text = (tmp_path / "config" / "settings_local.py").read_text()
    namespace = runpy.run_path(str(tmp_path / "config" / "settings_local.py"))
    return text, namespace["DATABASES"]["default"]


def test_sqlite_setup_writes_concurrency_options(monkeypatch, settings, tmp_path):
    """SQLite must be configured for multiple writer processes.

    Without ``transaction_mode=IMMEDIATE`` a read-then-write transaction fails
    with "database is locked" instead of waiting, which is the reported bug.
    """
    monkeypatch.setattr("builtins.input", lambda *args, **kwargs: "")
    db_config = _command()._ask_sqlite()

    assert db_config["OPTIONS"] == sqlite_options()
    assert db_config["OPTIONS"]["transaction_mode"] == "IMMEDIATE"
    assert "journal_mode=WAL" in db_config["OPTIONS"]["init_command"]
    assert db_config["OPTIONS"]["timeout"] >= 5

    text, written = _write_config(tmp_path, settings, db_config)

    assert written == db_config
    assert "transaction_mode" in text


def test_setup_writes_mysql_options_verbatim(settings, tmp_path):
    """The writer must emit the options for the chosen backend, not MySQL's
    hard-coded SQL mode (which would break an SQLite install)."""
    db_config = {
        "ENGINE": "django.db.backends.mysql",
        "NAME": "AgentOne_v3",
        "OPTIONS": {"init_command": "SET sql_mode='STRICT_TRANS_TABLES'"},
    }

    _, written = _write_config(tmp_path, settings, db_config)

    assert written["OPTIONS"] == db_config["OPTIONS"]
