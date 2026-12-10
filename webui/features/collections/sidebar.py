from runtime.observable_queries.work import CollectionObservables


def build_sidebar_context(request, project_id, ctx):
    result = CollectionObservables().root()
    ctx["sidebar_collections"] = list(result.rows)
    # Rows render the parent project name.
    ctx["sidebar_observable_keys"] = tuple(
        dict.fromkeys((*result.keys, "Project"))
    )


def sidebar_keys(context):
    return context.get("sidebar_observable_keys", ("DataCollection", "Project"))


def register_sidebar_component():
    from webui.core.components import register_section_sidebar

    register_section_sidebar("collections", sidebar_keys)
