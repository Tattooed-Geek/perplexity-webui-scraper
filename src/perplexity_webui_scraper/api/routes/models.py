"""GET /v1/models route."""

from __future__ import annotations

from os import getenv

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from perplexity_webui_scraper.api.schemas.response import ModelCatalogMetadata, ModelList, ModelObject
from perplexity_webui_scraper.models.registry import MODELS


router = APIRouter()

# Statuses exposed via /v1/models. Override with PERPLEXITY_MODEL_STATUSES,
# e.g. "available" for a strict list, or "available,unstable,unknown" for all.
_DEFAULT_STATUSES = "available,unstable"


def _allowed_statuses() -> set[str]:
    """Return the set of model statuses that should be exposed."""
    raw = getenv("PERPLEXITY_MODEL_STATUSES", _DEFAULT_STATUSES)
    return {s.strip().lower() for s in raw.split(",") if s.strip()}


@router.get("/v1/models", response_model=None)
async def list_models() -> JSONResponse:
    """List Perplexity models in OpenAI format, filtered by status.

    By default only ``available`` and ``unstable`` models are returned, so
    clients such as Open WebUI do not show dozens of untested legacy aliases
    with ``status: unknown``.  Set ``PERPLEXITY_MODEL_STATUSES`` to change
    which statuses are exposed.
    """
    allowed = _allowed_statuses()

    data = ModelList(
        data=[
            ModelObject(
                id=m.id,
                owned_by=m.provider,
                perplexity=ModelCatalogMetadata(
                    min_tier=m.min_tier,
                    status=m.status,
                    last_tested_at=m.last_tested_at,
                ),
            )
            for m in MODELS.list_all()
            if m.status.lower() in allowed
        ]
    )
    return JSONResponse(content=data.model_dump(mode="json"))
