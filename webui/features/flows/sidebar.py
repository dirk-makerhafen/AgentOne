"""Flows sidebar: recent runs and the definition catalog."""
from __future__ import annotations

from runtime.observable_queries.flows import RUN_KEYS, FlowObservables
from runtime.workflows import catalog
from server.models.sessions.session import SessionModel
from webui.features.flows import presenters

SIDEBAR_RUNS = 12
SIDEBAR_DEFINITIONS = 60


def build_sidebar_context(request, project_id, ctx):
    observed = FlowObservables()
    rows = list(observed.runs(limit=SIDEBAR_RUNS).rows)
    summaries = observed.run_summaries([row.pk for row in rows]).value
    paused = set(
        SessionModel.objects.filter(pk__in=[row.session_id for row in rows], is_paused=True)
        .values_list("pk", flat=True)
    )
    ctx.update(
        {
            "sidebar_runs": [
                presenters.run_summary(row, summaries.get(row.pk, {}), row.session_id in paused)
                for row in rows
            ],
            "sidebar_definitions": [
                presenters.definition_card(info)
                for info in catalog.flatten_groups(catalog.list_groups(database=True))[:SIDEBAR_DEFINITIONS]
            ],
            "sidebar_observable_keys": RUN_KEYS,
        }
    )


def sidebar_keys(context):
    return context.get("sidebar_observable_keys", RUN_KEYS)


def register_sidebar_component():
    from webui.core.components import register_section_sidebar

    register_section_sidebar("flows", sidebar_keys)
