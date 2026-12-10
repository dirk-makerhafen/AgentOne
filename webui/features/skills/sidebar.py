from runtime.observable_queries.agents import SkillObservables


def build_sidebar_context(request, project_id, ctx):
    show_archived = request.GET.get("archived") == "1"
    observations = SkillObservables()
    result = (
        observations.by_parent_project(project_id, archived=show_archived)
        if project_id is not None
        else observations.root(archived=show_archived)
    )
    ctx["sidebar_skills"] = list(result.rows)
    ctx["show_archived"] = show_archived
    # Rows render the parent agent / parent skill / project names.
    ctx["sidebar_observable_keys"] = tuple(
        dict.fromkeys((*result.keys, "SkillModel", "AgentModel", "Project"))
    )


def sidebar_keys(context):
    return context.get(
        "sidebar_observable_keys", ("SkillModel", "AgentModel", "Project")
    )


def register_sidebar_component():
    from webui.core.components import register_section_sidebar

    register_section_sidebar("skills", sidebar_keys)
