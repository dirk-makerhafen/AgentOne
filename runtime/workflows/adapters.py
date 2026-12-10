"""Thin adapters for the three ``task.md`` implementation types.

* ``script`` — subprocess, inputs via ``TASK_INPUT_*`` environment variables,
  stdout is the result.
* ``prompt`` — exactly one ``call_llm_direct`` call, no tools.
* ``agent`` — a fresh child session per step, instructed via
  ``add_user_message`` (never a fork of the caller's chat).

Nothing here blocks: prompt and agent dispatch a child call and return it so
the run enters ``WAITING_RESULTTASKS``.
"""
from __future__ import annotations

import os
import secrets
import string
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from runtime.workflows import dispatch, references, registry
from runtime.workflows.definitions import TaskDef
from runtime.workflows.errors import DefinitionError
from runtime.workflows.types import render_env_value

_SHEBANG = {
    "bash": ("bash", ["-euo", "pipefail"]),
    "zsh": ("zsh", ["-euo", "pipefail"]),
    "sh": ("sh", ["-eu"]),
}
_SUFFIX = {"bash": ".sh", "zsh": ".zsh", "sh": ".sh", "python3": ".py"}


def base_values(task: TaskDef, values: dict[str, Any], folder: Path) -> dict[str, Any]:
    """Declared inputs plus the reserved names."""
    merged = dict(values)
    merged.setdefault("workspace_root", values.get("workspace_root", ""))
    merged["task_dir"] = Path(folder).as_posix()
    merged["task_id"] = task.id
    return merged


def render_body(task: TaskDef, values: dict[str, Any]) -> str:
    """Render ``{{ }}`` placeholders in the body (prompt/agent)."""
    rendered = references.render(task.body, lambda expr: values.get(expr))
    return str(rendered)


# ---------------------------------------------------------------------------
# script
# ---------------------------------------------------------------------------

def run_script(
    task: TaskDef,
    values: dict[str, Any],
    *,
    folder: Path,
    workspace_root: Path,
    timeout: int | None = None,
) -> dict[str, Any]:
    """Run the script body and return ``{ok, stdout, stderr, error, duration_s}``."""
    shell = task.shell if task.shell in _SUFFIX else "bash"
    suffix = _SUFFIX[shell]
    started = time.time()
    fd, raw_path = tempfile.mkstemp(prefix="agentone_task_", suffix=suffix)
    os.close(fd)
    script_path = Path(raw_path)
    try:
        script_path.write_text(task.body, encoding="utf-8")
        script_path.chmod(0o700)
        if shell == "python3":
            command = [sys.executable, str(script_path)]
        else:
            binary, flags = _SHEBANG[shell]
            command = [binary, *flags, str(script_path)]

        cwd = workspace_root if task.cwd == "workspace" else Path(folder)
        env = os.environ.copy()
        for name, spec in task.inputs.items():
            value = values.get(name, spec.default)
            env[f"TASK_INPUT_{name.upper()}"] = render_env_value(value, spec.type)
        env["WORKSPACE_ROOT"] = Path(workspace_root).as_posix()
        env["TASK_DIR"] = Path(folder).as_posix()
        env["TASK_ID"] = task.id
        limit = int(timeout or task.timeout or 0) or None
        try:
            completed = subprocess.run(
                command,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=limit,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "stdout": _as_text(exc.stdout),
                "stderr": _as_text(exc.stderr),
                "error": f"script timed out after {limit}s",
                "duration_s": time.time() - started,
            }
        duration = time.time() - started
        if completed.returncode != 0:
            error = (completed.stderr or "").strip().splitlines()
            detail = error[-1] if error else f"exit code {completed.returncode}"
            return {
                "ok": False,
                "stdout": completed.stdout or "",
                "stderr": completed.stderr or "",
                "error": f"script failed ({detail})",
                "duration_s": duration,
            }
        return {
            "ok": True,
            "stdout": completed.stdout or "",
            "stderr": completed.stderr or "",
            "error": None,
            "duration_s": duration,
        }
    finally:
        try:
            script_path.unlink(missing_ok=True)
        except OSError:
            pass


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


# ---------------------------------------------------------------------------
# prompt
# ---------------------------------------------------------------------------

def dispatch_prompt(session: Any, text: str, *, task: TaskDef):
    """Dispatch one ``call_llm_direct`` call and return it."""
    tdv = registry.internal_task_version("call_llm_direct")
    if tdv is None:
        raise DefinitionError(
            "task 'call_llm_direct' is not registered; cannot run prompt task "
            f"{task.id!r}"
        )
    return dispatch.dispatch_pinned(
        tdv,
        session=session,
        task_id=f"prompt:{task.id}",
        inputs={"messages": [{"role": "user", "content": text}], "model_name": None},
    )


# ---------------------------------------------------------------------------
# agent
# ---------------------------------------------------------------------------

_AGENT_CONTRACT = (
    "You are running as one step of an automated workflow. Nobody reads your "
    "chat output: finish by calling the final_result tool with your result. "
    "The instruction below is self-contained; do not ask for clarification."
)


def dispatch_agent(
    session: Any,
    task: TaskDef,
    values: dict[str, Any],
    *,
    folder: Path,
    workspace_root: Path,
    workflow_id: str = "",
) -> dict[str, Any]:
    """Spawn a fresh child session, send the instruction, return its call."""
    from server.models.enums.session_enums import SessionType
    from server.models.settings import SettingsModel

    agent_name = str(task.frontmatter.get("agent") or "").strip() or session.agent.name
    settings_fields: dict[str, Any] = {}
    if task.max_steps:
        settings_fields["max_turns"] = int(task.max_steps)
    if task.tools is not None:
        settings_fields["toolNames"] = list(task.tools)
    settings = None
    if settings_fields:
        settings = SettingsModel(**settings_fields)
        settings.save()

    rnd = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(4))
    stamp = datetime.now().strftime("%Y.%m.%d-%H:%M:%S.%f")[:-3]
    child = session.spawn_subagent(
        agent_name,
        name=f"workflow:{task.id}:{stamp}-{rnd}",
        description=f"Workflow step {task.id}",
        display_name=f"{task.title or task.id}",
        session_type=SessionType.SUBTASK_DELEGATE,
        group_key=f"workflow:{workflow_id or task.id}",
        workspace=session.workspace,
        allow_internal=True,
        settings=settings,
    )
    if child is None:
        raise DefinitionError(
            f"cannot spawn agent {agent_name!r} for workflow step {task.id!r}"
        )
    working_dir = Path(workspace_root).as_posix()
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    instruction = render_body(task, {**values, "task_dir": Path(folder).as_posix()})
    parts = [
        f"It is now {now}, your working dir is '{working_dir}'.\n",
        _AGENT_CONTRACT + "\n\n",
        instruction,
    ]
    call = child.add_user_message(parts)
    return {"call": call, "child_session_pk": child.model.pk}
