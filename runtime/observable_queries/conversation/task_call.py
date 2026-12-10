"""Observable AgentTaskCall queries."""
from __future__ import annotations

from runtime.observable_queries.base import (
    ObservableBase,
    ObservableList,
    ObservableValue,
    pk_key,
    relation_key,
)


class TaskCallObservables(ObservableBase):
    @staticmethod
    def _model():
        from server.models.tasks.agent_task_call import AgentTaskCall

        return AgentTaskCall

    def by_session(self, session_id: int) -> ObservableList:
        model = self._model()
        return self._list(
            model.objects.filter(session_id=session_id).order_by("created_at", "pk"),
            relation_key(model, "session", session_id),
        )

    def by_pk(self, pk: int) -> ObservableList:
        """One call with everything a tool card renders."""
        model = self._model()
        return self._list(
            model.objects.select_related(
                "session",
                "session__latest_session_version__agent",
                "task_definition",
                "task_definition_version__task_definition",
                "parent_taskrun",
            ).filter(pk=pk),
            pk_key(model, pk),
        )

    def parked(self, session_id: int) -> ObservableList:
        """Calls that can appear on a chat status card (queue/approval/ratelimit).

        Filtered in SQL: a long session can hold tens of thousands of finished
        calls, and the card only ever renders the parked ones.
        """
        from server.models.enums.task_enums import TaskCallStatusDetail

        model = self._model()
        return self._list(
            model.objects.filter(
                session_id=session_id,
                status_detail__in=(
                    TaskCallStatusDetail.WAITING_QUEUE,
                    TaskCallStatusDetail.HALTED_APPROVAL,
                    TaskCallStatusDetail.WAITING_RATELIMIT,
                ),
            )
            .select_related("task_definition", "task_definition_version__task_definition")
            .order_by("created_at"),
            relation_key(model, "session", session_id),
        )

    def running(self, session_ids) -> ObservableList:
        """Latest active call per session (dashboard activity).

        Uses the bare ``AgentTaskCall`` key because the dashboard list spans
        sessions; scoping every rendered session would add a key per row for no
        practical gain.
        """
        from server.models.enums.task_enums import TaskCallStatus

        model = self._model()
        return self._list(
            model.objects.filter(
                session_id__in=list(session_ids), status=TaskCallStatus.ACTIVE
            )
            .select_related("task_definition")
            .order_by("-created_at", "-pk"),
            "AgentTaskCall",
        )

    def stopped_for_approval(self, session_ids) -> ObservableValue:
        """Session ids with a call halted for approval (dashboard activity)."""
        from server.models.enums.task_enums import TaskCallStatusDetail

        model = self._model()
        ids = list(
            model.objects.filter(
                session_id__in=list(session_ids),
                requires_approval=True,
                status_detail=TaskCallStatusDetail.HALTED_APPROVAL,
            )
            .values_list("session_id", flat=True)
            .distinct()
        )
        return self._value(frozenset(ids), "AgentTaskCall")