"""Observable workflow-run queries (``runtime.workflows`` runs in the UI).

A run is a root ``AgentTaskCall`` whose definition runs in ``WORKFLOW`` or
``WORKFLOW_TASK`` mode.  Every write to a descendant publishes the root's row
key too, so ``AgentTaskCall:<root>`` covers the whole tree.  New runs appear
through the bare ``AgentTaskCall`` key; pause/resume is a write to the run's
``SessionModel`` row.
"""
from __future__ import annotations

from runtime.observable_keys import row_key
from runtime.observable_queries.base import ObservableBase, ObservableList, ObservableValue

RUN_KEYS = ("AgentTaskCall", "SessionModel")


def _run_modes() -> tuple[str, str]:
    from server.models.enums.task_enums import TaskExecutionMode

    return (str(TaskExecutionMode.WORKFLOW), str(TaskExecutionMode.WORKFLOW_TASK))


class FlowObservables(ObservableBase):
    @staticmethod
    def _model():
        from server.models.tasks.agent_task_call import AgentTaskCall

        return AgentTaskCall

    def runs(self, *, limit: int = 50) -> ObservableList:
        """Newest workflow runs (root calls), across all run sessions."""
        model = self._model()
        return self._list(
            model.objects.filter(
                parent_taskrun__isnull=True,
                task_definition_version__task_execution_mode__in=_run_modes(),
            )
            .select_related("task_definition", "session")
            .order_by("-created_at", "-pk")[:limit],
            *RUN_KEYS,
        )

    def runs_of(self, definition_id: str, *, limit: int = 10) -> ObservableList:
        """Newest runs of one definition."""
        model = self._model()
        return self._list(
            model.objects.filter(
                parent_taskrun__isnull=True,
                task_definition__name=definition_id,
                task_definition_version__task_execution_mode__in=_run_modes(),
            )
            .select_related("task_definition", "session")
            .order_by("-created_at", "-pk")[:limit],
            *RUN_KEYS,
        )

    def run_summaries(self, root_pks) -> ObservableValue:
        """Per run: step counts by bucket, for the run list.

        ``{root_pk: {"total", "done", "running", "waiting"}}`` — one grouped
        query for steps and one for pending decisions.
        """
        from django.db.models import Count

        from runtime.workflows.inspect import ENDED, detail_status

        model = self._model()
        roots = [int(pk) for pk in root_pks]

        def compute() -> dict[int, dict[str, int]]:
            summary = {pk: {"total": 0, "done": 0, "running": 0, "waiting": 0} for pk in roots}
            if not roots:
                return summary
            steps = (
                model.objects.filter(
                    task_definition__name="workflow_step",
                    parent_taskrun__agent_task_call_id__in=roots,
                )
                .values("parent_taskrun__agent_task_call_id", "status_detail")
                .annotate(n=Count("pk"))
            )
            for row in steps:
                bucket = summary[row["parent_taskrun__agent_task_call_id"]]
                bucket["total"] += row["n"]
                status = detail_status(row["status_detail"])
                if status in ENDED:
                    bucket["done"] += row["n"]
                elif status == "running":
                    bucket["running"] += row["n"]
            pending = (
                model.objects.filter(
                    session_root_task_id__in=roots,
                    status_detail="HALTED_APPROVAL",
                )
                .values("session_root_task_id")
                .annotate(n=Count("pk"))
            )
            for row in pending:
                summary[row["session_root_task_id"]]["waiting"] += row["n"]
            return summary

        return self._value(compute, "AgentTaskCall")

    def run_calls(self, root_pk: int) -> ObservableList:
        """Every call of one run tree (the root plus its session descendants).

        The run's session id is read first so the tab also watches the session
        row (pause/resume) before the tree query runs.
        """
        from server.models.sessions.session import SessionModel
        from server.models.tasks.agent_task_call import AgentTaskCall

        model = self._model()
        session_id = (
            model.objects.filter(pk=root_pk).values_list("session_id", flat=True).first()
        )
        keys = [row_key(model, root_pk)]
        if session_id is not None:
            keys.append(row_key(SessionModel, session_id))
        return self._list(
            AgentTaskCall.objects.filter(session_root_task_id=root_pk)
            .select_related("task_definition", "task_definition_version", "parent_taskrun", "session")
            .order_by("created_at", "pk"),
            *keys,
        )

    def run_root(self, root_pk: int) -> ObservableList:
        """The root call of one run (with the definition and its session)."""
        model = self._model()
        session_id = (
            model.objects.filter(pk=root_pk).values_list("session_id", flat=True).first()
        )
        from server.models.sessions.session import SessionModel

        keys = [row_key(model, root_pk)]
        if session_id is not None:
            keys.append(row_key(SessionModel, session_id))
        return self._list(
            model.objects.filter(pk=root_pk).select_related(
                "task_definition", "task_definition_version", "session"
            ),
            *keys,
        )
