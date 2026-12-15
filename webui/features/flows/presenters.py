"""Display shaping for the Flows UI: plain dicts for the templates.

The run model (``runtime.workflows.inspect``) says *what* happened; this module
says how it is labelled and coloured.  Status names are the same everywhere
(``done``, ``failed``, ``waiting``, ...), so the CSS class is the status itself.
"""
from __future__ import annotations

import json
from typing import Any

import yaml
from django.utils import timezone

from runtime.workflows.inspect import ENDED, RunView, StepView, detail_status

_LABELS = {
    "done": "done",
    "failed": "failed",
    "skipped": "skipped",
    "stopped": "stopped",
    "waiting": "needs you",
    "paused": "paused",
    "running": "running",
    "queued": "queued",
    "pending": "pending",
}
_TEXT_LIMIT = 4000
_SUMMARY_LIMIT = 300


def status_label(status: str) -> str:
    return _LABELS.get(status, status or "unknown")


def text_of(value: Any, limit: int = _TEXT_LIMIT) -> str:
    """A value as readable text, cut to *limit* characters."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, indent=2, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    return text[:limit] + "\n… (truncated)"


def duration_text(started, ended=None) -> str:
    if started is None:
        return ""
    end = ended or timezone.now()
    seconds = max(int((end - started).total_seconds()), 0)
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def percent(done: int, total: int) -> int:
    if not total:
        return 0
    return min(100, int(round(100 * done / total)))


def node(step_id: str, step: StepView | None, definition_steps: dict[str, Any] | None = None) -> dict[str, Any]:
    """One box of the step graph (run status when *step* is given)."""
    spec = (definition_steps or {}).get(step_id, {})
    status = step.status if step else ""
    kind = step.kind if step else spec.get("kind", "task")
    target = (step.target if step else spec.get("target", "")) or ""
    return {
        "id": step_id,
        "kind": kind,
        "target": "" if kind == "gate" else target,
        "status": status,
        "status_label": status_label(status) if status else "",
        "needs": (step.needs if step else spec.get("needs", [])),
        "when": (step.when if step else spec.get("when")),
        "is_map": (step.is_map if step else spec.get("map", False)),
        "active": status in ("waiting", "paused", "running", "queued"),
    }


def _item(item) -> dict[str, Any]:
    return {
        "pk": item.pk,
        "index": item.index + 1,
        "status": item.status,
        "status_label": status_label(item.status),
        "error": item.error or "",
        "output": text_of((item.result or {}).get("output"), _SUMMARY_LIMIT),
    }


def _primary_output(outputs: dict[str, Any]) -> str:
    """The value a step is best summarised by: its result, else its decision."""
    for key in ("result", "decision"):
        if key in outputs:
            return text_of(outputs[key], _SUMMARY_LIMIT)
    return ""


def step_dict(step: StepView) -> dict[str, Any]:
    result = step.result or {}
    outputs = result.get("outputs") or {}
    gate = None
    if step.gate is not None:
        gate = {
            "call_pk": step.gate.call_pk,
            "status": step.gate.status,
            "question": step.gate.question,
            "options": step.gate.options,
            "allow_free_text": step.gate.allow_free_text,
            "answerable": step.gate.status == "waiting",
        }
    return {
        "id": step.id,
        "kind": step.kind,
        "kind_label": {"gate": "decision", "workflow": "workflow"}.get(step.kind, "task"),
        "target": step.target,
        "status": step.status,
        "status_label": status_label(step.status),
        "when": step.when,
        "needs": step.needs,
        "is_map": step.is_map,
        "as_name": step.as_name,
        "items": [_item(item) for item in step.items],
        "item_done": sum(1 for item in step.items if item.status in ENDED),
        "item_total": len(step.items),
        "error": step.error or "",
        "ok": result.get("ok") if result else None,
        "output": _primary_output(outputs),
        "result_text": text_of(result),
        "stdout": text_of(result.get("stdout"), 1500),
        "stderr": text_of(result.get("stderr"), 1500),
        "child_session_pk": step.child_session_pk,
        "gate": gate,
        "open": step.status in ("failed", "waiting", "running", "paused", "stopped"),
        "duration": duration_text(step.started_at, step.ended_at) if step.status in ENDED else "",
    }


def run_dict(view: RunView) -> dict[str, Any]:
    ended = view.status in ENDED
    steps = {step.id: step for step in view.steps}
    result = view.result or {}
    outputs = result.get("outputs") or {}
    return {
        "pk": view.pk,
        "title": view.title,
        "definition_id": view.definition_id,
        "kind": view.kind,
        "status": view.status,
        "status_label": status_label(view.status),
        "paused": view.paused,
        "ended": ended,
        "can_pause": not ended and not view.paused,
        "can_resume": not ended and view.paused,
        "can_stop": not ended,
        "done": view.done,
        "total": view.total,
        "percent": percent(view.done, view.total),
        "started": view.created_at,
        "duration": duration_text(view.created_at, view.ended_at),
        "session_pk": view.session_pk,
        "inputs": [{"name": key, "value": text_of(value, _SUMMARY_LIMIT)} for key, value in view.inputs.items()],
        "outputs": [{"name": key, "value": text_of(value)} for key, value in outputs.items()],
        "failed_steps": result.get("failed_steps", []),
        "error": result.get("error") or "",
        "result_ok": result.get("ok"),
        "layers": [[node(sid, steps.get(sid)) for sid in layer] for layer in view.layers],
        "steps": [step_dict(step) for step in view.steps],
        "single_task": view.kind == "task",
    }


def _referenced_steps(values) -> set[str]:
    """Step ids referenced by ``{{ steps.… }}`` templates in *values*."""
    from runtime.workflows import references

    found: set[str] = set()
    for expression in references.template_references(values):
        try:
            ref = references.parse_reference(expression)
        except references.ReferenceError:
            continue
        if ref.kind == "step":
            found.add(ref.step_id)
    return found


def _edge_kinds(definition, step, dep: str) -> list[str]:
    """Why *step* depends on *dep*: needs / map / when / data, in that order."""
    from runtime.workflows import expressions, references

    kinds: list[str] = []
    if dep in step.needs:
        kinds.append("needs")
    if step.map_template and dep in _referenced_steps(step.map_template):
        kinds.append("map")
    if step.when:
        try:
            inner = references.single_expression(step.when, "when")
            whens = {path.split(".")[1] for path in expressions.references(inner) if path.startswith("steps.")}
        except Exception:  # pylint: disable=broad-exception-caught
            whens = set()
        if dep in whens:
            kinds.append("when")
    if dep in _referenced_steps(list(step.inputs.values())):
        kinds.append("data")
    return kinds


_EDGE_PRIORITY = ("data", "map", "when", "needs")


def definition_graph(definition, roots=None, step_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Static graph model for the definition Graph pane (no run status).

    Nodes reuse the resolved step rows from :func:`definition_steps` (canonical
    targets, cards, errors); edges are every dependency — explicit ``needs``
    plus the implicit ones from input/map/when references — labelled with why
    the consumer waits.  ``outputs`` names the step (or input) each workflow
    output is collected from, for the debugging list under the graph.
    """
    from runtime.workflows.catalog import graph_layers
    from runtime.workflows.definitions import WorkflowDef
    from runtime.workflows.steps import dependencies

    empty: dict[str, Any] = {"layers": [], "edges": [], "outputs": [], "nodes": []}
    if not isinstance(definition, WorkflowDef):
        return empty
    rows_by_id = {row["id"]: row for row in (step_rows if step_rows is not None else definition_steps(definition, roots=roots))}
    known = set(rows_by_id)
    deps_by_id = dependencies(definition)

    nodes: dict[str, dict[str, Any]] = {}
    for step in definition.steps:
        row = rows_by_id.get(step.id, {})
        card = row.get("card") or {}
        deps = sorted(deps_by_id.get(step.id, set()) & known)
        nodes[step.id] = {
            **row,
            "title": (row.get("gate") or {}).get("title") or card.get("title") or row.get("target") or step.id,
            "status": card.get("status"),
            "scope_key": card.get("scope_key", ""),
            "dep_kinds": {dep: _edge_kinds(definition, step, dep) for dep in deps},
            "deps": deps,
        }

    edges: list[dict[str, Any]] = []
    for step in definition.steps:
        for dep in nodes[step.id]["dep_kinds"]:
            kinds = nodes[step.id]["dep_kinds"][dep]
            edges.append(
                {
                    "from": dep,
                    "to": step.id,
                    "kinds": kinds,
                    "kind": next((kind for kind in _EDGE_PRIORITY if kind in kinds), "needs"),
                }
            )

    from runtime.workflows import references

    outputs: list[dict[str, Any]] = []
    for name, binding in definition.outputs.items():
        entry: dict[str, Any] = {"name": name, "type": binding.type, "from_step": "", "from_input": ""}
        try:
            ref = references.parse_reference(references.single_expression(binding.from_expr, "output"))
        except Exception:  # pylint: disable=broad-exception-caught
            ref = None
        if ref is not None and ref.kind == "step":
            entry["from_step"] = ref.step_id
        elif ref is not None and ref.kind == "input":
            entry["from_input"] = ref.name
        outputs.append(entry)

    return {
        "layers": [[nodes[sid] for sid in layer] for layer in graph_layers(definition)],
        "edges": edges,
        "outputs": outputs,
        "nodes": [nodes[step.id] for step in definition.steps],
    }


