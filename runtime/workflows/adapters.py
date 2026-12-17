"""Thin adapters for the three ``task.md`` implementation types.

* ``script`` — subprocess, inputs via ``TASK_INPUT_*`` environment variables,
  stdout is the result.
* ``prompt`` — exactly one ``call_llm_direct`` call, no tools.
* ``agent`` — a fresh child session per step, instructed via
  ``add_user_message`` (never a fork of the caller's chat).  The child inherits
  the run session's model and routing policy (but not its tools/access/limits),
  so every step of one run uses the same model the user selected for the run.

Nothing here blocks: prompt and agent dispatch a child call and return it so
the run enters ``WAITING_RESULTTASKS``.

Prompt/agent bodies are *not* rendered here.  They are stored as
``TEMPLATE`` message parts (raw body + values as ``template_data``) and
rendered downstream when the LLM payload is built, so the body and each
distinct values dict are content-addressed ``GenericContent`` rows that
deduplicate across steps/runs instead of one freshly rendered string per
execution.
"""
from __future__ import annotations

import json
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

from runtime.workflows import dispatch, registry, templating
from runtime.workflows.definitions import UNSET, TaskDef
from runtime.workflows.errors import DefinitionError, WorkflowValidationError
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


def _template_data(values: dict[str, Any]) -> dict[str, Any]:
    """Return *values* as a JSON-safe dict for ``template_data`` storage.

    ``GenericContent.from_data`` serialises with ``json.dumps`` (no
    ``default=``), so non-JSON values (``Path``, tuples, …) are normalised
    here first.  Structured values (lists/dicts) stay structured so body
    loops/conditionals still work at render time.
    """
    return json.loads(json.dumps(values, default=str, sort_keys=True))


def template_part(task: TaskDef, values: dict[str, Any]) -> dict[str, Any]:
    """Build the ``TEMPLATE`` message part for a ``prompt``/``agent`` body.

    The body stays raw and *values* ride along as ``template_data``; both
    are deduplicated by content hash downstream.  Rendering is deferred,
    so the strict-undefined check that ``templating.render_body`` used to
    perform at dispatch is replaced by a used-names check: every variable
    the body references must be present in *values*.
    """
    used = templating.used_names(task.body)
    if used is not None:
        missing = sorted(used - set(values))
        if missing:
            raise WorkflowValidationError(
                f"{task.file}: undefined variable(s) in body: {', '.join(missing)}"
            )
    return {
        "content": task.body,
        "content_type": "template",
        "template_data": _template_data(values),
    }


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
            # An optional input without a default is "not provided", not the
            # sentinel's repr.  Render it as an empty environment value.
            if value is UNSET:
                value = None
            env[f"TASK_INPUT_{name.upper()}"] = render_env_value(value, spec.type)
        env["WORKSPACE_ROOT"] = Path(workspace_root).as_posix()
        env["TASK_DIR"] = Path(folder).as_posix()
        env["TASK_ID"] = task.id
        # An explicitly resolved 0 (no timeout) must not fall back to the
        # task's own timeout; only an unset (None) one does.
        effective = timeout if timeout is not None else task.timeout
        limit = int(effective or 0) or None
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

def dispatch_prompt(session: Any, task: TaskDef, values: dict[str, Any], *, run_owner: int | None = None):
    """Dispatch one ``call_llm_direct`` call and return it.

    ``run_owner`` (the body call executing this prompt) is carried as the
    instance key, not as a call input.  It scopes reuse to one execution
    of the body call: a fresh run gets a fresh LLM call, a retry of the
    same body run resumes the existing one.

    Prompt steps are background work, so they pass the background wait
    budget: a provider cooldown parks the call (``WAITING_RATELIMIT``,
    auto-resumed by the tick scheduler on the same pinned offering+key)
    instead of failing it.  Workflow-level ``retry.delay`` then never
    races a provider cooldown — it only sees real prompt failures.
    """
    from runtime.routing.intent import WORKLOAD_BACKGROUND, WORKLOAD_WAIT_SECONDS

    tdv = registry.internal_task_version("call_llm_direct")
    if tdv is None:
        raise DefinitionError(
            "task 'call_llm_direct' is not registered; cannot run prompt task "
            f"{task.id!r}"
        )
    part = template_part(task, values)
    return dispatch.dispatch_pinned(
        tdv,
        session=session,
        task_id=f"prompt:{task.id}",
        inputs={
            "messages": [{"role": "user", "content": part["content"], "template_data": part["template_data"]}],
            "model_name": None,
            "wait_seconds": WORKLOAD_WAIT_SECONDS[WORKLOAD_BACKGROUND],
        },
        instance_key={dispatch.RUN_KEY: run_owner} if run_owner is not None else None,
    )


# ---------------------------------------------------------------------------
# agent
# ---------------------------------------------------------------------------

_AGENT_CONTRACT = (
    "You are running as one step of an automated workflow. Nobody reads your "
    "chat output: finish by calling the final_result tool with your result. "
    "The instruction below is self-contained; do not ask for clarification."
)

#: Settings a workflow agent step inherits from the run's session: the model
#: and its routing policy.  Everything else (tools, access, limits, prompts)
#: still comes from the step's own agent — ``spawn_subagent`` deliberately does
#: not clone the caller's settings.
#:
#: ``_get_session_setting`` resolves through the run session's own settings to
#: its agent, so this copies the *effective* model choice.  That is what makes
#: ``model: default`` (the only v1 value) mean "the run's session model" even
#: when a step names a different ``agent:``.
_INHERITED_MODEL_FIELDS = (
    "aimodel",
    "route_pin",
    "route_failover",
    "route_target",
    "route_wait_seconds",
    "route_constraints",
    "local_only",
    "preferred_api_key",
    "auto_failover_keys",
    "max_rate_limit_wait_seconds",
    "thinking",
    "reasoning_effort",
    "precision",
)


def inherited_model_settings(session: Any) -> dict[str, Any]:
    """Return the run session's model/routing settings for a child step.

    Only non-``None`` fields are returned so an unset value keeps falling back
    to the step agent's own setting.  An unknown or unsupported setting type is
    skipped rather than failing the run.
    """
    fields: dict[str, Any] = {}
    for name in _INHERITED_MODEL_FIELDS:
        try:
            value = session._get_session_setting(name)  # pylint: disable=protected-access
        except Exception:  # pylint: disable=broad-exception-caught
            continue
        if value is not None:
            fields[name] = value
    return fields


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
    # Model/routing policy comes from the run's session; task-specific limits
    # and tools are applied on top.
    settings_fields: dict[str, Any] = inherited_model_settings(session)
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
    parts = [
        f"It is now {now}, your working dir is '{working_dir}'.\n",
        _AGENT_CONTRACT + "\n\n",
        template_part(task, {**values, "task_dir": Path(folder).as_posix()}),
    ]
    call = child.add_user_message(parts)
    return {"call": call, "child_session_pk": child.model.pk}
