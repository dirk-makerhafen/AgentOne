"""Observable Message queries."""
from __future__ import annotations

from runtime.observable_queries.base import (
    ObservableBase,
    ObservableList,
    pk_key,
    relation_key,
)


class MessageObservables(ObservableBase):
    @staticmethod
    def _model():
        from server.models.message import Message

        return Message

    def by_session(self, session_id: int) -> ObservableList:
        model = self._model()
        return self._list(
            model.objects.filter(session_id=session_id).order_by("created_at", "pk"),
            relation_key(model, "session", session_id),
        )

    def by_pk(self, pk: int) -> ObservableList:
        """One message with everything a chat row renders.

        ``by_session`` deliberately does not prefetch: a thread query must stay
        windowed (see ``webui/features/chats/parts/thread.py``), while a single
        message row needs its parts, their content and tool calls in one go.
        """
        from django.db.models import Prefetch

        from server.models.message import MessagePart

        model = self._model()
        return self._list(
            model.objects.filter(pk=pk)
            .select_related(
                "session",
                "session__parent_session",
                "session__parent_session__latest_session_version__agent",
                "response",
            )
            .prefetch_related(
                Prefetch(
                    "parts",
                    queryset=MessagePart.objects.select_related(
                        "content",
                        "template_data",
                        "tool_call",
                        "tool_call__task_definition",
                        "tool_call__task_definition_version__task_definition",
                    ).order_by("pk"),
                )
            ),
            pk_key(model, pk),
        )