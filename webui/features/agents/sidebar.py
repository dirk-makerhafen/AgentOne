from runtime.observable_queries.agents import AgentObservables


def build_sidebar_context(request, project_id, ctx):
    observations = AgentObservables()
    result = (
        observations.by_parent_project(project_id, archived=False)
        if project_id is not None
        else observations.root(archived=False)
    )
    ctx["sidebar_agents"] = list(result.rows)
    # Rows render their parent agent's name as well, which is not in the list
    # scope; the bare model key covers every agent write.
    ctx["sidebar_observable_keys"] = tuple(
        dict.fromkeys((*result.keys, "AgentModel", "Project.root"))
    )


def sidebar_keys(context):
    return context.get("sidebar_observable_keys", ("AgentModel", "Project.root"))


def register_sidebar_component():
    from webui.core.components import register_section_sidebar

    register_section_sidebar("agents", sidebar_keys)
