"""SQLite connection defaults shared by settings and the setup wizard."""

from __future__ import annotations

from config.database import apply_sqlite_defaults, sqlite_options


def test_sqlite_options_use_immediate_transactions():
    options = sqlite_options()

    assert options["transaction_mode"] == "IMMEDIATE"
    assert "journal_mode=WAL" in options["init_command"]
    assert options["timeout"] >= 5


def test_apply_sqlite_defaults_fills_bare_upgrade_config():
    """A settings_local.py from an older install only has ENGINE/NAME."""
    databases = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": "/tmp/agentone.sqlite3",
        }
    }

    apply_sqlite_defaults(databases)

    assert databases["default"]["OPTIONS"] == sqlite_options()


def test_apply_sqlite_defaults_keeps_explicit_values():
    databases = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": "/tmp/agentone.sqlite3",
            "OPTIONS": {"timeout": 7},
        }
    }

    apply_sqlite_defaults(databases)

    options = databases["default"]["OPTIONS"]
    assert options["timeout"] == 7
    assert options["transaction_mode"] == "IMMEDIATE"


def test_apply_sqlite_defaults_ignores_other_backends():
    databases = {
        "default": {
            "ENGINE": "django.db.backends.mysql",
            "NAME": "AgentOne",
        }
    }

    apply_sqlite_defaults(databases)

    assert "OPTIONS" not in databases["default"]
