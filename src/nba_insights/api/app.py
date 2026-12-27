"""JSON API over the same ingest/analysis layers the Streamlit app uses.

Run with: uv run uvicorn nba_insights.api:app --reload

Routes live in :mod:`nba_insights.api.routers`, one module per domain, with
response contracts in :mod:`nba_insights.api.schemas`. The NBAClient and model
artifacts are FastAPI dependencies (:mod:`nba_insights.api.deps`) so tests can
substitute fakes; all endpoints read through the shared cache, so the API and
the app warm each other.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.types import Scope

from nba_insights.api.deps import (
    get_client,
    get_outcome_model,
    get_points_model,
    get_win_curve,
)
from nba_insights.api.routers import (
    ai,
    games,
    league,
    methodology,
    players,
    posters,
    predictions,
    system,
    teams,
)
from nba_insights.api.routers.system import STATIC_DIR, healthcheck, readiness
from nba_insights.api.shared import drop_day_memos_after_pipeline
from nba_insights.errors import (
    FAILURES,
    ArtifactUnavailableError,
    DataUnavailableError,
    NBAInsightsError,
    ProviderError,
    UpstreamError,
)
from nba_insights.observability import capture_exception, init_error_tracking

__all__ = [
    "app",
    "get_client",
    "get_outcome_model",
    "get_points_model",
    "get_win_curve",
    "healthcheck",
    "readiness",
]

init_error_tracking()  # optional Sentry; no-op unless SENTRY_DSN is set


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Install the season-started check before serving any request.

    get_client() registers it, but routes such as /meta never depend on the
    client, so on a fresh start they reported the calendar season (an empty
    new season between October 1 and opening night) until some client-backed
    route ran. Dependency overrides are honored, so tests keep their fakes.
    """
    app.dependency_overrides.get(get_client, get_client)()
    yield


app = FastAPI(
    dependencies=[Depends(drop_day_memos_after_pipeline)],
    lifespan=lifespan,
    title="POSSESSION LAB API",
    version="0.1.0",
    openapi_tags=[
        {"name": "system", "description": "Capability metadata for the PWA."},
        {"name": "league", "description": "Leaders, team form, tracking, and the explorer."},
        {"name": "teams", "description": "Team Room profiles and team comparison."},
        {"name": "players", "description": "Player profile views and comparison."},
        {"name": "games", "description": "Schedule, box scores, and game stories."},
        {"name": "predictions", "description": "Game, season, player, and lineup models."},
        {"name": "methodology", "description": "Evaluation protocol and model registry."},
        {"name": "ai", "description": "Optional natural-language Q&A."},
        {"name": "posters", "description": "Shareable HTML/PNG posters."},
    ],
)


class ShellStaticFiles(StaticFiles):
    """The PWA's files, revalidated on every load (``no-cache``).

    Without Cache-Control the browser keeps files by heuristic freshness, so
    after an update it can pair a new module with an old cached one it didn't
    re-check (a missing import kills the app before any data loads). An
    unchanged file still costs only a 304.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/app", ShellStaticFiles(directory=STATIC_DIR, html=True), name="mobile")

logger = logging.getLogger(__name__)

# Expected categories map to stable status codes and reason codes; the message
# is ours (never upstream text), so it is safe to return.
_STATUS = {
    UpstreamError.reason: 503,
    DataUnavailableError.reason: 503,
    ArtifactUnavailableError.reason: 503,
    ProviderError.reason: 502,
}


@app.exception_handler(NBAInsightsError)
async def categorized_failure(request: Request, error: NBAInsightsError) -> JSONResponse:
    FAILURES.record(error.reason)
    logger.warning(
        "%s %s failed: %s", request.method, request.url.path, error.reason, exc_info=error
    )
    return JSONResponse(
        {"detail": str(error), "reason": error.reason},
        status_code=_STATUS.get(error.reason, 500),
    )


@app.exception_handler(Exception)
async def unexpected_failure(request: Request, error: Exception) -> JSONResponse:
    # Path only: query strings can carry names, and headers carry API keys.
    FAILURES.record(NBAInsightsError.reason)
    logger.error("%s %s raised unexpectedly", request.method, request.url.path, exc_info=error)
    capture_exception(error)
    return JSONResponse(
        {"detail": "internal server error", "reason": NBAInsightsError.reason},
        status_code=500,
    )


for module in (system, league, teams, players, games, predictions, methodology, ai, posters):
    app.include_router(module.router)