def definition_layers(definition, roots=None) -> tuple[list[list[dict[str, Any]]], list[dict[str, Any]]]:
    """Static graph of a workflow definition (no run status), layers + step specs."""
    graph = definition_graph(definition, roots=roots)
    steps = [
        {
            "id": item["id"],
            "kind": item["kind"],
            "target": item["target"],
            "needs": item["needs"],
            "when": item["when"],
            "map": item["is_map"],
        }
        for item in graph["nodes"]
    ]
    return graph["layers"], steps


def _definition_file(info) -> str:
    for name in ("task.md", "workflow.md"):
        if (info.folder / name).is_file():
            return name
    return ""


def definition_steps(definition, roots=None) -> list[dict[str, Any]]:
    """One row per workflow step, with its resolved target definition.

    The row reuses the catalog card shape (title, description, inputs/outputs,
    validation status) so a workflow's steps read like the definitions overview.
    """
    from runtime.workflows import catalog
    from runtime.workflows.definitions import WorkflowDef
    from runtime.workflows.validate import target_candidates

    if not isinstance(definition, WorkflowDef):
        return []
    rows: list[dict[str, Any]] = []
    for step in definition.steps:
        row: dict[str, Any] = {
            "id": step.id,
            "kind": step.kind,
            "kind_label": {"gate": "Decision", "workflow": "Workflow"}.get(step.kind, "Task"),
            "kind_class": step.kind if step.kind in ("gate", "workflow") else "task",
            "target": step.target or "",
            "inputs": list(step.inputs),
            "needs": list(step.needs),
            "when": step.when or "",
            "is_map": step.is_map,
            "as_name": step.as_name or "",
            "concurrency": step.concurrency,
            "retry_attempts": step.retry.attempts,
            "on_error": step.on_error if step.on_error != "fail" else "",
            "gate": _gate_dict(step.gate) if step.gate is not None else None,
            "card": None,
            "error": "",
        }
        if step.kind != "gate":
            # Resolve exactly like the validator (and ``manage.py workflow
            # validate``): a bare name is tried as-is first, then relative
            # to the containing workflow (``<workflow id>/<name>``).
            info = None
            for candidate in target_candidates(definition, step.target or ""):
                try:
                    info = catalog.find(candidate, roots=roots)
                except Exception:  # pylint: disable=broad-exception-caught
                    continue
                break
            if info is None:
                row["error"] = f"Definition {step.target!r} was not found."
            else:
                # Canonical absolute id, as validation rewrites step.target.
                row["target"] = info.id
                row["card"] = definition_card(info)
        rows.append(row)
    return rows


