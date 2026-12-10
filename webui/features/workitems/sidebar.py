from runtime.observable_queries.structure import ProjectObservables
from runtime.observable_queries.work import WorkItemObservables
from server.models.workitems.enums import WorkItemStatus


def build_sidebar_context(request, project_id, ctx):
    raw_project = request.GET.get("project", "")
    selected_project = int(raw_project) if raw_project.isdigit() else project_id

    observations = WorkItemObservables()
    # The sidebar shows every status (the counts include terminal ones).
    result = (
        observations.by_project(selected_project, terminal=True)
        if selected_project is not None
        else observations.root(terminal=True)
    )
    items = list(result.rows[:400])
    counts = {value: 0 for value, _ in WorkItemStatus.choices}
    for item in items:
        counts[item.status] = counts.get(item.status, 0) + 1
    ctx.update(
        {
            "sidebar_workitems": items,
            "sidebar_workitem_counts": counts,
            "sidebar_workitem_columns": [
                {"value": value, "label": label, "count": counts.get(value, 0)}
                for value, label in WorkItemStatus.choices
            ],
            "projects": list(ProjectObservables().root().rows),
            "selected_project": selected_project,
            "terminal_count": counts.get(WorkItemStatus.DONE, 0) + counts.get(WorkItemStatus.CANCELLED, 0),
        }
    )
    # Rows render the assigned agent's name; the selector renders every project.
    ctx["sidebar_observable_keys"] = tuple(
        dict.fromkeys((*result.keys, "AgentModel", "Project"))
    )


def sidebar_keys(context):
    return context.get(
        "sidebar_observable_keys", ("WorkItem", "Project", "AgentModel")
    )


def register_sidebar_component():
    from webui.core.components import register_section_sidebar

    register_section_sidebar("workitems", sidebar_keys)
