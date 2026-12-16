"""Flows: workflow definitions (create, edit, run) and workflow runs (inspect, control).

A definition is a ``task.md`` or ``workflow.md`` file; editing validates the
source first, so a saved definition always parses.  A run is a root call in its
own session; pause, resume, stop and re-run act on that session and call.
"""
from __future__ import annotations

import json
from urllib.parse import urlencode

from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from runtime.observable_queries.flows import FlowObservables
from runtime.workflows import catalog, runs
from runtime.workflows import inspect as flow_inspect
from runtime.workflows import validate
from runtime.workflows.errors import DefinitionError, WorkflowValidationError
from runtime.workflows.parser import load_definition
from server.models.enums.task_enums import TaskCallStatus
from server.models.sessions.session import SessionModel
from server.models.tasks.agent_task_call import AgentTaskCall
from webui.core.components import render_fragment
from webui.core.layout import render_page
from webui.features.flows import presenters

FLASH_KEY = "flows_flash"
STATES = ("active", "finished", "all")
_RUN_LIST_LIMIT = 200


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _flash(request, text: str, *, error: bool = False) -> None:
    request.session[FLASH_KEY] = {"text": text, "error": error}


def _pop_flash(request) -> dict | None:
    return request.session.pop(FLASH_KEY, None)


def _definition_or_404(definition_id: str, scope_key: str | None = None):
    roots = catalog.search_roots(database=True)
    try:
        validate.validate_definition_id(definition_id)
        if scope_key:
            root = catalog.root_by_key(scope_key, database=True)
            if root is None:
                raise Http404(f"unknown definition scope {scope_key!r}")
            return catalog.find_in_root(definition_id, root, roots=roots)
        return catalog.find(definition_id, database=True, roots=roots)
    except (DefinitionError, WorkflowValidationError) as exc:
        raise Http404(str(exc)) from exc


def _definition_url(definition_id: str, scope_key: str | None = None) -> str:
    url = reverse("webui:flow_definition", args=[definition_id])
    return f"{url}?{urlencode({'scope': scope_key})}" if scope_key else url


def _scope_options() -> list[dict]:
    """Scopes a new definition can be written to, in display order."""
    return [
        {"key": root.key, "label": root.label, "path": root.path.as_posix()}
        for root in catalog.editable_roots(database=True)
    ]


def _selected_root(scope_key: str | None):
    """The requested editable root, falling back to the user scope."""
    key = (scope_key or "user").strip() or "user"
    root = catalog.root_by_key(key, database=True)
    if root is None or not root.editable:
        root = catalog.root_by_key("user", database=True)
    return root


def _run_root_or_404(run_id: int) -> AgentTaskCall:
    from server.models.enums.task_enums import TaskExecutionMode

    return get_object_or_404(
        AgentTaskCall.objects.select_related("task_definition", "session"),
        pk=run_id,
        parent_taskrun__isnull=True,
        task_definition_version__task_execution_mode__in=(
            str(TaskExecutionMode.WORKFLOW),
            str(TaskExecutionMode.WORKFLOW_TASK),
        ),
    )


def _runs_context(request) -> dict:
    state = request.GET.get("state", "active")
    if state not in STATES:
        state = "active"
    observed = FlowObservables()
    rows = list(observed.runs(limit=_RUN_LIST_LIMIT).rows)
    summaries = observed.run_summaries([row.pk for row in rows]).value
    paused = set(
        SessionModel.objects.filter(pk__in=[row.session_id for row in rows], is_paused=True)
        .values_list("pk", flat=True)
    )
    all_runs = [
        presenters.run_summary(row, summaries.get(row.pk, {}), row.session_id in paused)
        for row in rows
    ]
    active = [run for run in all_runs if not run["ended"]]
    finished = [run for run in all_runs if run["ended"]]
    shown = {"active": active, "finished": finished, "all": all_runs}[state]
    return {
        "runs": shown,
        "state": state,
        "counts": {"active": len(active), "finished": len(finished), "all": len(all_runs)},
        "live_keys": ["AgentTaskCall", "SessionModel"],
    }


def _inputs_from_post(fields: list[dict], post) -> dict:
    values: dict = {}
    for field in fields:
        name = field["name"]
        raw = (post.get(name) or "").strip()
        if field["boolean"]:
            if raw in ("true", "false"):
                values[name] = raw == "true"
            continue
        if field["type"].startswith("list["):
            items = [line.strip() for line in (post.get(name) or "").splitlines() if line.strip()]
            if items:
                values[name] = items
            continue
        if field["type"] == "json":
            if raw:
                try:
                    values[name] = json.loads(raw)
                except ValueError as exc:
                    raise WorkflowValidationError(f"input {name!r} is not valid JSON") from exc
            continue
        if raw:
            values[name] = raw
    return values


