from runtime.observable_queries.structure import WorkspaceObservables
from webui.features.workspaces.sidebar_helper import build_workspace_tree


def build_sidebar_context(request, project_id, ctx):
    result = WorkspaceObservables().all()
    ctx["sidebar_workspaces"] = build_workspace_tree(list(result.rows))
    ctx["sidebar_observable_keys"] = result.keys


def sidebar_keys(context):
    return context.get("sidebar_observable_keys", ("WorkspaceModel",))


def register_sidebar_component():
    from webui.core.components import register_section_sidebar

    register_section_sidebar("workspaces", sidebar_keys)
