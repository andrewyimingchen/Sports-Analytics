"""Probes, the PWA entry redirect, and client capability metadata."""

from __future__ import annotations

import logging
import os
from importlib.util import find_spec
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import RedirectResponse

from nba_insights.api.deps import Client, model_availability, models_behind, pipeline_freshness
from nba_insights.api.schemas import Health, Meta, Readiness
from nba_insights.config import current_season, prediction_seasons, seasons_since
from nba_insights.errors import FAILURES

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

router = APIRouter(tags=["system"])


@router.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/app/")


@router.get("/healthz", include_in_schema=False, response_model=Health)
def healthcheck() -> dict[str, str]:
    """Cheap liveness probe with no cache, model, or upstream dependency."""
    return {"status": "ok"}


@router.get("/readyz", include_in_schema=False, response_model=Readiness)
def readiness() -> dict:
    """Deployment readiness plus optional artifact availability."""
    return {
        "status": "ready",
        "pwa_shell": (STATIC_DIR / "index.html").exists(),
        "optional_models": model_availability(),
        "models_behind": models_behind(),
        "failures": FAILURES.snapshot(),
        "data_freshness": pipeline_freshness(),
    }


def default_prediction_season(client: object, seasons: list[str]) -> str:
    """The season game predictions should open on.

    The current season while it still has games to play; next season's
    preseason projection once its cached schedule shows every game final
    (the offseason). Reads the cache only, never the network: with no
    cached schedule it stays on the current season.
    """
    current, upcoming = seasons[0], seasons[-1]
    cache = getattr(client, "cache", None)
    try:
        schedule = cache.get(f"schedule/{current}") if cache is not None else None
    except Exception:  # a cache problem must not break /meta
        logger.warning("schedule cache unreadable for the default season", exc_info=True)
        return current
    if schedule is None or schedule.empty or "gameStatus" not in schedule:
        return current
    return upcoming if bool((schedule["gameStatus"] == 3).all()) else current


@router.get("/meta", response_model=Meta)
def metadata(client: Client) -> dict:
    """Seasons the PWA can select and which optional capabilities are enabled."""
    seasons = prediction_seasons()
    return {
        "current_season": current_season(),
        "seasons": seasons_since(),
        "prediction_seasons": seasons,
        "default_prediction_season": default_prediction_season(client, seasons),
        "capabilities": {
            "ask_ai": bool(os.environ.get("ANTHROPIC_API_KEY"))
            and find_spec("anthropic") is not None,
            "private_salary": "local_requests_only",
            "models": model_availability(),
        },
    }