def _render_definition(request, info, *, source: str, error: str = ""):
    steps: list = []
    graph: dict = {"layers": [], "edges": [], "outputs": [], "nodes": []}
    body: dict | None = None
    definition_error = info.error or ""
    try:
        definition = load_definition(info.folder)
        # Root-relative id is authoritative (see catalog.describe); step
        # targets are resolved relative to it by the validator/presenter.
        definition.id = info.id
    except Exception:  # pylint: disable=broad-exception-caught
        definition = None
    raw_depth = request.GET.get("depth", "1")
    if raw_depth == "all":
        graph_depth, graph_depth_label = 99, "all"
    else:
        try:
            graph_depth = max(1, int(raw_depth))
        except (TypeError, ValueError):
            graph_depth = 1
        graph_depth_label = str(graph_depth)
    if definition is not None:
        roots = catalog.search_roots(database=True)
        steps = presenters.definition_steps(definition, roots)
        graph = presenters.definition_graph(definition, roots, step_rows=steps, depth=graph_depth)
        body = presenters.definition_body(definition)
    mode = request.GET.get("mode", "")
    start_mode = "view"
    if error or definition is None or mode == "source":
        start_mode = "source"
    elif mode == "graph" and graph["layers"]:
        start_mode = "graph"
    observed = FlowObservables()
    recent = observed.runs_of(info.id, limit=10).rows
    summaries = observed.run_summaries([row.pk for row in recent]).value
    context = {
        "info": presenters.definition_card(info),
        "status": presenters.definition_status(info),
        "source": source,
        "error": error,
        "definition_error": definition_error,
        "start_mode": start_mode,
        "inputs": info.inputs,
        "body": body,
        "steps": steps,
        "graph": graph,
        "graph_depth_options": [
            {"value": value, "label": label, "active": value == graph_depth_label}
            for value, label in (("1", "1"), ("2", "2"), ("3", "3"), ("all", "All"))
        ],
        "recent_runs": [
            presenters.run_summary(row, summaries.get(row.pk, {}), False) for row in recent
        ],
        "flash": _pop_flash(request),
        "live_keys": ["AgentTaskCall", "SessionModel"],
    }
    return render_page(request, "flows", "flows/definition.html", context)


def _template_sources() -> dict[str, str]:
    """Every starter template, keyed by task type or ``workflow``."""
    sources = {
        value: catalog.template_source(catalog.KIND_TASK, value) for value in catalog.TASK_TYPES
    }
    sources[catalog.KIND_WORKFLOW] = catalog.template_source(catalog.KIND_WORKFLOW)
    return sources


def _new_context(
    *, domain: str, name: str, kind: str, task_type: str, source: str, error: str = "", scope_key: str = "user"
) -> dict:
    options = _scope_options()
    scope_path = next((option["path"] for option in options if option["key"] == scope_key), "")
    return {
        "domain": domain,
        "name": name,
        "kind": kind,
        "task_type": task_type,
        "source": source,
        "error": error,
        "scope_key": scope_key,
        "scope_options": options,
        "scope_path": scope_path,
        "task_types": catalog.TASK_TYPES,
        "templates": _template_sources(),
    }


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------

def flows(request):
    context = {"flash": _pop_flash(request), "live_url": reverse("webui:flow_runs")}
    context.update(_runs_context(request))
    return render_page(request, "flows", "flows/list.html", context)


def flow_runs(request):
    """Live run list (htmx fragment); a direct visit gets the full page."""
    if request.headers.get("HX-Request") != "true":
        return flows(request)
    return render_fragment(request, "flows/parts/runs.html", _runs_context(request))


def run_detail(request, run_id: int):
    view = flow_inspect.load_run(run_id)
    if view is None:
        raise Http404("run not found")
    context = {
        "run": presenters.run_dict(view),
        "flash": _pop_flash(request),
        "body_url": reverse("webui:flow_run_body", args=[run_id]),
        "body_keys": [f"AgentTaskCall:{run_id}", f"SessionModel:{view.session_pk}"],
    }
    return render_page(request, "flows", "flows/run.html", context, active_id=run_id)


def run_body(request, run_id: int):
    """Live run body (htmx fragment): status, controls, graph and steps."""
    if request.headers.get("HX-Request") != "true":
        return run_detail(request, run_id)
    view = flow_inspect.load_run(run_id)
    if view is None:
        raise Http404("run not found")
    keys = (f"AgentTaskCall:{run_id}", f"SessionModel:{view.session_pk}")
    context = {
        "run": presenters.run_dict(view),
        "body_url": reverse("webui:flow_run_body", args=[run_id]),
        "body_keys": keys,
    }
    return render_fragment(request, "flows/parts/run_body.html", context, keys=keys)


@require_POST
def run_action(request, run_id: int, action: str):
    root = _run_root_or_404(run_id)
    ended = root.status == TaskCallStatus.ENDED
    paused = bool(root.session.is_paused)
    if action == "pause":
        if ended or paused:
            _flash(request, "This run cannot be paused now.", error=True)
        else:
            runs.pause_run(root)
            _flash(request, "Paused. Running steps finish; nothing new starts until you resume.")
    elif action == "resume":
        if ended or not paused:
            _flash(request, "This run is not paused.", error=True)
        else:
            runs.resume_run(root)
            _flash(request, "Resumed.")
    elif action == "stop":
        if ended:
            _flash(request, "This run has already ended.", error=True)
        else:
            stopped = runs.stop_run(root)
            _flash(request, f"Stopped. {stopped} call{'s' if stopped != 1 else ''} cancelled.")
    elif action == "rerun":
        try:
            new_root = runs.rerun(root)
        except (runs.RunError, DefinitionError, WorkflowValidationError) as exc:
            _flash(request, f"Could not start again: {exc}", error=True)
            return redirect("webui:flow_run", run_id=run_id)
        return redirect("webui:flow_run", run_id=new_root.pk)
    else:
        raise Http404("unknown run action")
    return redirect("webui:flow_run", run_id=run_id)


