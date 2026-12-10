from runtime.observable_queries.work import CronjobObservables


def build_sidebar_context(request, project_id, ctx):
    observations = CronjobObservables()
    result = (
        observations.by_project(project_id, archived=False)
        if project_id is not None
        else observations.root(archived=False)
    )
    ctx["sidebar_cronjobs"] = list(result.rows)
    ctx["sidebar_observable_keys"] = result.keys


def sidebar_keys(context):
    return context.get("sidebar_observable_keys", ("Cronjob",))


def register_sidebar_component():
    from webui.core.components import register_section_sidebar

    register_section_sidebar("cron", sidebar_keys)
