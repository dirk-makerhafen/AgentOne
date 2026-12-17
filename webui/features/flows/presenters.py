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


def _load_workflow_target(row):
    """The WorkflowDef a step row targets, or None (task/gate/broken/cycle-safe)."""
    from pathlib import Path

    from runtime.workflows.definitions import WorkflowDef
    from runtime.workflows.parser import load_definition

    card = row.get("card") or {}
    if card.get("kind") != "workflow" or not card.get("folder"):
        return None
    try:
        sub = load_definition(Path(card["folder"]))
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    if not isinstance(sub, WorkflowDef):
        return None
    sub.id = row.get("target") or card.get("id") or sub.id
    return sub


def definition_graph(
    definition, roots=None, step_rows: list[dict[str, Any]] | None = None, depth: int = 1
) -> dict[str, Any]:
    """Static graph model for the definition Graph pane (no run status).

    *depth* is how many workflow levels to expand: 1 shows only this
    workflow's steps (sub-workflows as single nodes), 2 also inlines their
    steps, and so on.  Expanded steps are flattened into the same graph with
    qualified ids (``verarbeite/schreibe``): entry steps inherit the parent
    step's dependencies, and consumers of an expanded step are rewired to
    its exit steps (the steps feeding the sub-workflow's outputs, else its
    sinks).  Expansion stops at tasks/gates, at *depth*, and where a
    sub-workflow would repeat an ancestor definition.

    Nodes reuse the resolved step rows from :func:`definition_steps`
    (canonical targets, cards, errors); edges are every dependency —
    explicit ``needs`` plus the implicit ones from input/map/when
    references — labelled with why the consumer waits.  ``outputs`` names
    the step (or input) each workflow output is collected from.
    """
    from runtime.workflows.definitions import WorkflowDef
    from runtime.workflows.steps import dependencies

    empty: dict[str, Any] = {"layers": [], "edges": [], "outputs": [], "nodes": [], "groups": [], "depth": depth}
    if not isinstance(definition, WorkflowDef):
        return empty
    max_depth = depth if isinstance(depth, int) and depth > 0 else 1

    nodes: dict[str, dict[str, Any]] = {}
    removed: set[str] = set()
    group_meta: dict[str, dict[str, Any]] = {}
    edge_kinds: dict[tuple[str, str], list[str]] = {}

    def add_edge(frm: str, to: str, kinds) -> None:
        if frm == to or not kinds:
            return
        bucket = edge_kinds.setdefault((frm, to), [])
        for kind in kinds:
            if kind not in bucket:
                bucket.append(kind)

    def output_refs(defn) -> tuple[list[str], dict[str, str]]:
        """(steps feeding outputs, {output name: local step id})."""
        from runtime.workflows import references

        refs: list[str] = []
        by_output: dict[str, str] = {}
        for name, binding in defn.outputs.items():
            try:
                ref = references.parse_reference(
                    references.single_expression(binding.from_expr, "output")
                )
            except Exception:  # pylint: disable=broad-exception-caught
                continue
            if ref.kind == "step":
                by_output[name] = ref.step_id
                if ref.step_id not in refs:
                    refs.append(ref.step_id)
        return refs, by_output

    def build(defn, rows, prefix: str, level: int, ancestors: tuple[str, ...]):
        """Register *defn*'s steps under *prefix*; return (entries, exits, reps)."""
        rows_by_id = {row["id"]: row for row in rows}
        known = set(rows_by_id)
        deps_by_id = dependencies(defn)
        reps: dict[str, dict[str, Any]] = {}

        for step in defn.steps:
            row = rows_by_id.get(step.id, {})
            card = row.get("card") or {}
            qid = f"{prefix}{step.id}"
            node = {
                **row,
                "id": qid,
                "label": step.id,
                "parent": prefix.rstrip("/"),
                "parent_label": prefix.rstrip("/").rsplit("/", 1)[-1],
                "depth": level,
                "title": (row.get("gate") or {}).get("title") or card.get("title") or row.get("target") or step.id,
                "status": card.get("status"),
                "scope_key": card.get("scope_key", ""),
                "can_expand": False,
                "deps": [],
                "dep_chips": [],
                "input_rows": [],
                "output_rows": [],
                "needs_title": "",
            }
            nodes[qid] = node
            sub = _load_workflow_target(row) if step.kind == "workflow" else None
            if sub is not None and sub.id not in ancestors:
                node["can_expand"] = True
                if level >= max_depth:
                    sub = None
            else:
                sub = None
            if sub is not None:
                group_meta[qid] = {
                    "id": qid,
                    "label": step.id,
                    "title": sub.title or sub.id,
                    "target": sub.id,
                    "depth": level,
                }
                sub_rows = definition_steps(sub, roots=roots)
                entries, exits, _sub_reps = build(sub, sub_rows, f"{qid}/", level + 1, (*ancestors, sub.id))
                reps[step.id] = {"entries": entries, "exits": exits, "expanded": True}
                removed.add(qid)
            else:
                reps[step.id] = {"entries": [qid], "exits": [qid], "expanded": False}

        for step in defn.steps:
            rep = reps[step.id]
            # IO columns for the node: explicit needs (rendered as one special
            # entry above the data inputs), the step's input bindings with
            # their source steps, and the target's declared outputs.
            node = nodes[f"{prefix}{step.id}"]
            row_card = (rows_by_id.get(step.id) or {}).get("card") or {}
            card_outputs = row_card.get("outputs") or []
            if step.kind == "gate":
                card_outputs = [
                    {"name": "decision", "type": "str"},
                    {"name": "comment", "type": "str"},
                ]
            node["output_rows"] = [
                {"name": str(out.get("name") or ""), "type": str(out.get("type") or "")}
                for out in card_outputs
                if out.get("name")
            ]
            node["input_rows"] = [
                {
                    "name": name,
                    "value": text_of(value, 200),
                    "from_label": ", ".join(sorted(_referenced_steps(value))),
                    "from_title": ", ".join(f"{prefix}{ref}" for ref in sorted(_referenced_steps(value))),
                }
                for name, value in step.inputs.items()
            ]
            node["needs_title"] = ", ".join(f"{prefix}{need}" for need in step.needs)
            for dep_id in sorted(deps_by_id.get(step.id, set()) & known):
                kinds = _edge_kinds(defn, step, dep_id)
                for src in reps[dep_id]["exits"]:
                    for dst in rep["entries"]:
                        add_edge(src, dst, kinds)

        entries_all = [
            entry
            for step in defn.steps
            if not (deps_by_id.get(step.id, set()) & known)
            for entry in reps[step.id]["entries"]
        ]
        out_refs, _by_output = output_refs(defn)
        exit_steps = [sid for sid in out_refs if sid in known]
        if not exit_steps:
            depended_on = set().union(*(deps_by_id.get(s.id, set()) for s in defn.steps)) if defn.steps else set()
            exit_steps = [s.id for s in defn.steps if s.id not in depended_on]
        exits_all = [exit_ for sid in exit_steps for exit_ in reps[sid]["exits"]]
        return entries_all, exits_all, reps

    _entries, _exits, root_reps = build(
        definition,
        step_rows if step_rows is not None else definition_steps(definition, roots=roots),
        "",
        1,
        (definition.id,) if definition.id else (),
    )

    final = [node for qid, node in nodes.items() if qid not in removed]
    final_ids = {node["id"] for node in final}
    edges: list[dict[str, Any]] = []
    incoming: dict[str, list[str]] = {node["id"]: [] for node in final}
    for (frm, to), kinds in edge_kinds.items():
        if frm not in final_ids or to not in final_ids:
            continue
        edges.append(
            {
                "from": frm,
                "to": to,
                "from_label": nodes[frm]["label"],
                "to_label": nodes[to]["label"],
                "kinds": kinds,
                "kind": next((kind for kind in _EDGE_PRIORITY if kind in kinds), "needs"),
            }
        )
        incoming[to].append(frm)
    for node in final:
        node["deps"] = list(incoming[node["id"]])
        node["dep_chips"] = [
            {"id": src, "label": nodes[src]["label"], "kinds": edge_kinds.get((src, node["id"]), [])}
            for src in incoming[node["id"]]
        ]

    # Longest-path layering over the flattened edges.
    layer_of: dict[str, int] = {}

    def layer(qid: str, trail: frozenset) -> int:
        if qid in layer_of:
            return layer_of[qid]
        if qid in trail:  # cycle (validation normally rejects these)
            return 0
        preds = [p for p in incoming.get(qid, []) if p not in trail]
        value = 1 + max((layer(p, trail | {qid}) for p in preds), default=-1)
        layer_of[qid] = value
        return value

    layers_map: dict[int, list[dict[str, Any]]] = {}
    for node in final:
        layers_map.setdefault(layer(node["id"], frozenset()), []).append(node)
    layers = [layers_map[index] for index in sorted(layers_map)]

    from runtime.workflows import references

    outputs: list[dict[str, Any]] = []
    for name, binding in definition.outputs.items():
        entry: dict[str, Any] = {
            "name": name,
            "type": binding.type,
            "from_step": "",
            "from_steps": [],
            "from_input": "",
        }
        try:
            ref = references.parse_reference(references.single_expression(binding.from_expr, "output"))
        except Exception:  # pylint: disable=broad-exception-caught
            ref = None
        if ref is not None and ref.kind == "step" and ref.step_id in root_reps:
            exits = root_reps[ref.step_id]["exits"]
            entry["from_steps"] = exits
            entry["from_step"] = exits[0] if exits else ref.step_id
        elif ref is not None and ref.kind == "input":
            entry["from_input"] = ref.name
        outputs.append(entry)

    # One box per expanded sub-workflow step, outermost first; node_ids are
    # all flattened descendants (the page script draws the bounding box).
    groups = [
        {**meta, "node_ids": [node["id"] for node in final if node["id"].startswith(f"{meta['id']}/")]}
        for meta in sorted(group_meta.values(), key=lambda item: item["depth"])
    ]
    groups = [group for group in groups if group["node_ids"]]

    return {
        "layers": layers,
        "edges": edges,
        "outputs": outputs,
        "nodes": final,
        "groups": groups,
        "depth": max_depth,
    }

def definition_layers(definition, roots=None, depth: int = 1) -> tuple[list[list[dict[str, Any]]], list[dict[str, Any]]]:
    """Static graph of a workflow definition (no run status), layers + step specs."""
    graph = definition_graph(definition, roots=roots, depth=depth)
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
