from runtime.observable_queries.structure import ProjectObservables


def build_sidebar_context(request, project_id, ctx):
    result = ProjectObservables().root()
    ctx["sidebar_projects"] = list(result.rows)
    ctx["sidebar_observable_keys"] = result.keys


def sidebar_keys(context):
    return context.get("sidebar_observable_keys", ("Project.root",))


def register_sidebar_component():
    from webui.core.components import register_section_sidebar

    register_section_sidebar("projects", sidebar_keys)
