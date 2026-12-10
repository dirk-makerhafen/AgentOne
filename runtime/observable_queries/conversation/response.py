"""Observable Response queries."""
from __future__ import annotations

from runtime.observable_queries.base import (
    ObservableBase,
    ObservableList,
    pk_key,
    relation_key,
)


class ResponseObservables(ObservableBase):
    @staticmethod
    def _model():
        from server.models.queries.response import Response

        return Response

    def by_session(self, session_id: int) -> ObservableList:
        model = self._model()
        return self._list(
            model.objects.filter(session_id=session_id).order_by("created_at", "pk"),
            relation_key(model, "session", session_id),
        )

    def by_query(self, query_id: int) -> ObservableList:
        model = self._model()
        return self._list(
            model.objects.select_related(
                "query__apikey",
                "session",
                "session__parent_project",
                "session__parent_session",
                "session_version__agent",
                "session_version__workspace",
            )
            .filter(query_id=query_id)
            .order_by("pk"),
            relation_key(model, "query", query_id),
        )

    def by_pk(self, pk: int) -> ObservableList:
        model = self._model()
        return self._list(
            model.objects.select_related(
                "session",
                "session__parent_project",
                "session__parent_session",
                "session_version__agent",
                "session_version__workspace",
                "query__apikey",
            ).filter(pk=pk),
            pk_key(model, pk),
        )

    def unfinished(self) -> ObservableList:
        """Responses still in flight (queued or streaming), newest first.

        The bare ``Response`` key covers status transitions; individual row keys
        are added by the consumer for 1 Hz token flushes, which deliberately
        publish only ``Response:<pk>``.
        """
        from server.models.queries.response import ResponseStatus

        model = self._model()
        return self._list(
            model.objects.filter(
                status__in=(ResponseStatus.WAITING, ResponseStatus.ACTIVE)
            )
            .select_related(
                "query",
                "session",
                "session__parent_project",
                "session__parent_session",
                "session_version__agent",
                "session_version__workspace",
            )
            .order_by("-created_at", "-pk"),
            "Response",
        )