def _gate_dict(gate) -> dict[str, Any]:
    return {
        "title": gate.title,
        "instructions": gate.instructions,
        "actions": [
            {"id": action.id, "label": action.label, "description": action.description}
            for action in gate.actions
        ],
        "allow_free_text": gate.allow_free_text,
    }


def definition_body(definition) -> dict[str, str]:
    """The prose (workflow/prompt/agent) or script body, for the view pane."""
    from runtime.workflows.definitions import WorkflowDef

    body = (definition.body or "").strip()
    if isinstance(definition, WorkflowDef):
        return {"mode": "markdown", "text": _without_steps_fence(body)}
    if definition.type in ("prompt", "agent"):
        return {"mode": "markdown", "text": body}
    return {"mode": "code", "text": body}


def _without_steps_fence(body: str) -> str:
    """Drop the fenced YAML block that declares the steps (shown as rows)."""
    kept: list[str] = []
    block: list[str] | None = None
    opener = ""
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        if block is None:
            if stripped.startswith("```") or stripped.startswith("~~~"):
                block = []
                opener = line
            else:
                kept.append(line)
            continue
        if stripped.startswith("```") or stripped.startswith("~~~"):
            content = "".join(block)
            if not _is_steps_block(content):
                kept.append(opener)
                kept.extend(block)
                kept.append(line)
            block = None
            opener = ""
            continue
        block.append(line)
    if block is not None:
        kept.append(opener)
        kept.extend(block)
    return "".join(kept).strip()


