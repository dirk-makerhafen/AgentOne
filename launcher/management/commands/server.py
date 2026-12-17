import datetime
import importlib.util
import os
import socket
import subprocess
import sys
from threading import Thread
import time

from django.core.management.base import BaseCommand
import traceback
from flask import Flask, render_template_string, jsonify
from flask_sock import Sock
from zeroconf import ServiceInfo, Zeroconf

from launcher import runtime_env
from runtime.paths import bin_dir
from config.database import sqlite_options

NAME = "AgentOne"


class Command(BaseCommand):
    help = "Manages the AgentOne server application (setup, run, services)."

    def add_arguments(self, parser):
        subparsers = parser.add_subparsers(dest="subcommand", required=True, help="Available subcommands")
        parser_setup = subparsers.add_parser("setup", help="Guides through the initial server setup.")
        parser_setup.add_argument(
            "--noinput",
            "--non-interactive",
            dest="noinput",
            action="store_true",
            help="Use built-in defaults and never prompt (for unattended installs).",
        )
        parser_setup.add_argument(
            "--interactive",
            action="store_true",
            help="Force the prompts even when stdin is not a terminal.",
        )
        parser_run = subparsers.add_parser("run", help="Runs the server components (Daphne, Celery).")
        parser_update = subparsers.add_parser("update", help="Update AgentOne to the latest version.")
        parser_update.add_argument("--check", action="store_true", help="Show version and remote status only, without updating.")
        parser_update.add_argument("--branch", help="Remote branch to update from (defaults to the current branch).")
        parser_update.add_argument("--allow-dirty", action="store_true", help="Allow updating with uncommitted changes.")
        parser_update.add_argument("--force", action="store_true", help="Run all update steps even when already up to date.")
        parser_update.add_argument("--no-restart", action="store_true", help="Do not schedule a service restart after updating.")
        parser_service = subparsers.add_parser("service", help="Manages the server system service.")
        parser_service.add_argument("action", choices=["install", "start", "stop", "status", "uninstall"], help="Service action to perform.")
        parser_browser = subparsers.add_parser("browser", help="Manages the Camoufox browser daemon.")
        parser_browser.add_argument("action", choices=["start", "stop", "status", "fetch", "profiles"], help="Browser daemon action.")

    def handle(self, *args, **options):
        subcommand = options["subcommand"]
        if subcommand == "setup":
            self.handle_setup(**options)
        elif subcommand == "run":
            self.handle_run(**options)
        elif subcommand == "update":
            self.handle_update(**options)
        elif subcommand == "service":
            self.handle_service(**options)
        elif subcommand == "browser":
            self.handle_browser(**options)
        else:
            self.stdout.write(self.style.ERROR(f"Unknown subcommand: {subcommand}"))

    # ------------------------------------------------------------------
    # Browser daemon
    # ------------------------------------------------------------------

    def handle_browser(self, **options):
        """Inspect or control the Camoufox browser daemon."""
        action = options.get("action", "status")
        handler = {
            "fetch": self._browser_fetch,
            "profiles": self._browser_profiles,
            "start": self._browser_start,
            "stop": self._browser_stop,
            "status": self._browser_status,
        }.get(action, self._browser_status)
        handler()

    def _browser_fetch(self):
        """Download the pinned Camoufox browser build."""
        self.stdout.write("Fetching a Camoufox browser build (one-time, large download)...")
        if importlib.util.find_spec("camoufox") is None:
            self.stdout.write(self.style.ERROR(
                "camoufox is not installed. Run: pip install -r requirements.txt"
            ))
            return
        # camoufox exposes `fetch` only as a click CLI command, never as an
        # importable function — shell out to its module entrypoint.
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "camoufox", "fetch"],
                capture_output=True, text=True, check=False,
            )
        except OSError as exc:
            self.stdout.write(self.style.ERROR(f"Fetch failed to start: {exc}"))
            return
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            self.stdout.write(self.style.ERROR(f"Fetch failed (exit {proc.returncode}): {detail}"))
            return
        self.stdout.write(self.style.SUCCESS("Camoufox browser build fetched."))

    def _browser_profiles(self):
        """List on-disk browser profiles."""
        from runtime.browser import paths  # pylint: disable=import-outside-toplevel
        base = paths.profiles_base()
        if not base.exists():
            self.stdout.write("No browser profiles yet.")
            return
        self.stdout.write(f"Profiles in {base}:")
        for entry in sorted(base.iterdir()):
            if not entry.is_dir():
                continue
            suffix = "" if (entry / "launch_options.json").exists() else "  (no identity yet)"
            self.stdout.write(f"  {entry.name}{suffix}")

    def _browser_start(self):
        """Start the daemon on demand."""
        from runtime.browser.client import ClientError, ensure_daemon  # pylint: disable=import-outside-toplevel
        try:
            ensure_daemon()
        except ClientError as exc:
            self.stdout.write(self.style.ERROR(str(exc)))
            return
        self.stdout.write(self.style.SUCCESS("Browser daemon is ready."))

    def _browser_stop(self):
        """Graceful shutdown; never starts the daemon just to stop it."""
        from runtime.browser import client  # pylint: disable=import-outside-toplevel
        try:
            if client.probe_status() is None:
                self.stdout.write(self.style.WARNING("Daemon not running."))
                return
            client.call("shutdown", {}, timeout=10)
        except client.ClientError as exc:
            self.stdout.write(self.style.WARNING(f"Daemon not running ({exc})."))
            return
        self.stdout.write(self.style.SUCCESS("Browser daemon stopping."))

    def _browser_status(self):
        """Report daemon state. Read-only: never starts the daemon."""
        from runtime.browser.client import ClientError, probe_status  # pylint: disable=import-outside-toplevel
        try:
            info = probe_status()
        except ClientError as exc:
            self.stdout.write(self.style.WARNING(f"Daemon not running: {exc}"))
            return
        if info is None:
            self.stdout.write(self.style.WARNING("Daemon not running."))
            self.stdout.write(f"Start it with: {runtime_env.current_python()} manage.py server browser start")
            return
        self.stdout.write(self.style.SUCCESS("--- Browser Daemon ---"))
        self.stdout.write(
            f"max processes: {info.get('max_processes')}   "
            f"idle reap: {info.get('idle_seconds')}s"
        )
        if not info.get("browser_installed"):
            self.stdout.write(self.style.WARNING(
                f"No Camoufox browser build found. Run: "
                f"{runtime_env.current_python()} manage.py server browser fetch"
            ))
        bindings = info.get("bindings") or []
        if not bindings:
            self.stdout.write("No live browsers.")
            return
        for binding in bindings:
            self.stdout.write(
                f"  {binding['profile_key']} (root session {binding['root_pk']}, "
                f"{len(binding['pages'])} tabs, idle {binding['idle']}s)"
            )
            for page in binding["pages"]:
                self.stdout.write(f"    {page['page_id']}  (owner {page['owner_pk']})  {page['url'][:100]}")

    # ------------------------------------------------------------------
    # Setup
    # ------------------------------------------------------------------

    def handle_setup(self, **options):
        import secrets

        # The installer and any scripted run must be able to complete without
        # a terminal.  Prompting happens only when stdin is a real TTY (or the
        # caller explicitly asks for it with --interactive).
        self._noinput = bool(options.get("noinput")) or (
            not options.get("interactive") and not self._stdin_is_tty()
        )

        self.stdout.write(self.style.SUCCESS("--- AgentOne Server Setup ---\n"))
        if self._noinput:
            self.stdout.write(self.style.WARNING(
                "Non-interactive mode: using defaults (SQLite, "
                "redis://localhost:6379/1, 0.0.0.0:7999, self-signed TLS)."
            ))

        db_config = self._ask_database()
        redis_url = self._ask("Redis URL", "redis://localhost:6379/1")
        listen_addr = self._ask("HTTP listen address", "0.0.0.0")
        listen_port = self._ask("HTTP listen port", "7999")
        secret_key = secrets.token_urlsafe(50)
        client_key = secrets.token_urlsafe(16)

        generate_cert = self._ask_yes_no(
            "Generate self-signed TLS certificate (cert.pem, key.pem)",
            default=True,
        )

        self.stdout.write()
        self._write_local_config(db_config, redis_url, listen_addr, listen_port, secret_key, client_key)
        self.stdout.write()

        if generate_cert:
            self.generate_self_signed_cert()
            self.stdout.write(self.style.SUCCESS("TLS certificate generated (cert.pem, key.pem)."))

        self._configure_database(db_config)
        self._run_migrations()
        self._create_superuser_if_needed()

        self._check_terminal_backend()

        self.stdout.write(self.style.SUCCESS("\nSetup complete!"))
        self.stdout.write(self.style.WARNING(
            f"Run '{runtime_env.current_python()} manage.py server run' to start the server."
        ))

    @staticmethod
    def _stdin_is_tty() -> bool:
        """Whether stdin can answer prompts (False for pipes, CI and DEVNULL)."""
        stream = sys.stdin
        try:
            return stream is not None and stream.isatty()
        except (AttributeError, ValueError):
            return False

    def _non_interactive(self) -> bool:
        return bool(getattr(self, "_noinput", False))

    def _check_terminal_backend(self):
        """Report whether the persistent-terminal backend (tmux + libtmux) is ready."""
        import shutil

        if shutil.which("tmux") is None:
            self.stdout.write(self.style.WARNING(
                "Persistent terminals: tmux binary not found — install tmux "
                "(e.g. `brew install tmux`) to enable terminal_* tools."
            ))
            return
        try:
            import libtmux  # noqa: F401
        except ImportError:
            self.stdout.write(self.style.WARNING(
                "Persistent terminals: libtmux not installed — run `pip install libtmux`."
            ))
            return
        self.stdout.write(self.style.SUCCESS("Persistent terminals: tmux + libtmux ready."))

    # ------------------------------------------------------------------
    # Database configuration
    # ------------------------------------------------------------------

    def _ask_database(self):
        self.stdout.write("Database backend:")
        self.stdout.write("  1) SQLite  (simple, no setup — good for development and single-node installs)")
        self.stdout.write("  2) MySQL   (production-ready, requires MySQL/MariaDB server)")

        choice = self._ask("Choose [1/2]", "1")

        if choice == "2":
            return self._ask_mysql()
        return self._ask_sqlite()

    def _ask_sqlite(self):
        from django.conf import settings
        default_path = os.path.join(settings.BASE_DIR, "db.sqlite3")
        path = self._ask("SQLite database path", default_path)
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": path,
            "OPTIONS": sqlite_options(),
        }

    def _ask_mysql(self):
        config = {
            "ENGINE": "django.db.backends.mysql",
            "HOST": self._ask("MySQL host", "localhost"),
            "PORT": self._ask("MySQL port", "3306"),
            "NAME": self._ask("Database name", "AgentOne_v3"),
        }
        user = self._ask("MySQL user (leave blank for socket auth)", default=None)
        if user:
            config["USER"] = user
            password = self._ask_password("MySQL password (leave blank for no password)")
            if password:
                config["PASSWORD"] = password
        config["OPTIONS"] = {
            "init_command": "SET sql_mode='STRICT_TRANS_TABLES'"
        }
        return config

    # ------------------------------------------------------------------
    # User prompts
    # ------------------------------------------------------------------

    def _ask(self, question, default=None):
        fallback = default if default is not None else ""
        if self._non_interactive():
            return fallback
        if default is not None:
            prompt = f"  {question} [{self.style.SUCCESS(default)}]: "
        else:
            prompt = f"  {question}: "
        try:
            answer = input(prompt).strip()
        except EOFError:
            # A closed stdin (curl | bash, CI, systemd) must degrade to the
            # default instead of crashing the whole setup.
            self.stdout.write()
            return fallback
        return answer if answer else fallback

    def _ask_password(self, question):
        if self._non_interactive():
            return ""
        try:
            return input(f"  {question}: ").strip()
        except EOFError:
            self.stdout.write()
            return ""

    def _ask_yes_no(self, question, default=True):
        if self._non_interactive():
            return default
        hint = "Y/n" if default else "y/N"
        prompt = f"  {question} [{self.style.SUCCESS(hint)}]: "
        try:
            answer = input(prompt).strip().lower()
        except EOFError:
            self.stdout.write()
            return default
        if not answer:
            return default
        return answer.startswith("y")

    # ------------------------------------------------------------------
    # Write settings_local.py as valid Python
    # ------------------------------------------------------------------

    def _write_local_config(self, db_config, redis_url, listen_addr, listen_port, secret_key, client_key):
        from django.conf import settings

        path = os.path.join(settings.BASE_DIR, "config", "settings_local.py")

        lines = [
            "# This file is automatically generated by 'python3 manage.py server setup'.",
            "# It overrides defaults in config/settings.py.",
            "",
            "import os",
            "",
            "# ---------------------------------------------------------------------------",
            "# Security",
            "# ---------------------------------------------------------------------------",
            f"SECRET_KEY = {secret_key!r}",
            f"AGENT_SERVER_SECRET_KEY = {client_key!r}",
            "DEBUG = False",
            'ALLOWED_HOSTS = ["localhost", "127.0.0.1"]',
            "",
            "# ---------------------------------------------------------------------------",
            "# Database",
            "# ---------------------------------------------------------------------------",
            "DATABASES = {",
            '    "default": {',
        ]
        for key, value in db_config.items():
            if isinstance(value, dict):
                # Nested dicts are backend OPTIONS (e.g. MySQL init_command or
                # the SQLite WAL/IMMEDIATE settings); write them verbatim.
                lines.append(f"        {key!r}: {{")
                for option_key, option_value in value.items():
                    lines.append(f"            {option_key!r}: {option_value!r},")
                lines.append("        },")
            else:
                lines.append(f"        {key!r}: {value!r},")
        lines += [
            "    }",
            "}",
            "",
            "",
            "# ---------------------------------------------------------------------------",
            "# Redis (used for cache, channels, Celery broker/backend)",
            "# ---------------------------------------------------------------------------",
            f"REDIS_URL = {redis_url!r}",
            "",
            "# ---------------------------------------------------------------------------",
            "# HTTP server",
            "# ---------------------------------------------------------------------------",
            f"LISTEN_ADDRESS = {listen_addr!r}",
            f"LISTEN_PORT = {listen_port!r}",
            "",
        ]

        content = "\n".join(lines) + "\n"

        try:
            with open(path, "w") as f:
                f.write(content)
            self.stdout.write(self.style.SUCCESS(f"Configuration written to {path}"))
        except OSError as e:
            self.stdout.write(self.style.ERROR(f"Failed to write {path}: {e}"))

    # ------------------------------------------------------------------
    # Superuser creation
    # ------------------------------------------------------------------

    def _configure_database(self, db_config):
        """Point the running Django process at the newly-configured database."""
        from django.conf import settings
        from django.db import connections
        # Purge cached connections so they are recreated with the new config
        connections.close_all()
        try:
            del connections["default"]
        except KeyError:
            pass
        # Merge into existing dict to preserve required keys (TIME_ZONE, etc.)
        settings.DATABASES["default"].update(db_config)

    def _run_migrations(self):
        from django.core.management import call_command
        self.stdout.write("\nApplying database migrations...")
        try:
            call_command("migrate", interactive=False, verbosity=0)
            self.stdout.write(self.style.SUCCESS("Database migrations applied."))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Migration failed: {e}"))
            self.stdout.write(self.style.WARNING(
                "You can retry with 'python3 manage.py migrate'."
            ))

    def _create_superuser_if_needed(self):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        if User.objects.filter(is_superuser=True).exists():
            self.stdout.write("\nSuperuser already exists. Skipping creation.\n")
            return

        self.stdout.write(self.style.WARNING("\nNo superuser found. Create one now?"))
        if not self._ask_yes_no("Create superuser", default=True):
            return

        try:
            username = self._ask("Admin username", "admin")
            email = self._ask("Admin email", "admin@localhost")
            password = self._ask_password("Admin password (leave blank for a random one)")

            if not password:
                import secrets
                password = secrets.token_urlsafe(16)
                self.stdout.write(f"  Generated password: {self.style.SUCCESS(password)}")

            User.objects.create_superuser(username=username, email=email, password=password)
            self.stdout.write(self.style.SUCCESS(f"Superuser '{username}' created."))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Could not create superuser: {e}"))
            self.stdout.write(self.style.WARNING(
                "You can create one later with 'python3 manage.py createsuperuser'."
            ))

    def _collectstatic(self):
        """Publish static assets for WhiteNoise.

        ``DEBUG`` is off in production, so WhiteNoise serves from
        ``STATIC_ROOT`` (``_staticfiles``) and never reads ``STATICFILES_DIRS``.
        Without this step an edited ``app.css``/``app.js`` stays invisible after
        an update or a restart.
        """
        from django.conf import settings

        if getattr(settings, "DEBUG", False):
            return
        from django.core.management import call_command

        self.stdout.write("Collecting static files...")
        try:
            # ``clear`` matters: collectstatic only post-processes files it
            # copied, so a stale ``app.css.gz`` (or a CSS file whose source
            # mtime did not change) would otherwise survive forever and
            # WhiteNoise would keep serving the old asset.
            call_command("collectstatic", interactive=False, verbosity=0, clear=True)
            self.stdout.write(self.style.SUCCESS("  Static files collected."))
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.stdout.write(self.style.WARNING(f"  collectstatic failed: {exc}"))

    @staticmethod
    def _prepare_runtime_env():
        """Make `server run` independent of the caller's cwd/PATH.

        Windows services start in ``C:\\Windows\\System32`` with the system
        PATH, so relative ``key.pem``/``cert.pem`` paths and the venv's
        ``daphne``/``celery`` scripts would not be found.  Doing this in the
        command fixes every launch path, not just the Windows service.
        """
        from pathlib import Path

        from django.conf import settings

        os.chdir(str(Path(settings.BASE_DIR).resolve()))

        # Prefer the checkout's venv, then managed helpers, then whatever
        # interpreter is running us. Managed psmux lives in ~/.agentone/var/bin
        # so a `server update` cannot remove it.
        scripts = [bin_dir()]
        venv_scripts = runtime_env.scripts_dir(settings.BASE_DIR)
        if venv_scripts is not None:
            scripts.append(venv_scripts)
        fallback = Path(sys.executable).resolve().parent
        if fallback.name.lower() in ("scripts", "bin"):
            scripts.append(fallback)
        current = os.environ.get("PATH", "").split(os.pathsep)
        additions = [str(path) for path in dict.fromkeys(scripts) if str(path) not in current]
        if additions:
            os.environ["PATH"] = os.pathsep.join(additions + current)

    @staticmethod
    def _celery_log_level(settings):
        """Configured Celery log level, falling back to WARNING if invalid."""
        level = str(getattr(settings, 'AGENTONE_CELERY_LOG_LEVEL', 'WARNING') or 'WARNING').upper()
        return level if level in ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL', 'FATAL') else 'WARNING'

    @staticmethod
    def _celery_worker_command(log_level, settings):
        """Build the worker command with an explicit, platform-safe pool."""
        return [
            runtime_env.current_python(settings.BASE_DIR), '-m', 'celery',
            '-A', 'config', 'worker', '-l', log_level, '-E',
            '--pool', str(getattr(settings, 'AGENTONE_CELERY_POOL', 'prefork')),
            '--concurrency', str(getattr(settings, 'AGENTONE_CELERY_CONCURRENCY', 32)),
        ]

    def handle_run(self, **options):
        import select
        from django.conf import settings

        self.stdout.write(self.style.SUCCESS("--- AgentOne Server ---"))

        self._prepare_runtime_env()
        self._collectstatic()

        listen_address = getattr(settings, 'LISTEN_ADDRESS', '0.0.0.0')
        listen_port = getattr(settings, 'LISTEN_PORT', '7999')

        self.stdout.write(f"Starting server components...")
        self.stdout.write(f" - Granian (web+ws) listening on: {self.style.SUCCESS(listen_address + ':' + listen_port)}")
        self.stdout.write(f" - Celery Worker & Beat starting...")
        self.stdout.write(f"Type {self.style.ERROR('.exit')} and press Enter to quit.")

        from server.tasks.startup_cleanup import startup_cleanup
        startup_cleanup()
        self.stdout.write(" - Startup cleanup queued...")
        # WARNING by default (AGENTONE_CELERY_LOG_LEVEL): DEBUG also enables
        # stdlib DEBUG loggers in pool workers (asyncio "Using selector: ...").
        log_level = self._celery_log_level(settings)
        # Web serving topology (Granian, split by interface):
        #  - HTTP/HTTPS pages are sync Django views. Served as WSGI they run on
        #    plain worker threads — no sync_to_async bridging, whose
        #    per-request ASGI executors leaked threads/connections and could
        #    deadlock a shared pool under Daphne (2026-12-16 incidents).
        #  - The single WebSocket endpoint (webui.core.events) runs on
        #    dedicated ASGI listeners (plain 8003, TLS 8004); ws-events.js maps
        #    the page scheme to those ports. It is thin (Redis pub/sub -> send)
        #    with app-level heartbeats, so no Daphne ping/size flags are needed.
        #    They use Granian's 'asginl' interface (ASGI without Lifespan):
        #    config.asgi does its setup at import time and registers no
        #    lifespan handler, so the plain 'asgi' interface only produced a
        #    startup warning ("ASGI Lifespan errored...") per listener.
        # Ports 8002 (HTTP) and LISTEN_PORT (HTTPS) are unchanged for users.
        tls_key = self._ensure_pkcs8_key()
        # Use -m with the resolved interpreter so no child can accidentally
        # pick up a system daphne/celery when the caller forgot to activate.
        python = runtime_env.current_python(settings.BASE_DIR)
        self.stdout.write(f" - Python: {self.style.SUCCESS(python)}")
        def _granian(interface, port, app, workers=1, blocking_threads=None, ssl=False):
            cmd = [python, '-m', 'granian', '--interface', interface,
                   '--host', str(listen_address), '--port', str(port),
                   '--workers', str(workers), '--access-log',
                   '--respawn-failed-workers']
            if blocking_threads:
                cmd += ['--blocking-threads', str(blocking_threads)]
            if ssl:
                cmd += ['--ssl-certificate', 'cert.pem', '--ssl-keyfile', tls_key]
            cmd.append(app)
            return cmd

        commands = {
            "web":      _granian('wsgi', 8002, 'config.wsgi:application', workers=2, blocking_threads=16),
            "web_tls":  _granian('wsgi', listen_port, 'config.wsgi:application', workers=2, blocking_threads=16, ssl=True),
            "ws":       _granian('asginl', 8003, 'config.asgi:application'),
            "ws_tls":   _granian('asginl', 8004, 'config.asgi:application', ssl=True),

            "celery_worker": self._celery_worker_command(log_level, settings),
            "celery_beat":   [python, '-m', 'celery', '-A', 'config', 'beat', '-l', log_level],
            # Browser daemon: one process owns every Camoufox instance so the
            # five prefork workers share them (and survive worker restarts).
            # Harmless if Camoufox is not installed — it only reports on use.
            "browser":       [python, '-m', 'runtime.browser.daemon'],
        }

        mdns_thread = Thread(target=self.run_zeroconf, daemon=True)
        mdns_thread.start()

        processes = {}
        try:
            for name, cmd in commands.items():
                self.stdout.write(f"Starting {name}...")
                proc = subprocess.Popen(cmd, stdout=sys.stdout, stderr=sys.stderr)
                processes[name] = proc
                time.sleep(1) # Stagger process starts slightly

            # Monitor processes
            while True:
                for name, proc in processes.items():
                    if proc.poll() is not None:
                        self.stdout.write(self.style.ERROR(f"{name} process terminated unexpectedly. Shutting down."))
                        raise KeyboardInterrupt # Trigger the finally block

                # Check for user input without blocking
                if sys.platform != 'win32': # select() doesn't work on Windows for file descriptors
                    if sys.stdin in select.select([sys.stdin], [], [], 0)[0]:
                        line = sys.stdin.readline()
                        if '.exit' in line:
                            self.stdout.write(self.style.WARNING("Exit command received. Shutting down..."))
                            raise KeyboardInterrupt
                else:
                    # Windows doesn't support select on stdin this way.
                    # A more complex solution (e.g., threading) is needed for non-blocking input on Windows.
                    # For now, we will rely on Ctrl+C.
                    pass

                time.sleep(0.5)

        except KeyboardInterrupt:
            self.stdout.write("\nShutting down all processes gracefully (Ctrl+C received)...")
        finally:
            for name, proc in processes.items():
                if proc.poll() is None: # If the process is still running
                    self.stdout.write(f"Terminating {name} (PID: {proc.pid})...")
                    proc.terminate()

            # Wait for all processes to terminate — with kill escalation.
            # Daphne can hang indefinitely in shutdown with cancelled
            # requests still pending ("took too long to shut down"); a bare
            # wait() then blocks this supervisor forever, and killing the
            # terminal instead orphans the half-dead children (PPID 1),
            # each still holding sockets/connections. Give them a grace
            # period, then SIGKILL whatever ignores SIGTERM.
            for name, proc in processes.items():
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.stdout.write(self.style.ERROR(
                        f"{name} (PID: {proc.pid}) did not stop after SIGTERM; killing it."
                    ))
                    proc.kill()
                    proc.wait()
                self.stdout.write(f"{name} stopped.")

            self.stdout.write(self.style.SUCCESS("All server components shut down."))

    def handle_update(self, **options):
        """Delegate to the shared pipeline used by the UI update task."""
        from django.core.management.base import CommandError

        from launcher.updates import UpdateError, run_update
        from runtime.version import get_version_info, update_status

        self.stdout.write(self.style.SUCCESS("--- AgentOne Update ---\n"))
        status = update_status(refresh=options.get("check"))
        self.stdout.write(f"  Version:  {self.style.SUCCESS(status['version'])}")
        self.stdout.write(f"  Commit:   {status['short_commit'] or 'unknown'}  ({status['branch'] or 'unknown'})")
        if status["dirty"]:
            self.stdout.write(self.style.WARNING("  Worktree has uncommitted changes."))
        if status["remote_short_commit"]:
            self.stdout.write(f"  Remote:   {status['remote_short_commit']}")
            self.stdout.write(
                "  Update:   "
                + (self.style.WARNING("available") if status["available"] else "up to date")
            )

        if options.get("check"):
            return

        def log(message, level="info"):
            style = {
                "error": self.style.ERROR,
                "warning": self.style.WARNING,
                "success": self.style.SUCCESS,
            }.get(level, lambda text: text)
            self.stdout.write(style(message))

        try:
            result = run_update(
                allow_dirty=bool(options.get("allow_dirty")),
                force=bool(options.get("force")),
                restart=not options.get("no_restart"),
                branch=options.get("branch"),
                log=log,
            )
        except UpdateError as exc:
            raise CommandError(str(exc)) from exc

        if result["status"] == "up_to_date":
            return
        if result["restart"] == "scheduled":
            self.stdout.write("AgentOne will restart in a few seconds to load the new code.")
        elif result["restart"] == "not_configured":
            self.stdout.write(self.style.WARNING(
                "No service manager detected. Start with "
                f"'{runtime_env.current_python()} manage.py server service install' "
                "and restart AgentOne manually."
            ))
        self.stdout.write(self.style.SUCCESS(f"Now running {get_version_info(refresh=True)['version']}."))

    def handle_service(self, **options):
        import getpass
        import platform
        from pathlib import Path

        from django.conf import settings
        from launcher.services.linux import LinuxService
        from launcher.services.macos import MacOSService
        from launcher.services.windows import WindowsService

        action = options["action"]
        service_name = "agentone_server"
        display_name = "AgentOne Server"
        config_dir = str(Path(settings.BASE_DIR).resolve())

        system = platform.system()
        service_manager = None

        if system == "Linux":
            service_manager = LinuxService(service_name, display_name, self, config_dir, getpass.getuser())
        elif system == "Darwin":
            service_manager = MacOSService(service_name, display_name, self, config_dir, getpass.getuser())
        elif system == "Windows":
            service_manager = WindowsService(service_name, display_name, self, config_dir, getpass.getuser())
        else:
            self.stdout.write(self.style.ERROR(f"Unsupported operating system for service management: {system}"))
            return

        try:
            if action == "install":
                # LinuxService defaults to `client run`; the server is what a
                # real AgentOne installation needs.
                service_manager.install(["server", "run"])
            elif action == "uninstall":
                service_manager.uninstall()
            elif action == "start":
                service_manager.start()
            elif action == "stop":
                service_manager.stop()
            elif action == "status":
                service_manager.status()
        except NotImplementedError:
             self.stdout.write(self.style.ERROR(f"The '{action}' action is not yet implemented for {system}."))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"An error occurred during the '{action}' operation: {e} {traceback.format_exc()}"))

    def _ensure_pkcs8_key(self) -> str:
        """Return a PKCS#8 TLS key path for Granian (rustls rejects PKCS#1).

        Existing installs generated ``key.pem`` as TraditionalOpenSSL; derive
        ``key_pkcs8.pem`` from it once (same key, cert.pem unchanged). New
        installs already write PKCS#8 to key.pem — detect by header and use
        key.pem directly. Falls back to key.pem if derivation fails.
        """
        pkcs8_path = "key_pkcs8.pem"
        if os.path.exists(pkcs8_path):
            return pkcs8_path
        try:
            with open("key.pem", "rb") as f:
                header = f.readline()
            if b"BEGIN PRIVATE KEY" in header:
                return "key.pem"
            from cryptography.hazmat.primitives import serialization

            with open("key.pem", "rb") as f:
                key = serialization.load_pem_private_key(f.read(), password=None)
            with open(pkcs8_path, "wb") as f:
                f.write(key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ))
            return pkcs8_path
        except Exception as exc:  # pylint: disable=broad-except
            self.stdout.write(self.style.WARNING(
                f"Could not derive PKCS#8 TLS key ({exc}); falling back to key.pem."
            ))
            return "key.pem"

    def generate_self_signed_cert(self):
        cert_path, key_path = "cert.pem", "key.pem"
        if os.path.exists(cert_path) and os.path.exists(key_path):
            return (cert_path, key_path)
        
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with open(key_path, "wb") as f:
            # PKCS8 (not TraditionalOpenSSL/PKCS#1): Granian's rustls TLS stack
            # only accepts PKCS#8 private keys.
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
       
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, NAME)])
        cert = x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(key.public_key()).serial_number(x509.random_serial_number()).not_valid_before(datetime.datetime.utcnow()).not_valid_after(datetime.datetime.utcnow() + datetime.timedelta(days=3650)).add_extension(x509.SubjectAlternativeName([x509.DNSName(NAME), x509.DNSName("localhost")]), critical=False).sign(key, hashes.SHA256())
        with open(cert_path, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        return (cert_path, key_path)

    def _current_ipv4_addresses(self):
        """Return the set of non-loopback IPv4 addresses on up network interfaces."""
        addrs: set = set()
        try:
            import psutil
            stats = psutil.net_if_stats()
            for iface, snics in psutil.net_if_addrs().items():
                if not stats.get(iface) or not stats[iface].isup:
                    continue
                for snic in snics:
                    if snic.family == socket.AF_INET and not snic.address.startswith("127."):
                        addrs.add(snic.address)
        except Exception:
            addrs = set()
        if addrs:
            return addrs
        # Fallback: the address used to reach the default gateway (best guess).
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            addrs.add(s.getsockname()[0])
        finally:
            s.close()
        return addrs

    def run_zeroconf(self):
        zeroconf = Zeroconf()
        current = self._current_ipv4_addresses()
        if not current:
            self.stdout.write(self.style.WARNING(
                f"No IPv4 addresses found - {NAME}.local will not be advertised."
            ))
            zeroconf.close()
            return
        info = ServiceInfo(
            "_https._tcp.local.", f"{NAME}._https._tcp.local.",
            addresses=[socket.inet_aton(ip) for ip in sorted(current)],
            port=5000, server=f"{NAME}.local.",
        )
        try:
            zeroconf.register_service(info)
        except Exception as e:
            self.stdout.write(self.style.ERROR(
                f"Could not advertise {NAME}.local: {e}"
            ))
            zeroconf.close()
            return
        self.stdout.write(self.style.SUCCESS(
            f"mDNS service advertised: {NAME}.local -> {', '.join(sorted(current))}"
        ))
        try:
            while True:
                time.sleep(10)
                addrs = self._current_ipv4_addresses()
                if addrs == current or not addrs:
                    continue
                current = addrs
                info.addresses = [socket.inet_aton(ip) for ip in sorted(current)]
                try:
                    zeroconf.update_service(info)
                except Exception as e:
                    self.stdout.write(self.style.ERROR(f"Failed to update mDNS service: {e}"))
                    continue
                self.stdout.write(self.style.SUCCESS(
                    f"Network change detected - {NAME}.local now at {', '.join(sorted(current))}"
                ))
        finally:
            try:
                zeroconf.unregister_service(info)
            finally:
                zeroconf.close()