@require_POST
def gate_answer(request, run_id: int, call_id: int):
    _run_root_or_404(run_id)
    gate = get_object_or_404(AgentTaskCall, pk=call_id, session_root_task_id=run_id)
    ok, reason = runs.answer_gate(
        gate.pk,
        label=request.POST.get("label", ""),
        text=request.POST.get("text", ""),
    )
    if not ok:
        _flash(request, reason, error=True)
    return redirect("webui:flow_run", run_id=run_id)


# ---------------------------------------------------------------------------
# definitions
# ---------------------------------------------------------------------------

def definitions(request):
    groups = [
        {
            "root": group.root,
            "cards": [presenters.definition_card(info) for info in group.definitions],
        }
        for group in catalog.list_groups(database=True)
    ]
    return render_page(
        request,
        "flows",
        "flows/definitions.html",
        {"groups": groups, "flash": _pop_flash(request)},
    )


def definition_new(request):
    if request.method == "POST":
        domain = request.POST.get("domain", "").strip()
        name = request.POST.get("name", "").strip()
        source = request.POST.get("source", "")
        kind = catalog.kind_from_source(source)
        task_type = request.POST.get("task_type", "script")
        root = _selected_root(request.POST.get("scope"))
        try:
            definition_id = catalog.create_definition(
                domain,
                name,
                kind,
                source,
                root=root,
                roots=catalog.search_roots(database=True),
            )
        except (WorkflowValidationError, DefinitionError) as exc:
            context = _new_context(
                domain=domain,
                name=name,
                kind=kind,
                task_type=task_type,
                source=source,
                error=str(exc),
                scope_key=root.key,
            )
            return render_page(request, "flows", "flows/definition_new.html", context)
        _flash(request, f"Created {definition_id}.")
        return redirect(_definition_url(definition_id, root.key))

    kind = request.GET.get("kind", catalog.KIND_WORKFLOW)
    if kind not in (catalog.KIND_TASK, catalog.KIND_WORKFLOW):
        kind = catalog.KIND_WORKFLOW
    task_type = request.GET.get("type", "script")
    if task_type not in catalog.TASK_TYPES:
        task_type = "script"
    root = _selected_root(request.GET.get("scope"))
    source = catalog.template_source(kind, task_type)
    context = _new_context(
        domain="", name="", kind=kind, task_type=task_type, source=source, scope_key=root.key
    )
    return render_page(request, "flows", "flows/definition_new.html", context)


def definition_detail(request, definition_id: str):
    info = _definition_or_404(definition_id, request.GET.get("scope"))
    return _render_definition(request, info, source=catalog.read_source(info.folder))


@require_POST
def definition_save(request, definition_id: str):
    info = _definition_or_404(definition_id, request.POST.get("scope"))
    if not info.editable:
        _flash(request, "This definition is read-only here.", error=True)
        return redirect(_definition_url(definition_id, info.scope_key))
    source = request.POST.get("source", "")
    root = catalog.root_by_key(info.scope_key, database=True)
    try:
        catalog.save_definition(
            definition_id,
            catalog.kind_from_source(source),
            source,
            root=root,
            roots=catalog.search_roots(database=True),
        )
    except (WorkflowValidationError, DefinitionError) as exc:
        return _render_definition(request, info, source=source, error=str(exc))
    _flash(request, "Saved.")
    return redirect(_definition_url(definition_id, info.scope_key))


@require_POST
def definition_run(request, definition_id: str):
    info = _definition_or_404(definition_id, request.POST.get("scope"))
    try:
        inputs = _inputs_from_post(info.inputs, request.POST)
        workspace = None
        project = None
        if info.scope == "workspace":
            from server.models.workspace import WorkspaceModel

            workspace = WorkspaceModel.objects.filter(pk=info.workspace_id).first()
            if workspace is None:
                raise runs.RunError("the owning workspace no longer exists")
        elif info.scope == "project":
            from server.models.project import Project

            project = Project.objects.filter(pk=info.project_id).first()
            if project is None:
                raise runs.RunError("the owning project no longer exists")
        root = runs.start_run(
            definition_id,
            inputs,
            workspace=workspace,
            project=project,
            definition_path=info.folder.as_posix(),
        )
    except (WorkflowValidationError, DefinitionError, runs.RunError) as exc:
        _flash(request, f"Could not start: {exc}", error=True)
        return redirect(_definition_url(definition_id, info.scope_key))
    return redirect("webui:flow_run", run_id=root.pk)
