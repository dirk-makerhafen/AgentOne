from runtime.observable_queries.agents import AgentObservables

#: Visibilities hidden by default in the agents sidebar (template renders
#: them with ``hidden``; the "Show hidden" checkbox reveals them client-side,
#: so no observable filter is needed for this rarely-changing list).
HIDDEN_VISIBILITIES = ("internal", "mixin")


def _resolved_visibility(agent) -> str:
    """Resolved visibility (extends chain, mixins don't propagate), else ``user``."""
    version = agent.latest_agent_version
    if version is None:
        return "user"
    try:
        return version.resolve_property("visibility") or "user"
    except Exception:  # pylint: disable=broad-exception-caught
        return "user"


def annotate_agent_visibility(rows) -> int:
    """Set ``sidebar_visibility``/``sidebar_hidden`` on each agent; return hidden count.

    Shared by the sidebar and the agents overview page, which both render
    hidden agents with the ``hidden`` attribute behind the same toggle.
    """
    for agent in rows:
        agent.sidebar_visibility = _resolved_visibility(agent)
        agent.sidebar_hidden = agent.sidebar_visibility in HIDDEN_VISIBILITIES
    return sum(1 for agent in rows if agent.sidebar_hidden)


def build_sidebar_context(request, project_id, ctx):
    observations = AgentObservables()
    result = (
        observations.by_parent_project(project_id, archived=False)
        if project_id is not None
        else observations.root(archived=False)
    )
    rows = list(result.rows)
    ctx["sidebar_agents"] = rows
    ctx["sidebar_hidden_agent_count"] = annotate_agent_visibility(rows)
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
