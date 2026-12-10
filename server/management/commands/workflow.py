"""``manage.py workflow`` — validate and list ``task.md`` / ``workflow.md``.

Offline by design: validation parses the local ``workflows/`` tree and never
touches the database, an install repo or a session, so it is safe in CI.

Usage::

    manage.py workflow list   [--manifest-dir PATH]
    manage.py workflow validate [ID] [--manifest-dir PATH]
"""
from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from runtime.workflows import registry, validate
from runtime.workflows.definitions import TaskDef
from runtime.workflows.parser import load_definition


class Command(BaseCommand):
    help = "Validate or list workflow definitions (task.md / workflow.md)."

    def add_arguments(self, parser):
        parser.add_argument(
            "action", nargs="?", default="list", choices=["list", "validate"]
        )
        parser.add_argument("target", nargs="?", default=None, help="definition id or path")
        parser.add_argument(
            "--manifest-dir",
            default=None,
            help="scope manifest directory (default: <cwd>/.agentone)",
        )

    def handle(self, *args, **options):
        manifest_dir = Path(
            options.get("manifest_dir") or Path.cwd() / ".agentone"
        ).expanduser()
        action = options["action"]
        if action == "list":
            return self._list(manifest_dir)
        return self._validate(manifest_dir, options.get("target"))

    # ------------------------------------------------------------------

    def _list(self, manifest_dir: Path) -> None:
        folders = registry.iter_definitions(manifest_dir)
        if not folders:
            self.stdout.write(f"no definitions under {manifest_dir / 'workflows'}")
            return
        for folder in folders:
            try:
                definition = load_definition(folder)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self.stdout.write(self.style.ERROR(f"INVALID {folder}: {exc}"))
                continue
            definition.id = folder.relative_to(manifest_dir / "workflows").as_posix()
            kind = "task" if isinstance(definition, TaskDef) else "workflow"
            detail = definition.type if isinstance(definition, TaskDef) else "workflow"
            self.stdout.write(f"{definition.id}\t{kind}\t{detail}\t{definition.title}")

    def _validate(self, manifest_dir: Path, target: str | None) -> None:
        workflows_dir = manifest_dir / "workflows"
        resolver = registry.local_resolver(workflows_dir)
        if target:
            folders = [workflows_dir / target] if not Path(target).is_dir() else [Path(target)]
        else:
            folders = registry.iter_definitions(manifest_dir)
        if not folders:
            raise CommandError(f"no definitions under {workflows_dir}")

        failures = 0
        for folder in folders:
            try:
                definition = load_definition(folder)
                if not target:
                    try:
                        definition.id = folder.relative_to(workflows_dir).as_posix()
                    except ValueError:
                        pass
                if isinstance(definition, TaskDef):
                    validate.validate_task(definition)
                else:
                    validate.validate_workflow(definition, resolver)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                failures += 1
                self.stdout.write(self.style.ERROR(f"FAIL {definition_id(folder, workflows_dir)}: {exc}"))
                continue
            self.stdout.write(
                self.style.SUCCESS(f"OK   {definition_id(folder, workflows_dir)}")
            )
        if failures:
            raise CommandError(f"{failures} definition(s) failed validation")


def definition_id(folder: Path, workflows_dir: Path) -> str:
    try:
        return Path(folder).resolve().relative_to(Path(workflows_dir).resolve()).as_posix()
    except ValueError:
        return Path(folder).name
