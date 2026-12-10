"""Observable SessionModel queries."""
from __future__ import annotations

from runtime.observable_queries.base import (
    ObservableBase,
    ObservableList,
    ObservableValue,
    pk_key,
    relation_key,
    root_key,
)


class SessionObservables(ObservableBase):
    model = None  # set lazily to keep model imports out of module import time

    @staticmethod
    def _model():
        from server.models.sessions.session import SessionModel

        return SessionModel

    def root(
        self,
        *,
        archived: bool = False,
        project_id: int | None = None,
        search: str | None = None,
    ) -> ObservableList:
        """Top-level conversations, optionally project-scoped and name-filtered."""
        from server.models.enums.session_enums import SessionType

        model = self._model()
        keys = [f"{root_key(model)}@is_archived:{str(archived).lower()}"]
        queryset = model.objects.filter(
            parent_session__isnull=True,
            session_type=SessionType.SESSION,
            is_archived=archived,
        )
        if project_id is not None:
            queryset = queryset.filter(parent_project_id=project_id)
            keys = [f"{root_key(model)}@project:{project_id}@is_archived:{str(archived).lower()}"]
        if search:
            queryset = queryset.filter(name__icontains=search)
        return self._list(
            queryset.select_related(
                "latest_session_version__agent",
                "latest_session_version__workspace",
                "parent_project",
            ).order_by("-is_pinned", "-last_active_at", "-created_at"),
            *keys,
        )

    def children(self, parent_session_id: int) -> ObservableList:
        model = self._model()
        return self._list(
            model.objects.filter(parent_session_id=parent_session_id)
            .select_related("latest_session_version__agent", "latest_session_version__workspace")
            .order_by("-is_pinned", "-last_active_at"),
            relation_key(model, "parent_session", parent_session_id),
        )

    def by_project(self, project_id: int) -> ObservableList:
        model = self._model()
        return self._list(
            model.objects.filter(parent_project_id=project_id).order_by("-last_active_at"),
            relation_key(model, "parent_project", project_id),
        )

    def by_agent(
        self,
        agent_name: str,
        *,
        workspace_id: int | None = None,
        project_id: int | None = None,
        exclude_types=(),
        limit: int | None = None,
    ) -> ObservableList:
        """Sessions of one agent in one runtime scope (assistant history panels).

        Subscribes to the bare ``SessionModel`` key: any session write can change
        membership (a new chat, a rename, a type change), and these panels are
        small.
        """
        model = self._model()
        queryset = model.objects.filter(
            latest_session_version__agent__name=agent_name,
            parent_project_id=project_id,
        )
        if workspace_id is not None:
            queryset = queryset.filter(
                latest_session_version__workspace_id=workspace_id
            )
        if exclude_types:
            queryset = queryset.exclude(session_type__in=tuple(exclude_types))
        queryset = queryset.select_related("latest_session_version__agent").order_by(
            "-created_at"
        )
        if limit is not None:
            queryset = queryset[:limit]
        return self._list(queryset, "SessionModel")

    def by_pk(self, pk: int) -> ObservableList:
        model = self._model()
        return self._list(model.objects.filter(pk=pk), pk_key(model, pk))

    def active_subagent_count(self) -> ObservableValue:
        from server.models.enums.session_enums import SessionType

        model = self._model()

        def count() -> int:
            return model.objects.filter(
                parent_session__isnull=False,
                is_active=True,
                session_type=SessionType.SESSION,
            ).count()

        return self._value(count, "SessionModel@is_active:true")