def _is_steps_block(content: str) -> bool:
    try:
        data = yaml.safe_load(content)
    except Exception:  # pylint: disable=broad-exception-caught
        return False
    return isinstance(data, dict) and "steps" in data


def definition_status(info) -> dict[str, Any]:
    """Validation state for the card symbol and the detail page banner."""
    warnings = list(info.warnings)
    if info.error:
        return {
            "state": "error",
            "symbol": "✕",
            "label": "Invalid",
            "detail": info.error,
            "errors": [info.error],
            "warnings": warnings,
        }
    if warnings:
        count = len(warnings)
        return {
            "state": "warning",
            "symbol": "!",
            "label": f"{count} warning{'s' if count != 1 else ''}",
            "detail": " · ".join(warnings),
            "errors": [],
            "warnings": warnings,
        }
    return {
        "state": "ok",
        "symbol": "✓",
        "label": "Valid",
        "detail": "Parses and validates.",
        "errors": [],
        "warnings": [],
    }


def definition_card(info) -> dict[str, Any]:
    if info.kind == "workflow":
        kind_label = "Workflow"
    else:
        kind_label = f"Task · {info.type or 'task'}"
    return {
        "id": info.id,
        "title": info.title or info.id,
        "description": info.description,
        "kind": info.kind,
        "kind_label": kind_label,
        "scope": info.scope,
        "scope_key": info.scope_key,
        "scope_label": info.scope_label,
        "scope_path": info.scope_path,
        "project_id": info.project_id,
        "project_name": info.project_name,
        "workspace_id": info.workspace_id,
        "workspace_name": info.workspace_name,
        "folder": info.folder.as_posix(),
        "file": _definition_file(info),
        "editable": info.editable,
        "error": info.error or "",
        "warnings": info.warnings,
        "status": definition_status(info),
        "step_count": info.step_count,
        "inputs": info.inputs,
        "outputs": info.outputs,
    }


def run_summary(root, summary: dict[str, int], paused: bool) -> dict[str, Any]:
    """One row of the run list, from the root call and its grouped counts."""
    from server.models.enums.task_enums import TaskCallStatus

    ended = root.status == TaskCallStatus.ENDED
    if ended:
        status = detail_status(root.status_detail)
    elif paused:
        status = "paused"
    elif summary.get("waiting"):
        status = "waiting"
    elif summary.get("running"):
        status = "running"
    else:
        status = "queued"
    done = summary.get("done", 0)
    total = summary.get("total", 0)
    return {
        "pk": root.pk,
        "definition_id": root.task_definition.name if root.task_definition_id else "",
        "status": status,
        "status_label": status_label(status),
        "ended": ended,
        "paused": paused,
        "can_pause": not ended and not paused,
        "can_resume": not ended and paused,
        "can_stop": not ended,
        "done": done,
        "total": total,
        "percent": percent(done, total),
        "waiting": summary.get("waiting", 0),
        "started": root.created_at,
        "duration": duration_text(root.created_at, root.ended_at),
        "session_pk": root.session_id,
    }
