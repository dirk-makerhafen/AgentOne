"""Observable AiModel queries."""
from __future__ import annotations

from runtime.observable_queries.base import (
    ObservableBase,
    ObservableList,
    pk_key,
    relation_key,
)


class AiModelObservables(ObservableBase):
    @staticmethod
    def _model():
        from server.models.providers.ai_model import AiModel

        return AiModel

    def by_pk(self, pk: int) -> ObservableList:
        model = self._model()
        return self._list(model.objects.filter(pk=pk), pk_key(model, pk))

    def by_provider(self, provider_id: int) -> ObservableList:
        from server.models.providers.ai_model_offering import AiModelOffering as AiModel

        return self._list(
            AiModel.objects.filter(api_provider_id=provider_id).order_by("name"),
            relation_key(AiModel, "api_provider", provider_id),
        )