"""FastAPI dependency providers shared by every router.

Tests substitute these through ``app.dependency_overrides``, so routers must
depend on the annotated aliases below rather than constructing clients or
loading model artifacts themselves.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Generic, TypeVar

from fastapi import Depends

from nba_insights.analysis import ROSTER_INPUT_VERSION
from nba_insights.config import (
    DATA_DIR,
    DRIFT_PATH,
    MANIFEST_PATH,
    set_season_started_check,
)
from nba_insights.errors import ArtifactUnavailableError
from nba_insights.ingest import NBAClient
from nba_insights.ml import GameOutcomeModel, PlayerPointsModel, WinCurve
from nba_insights.ml.artifacts import file_signature
from nba_insights.ml.backtest import SEASON_FORECAST_METRICS_PATH
from nba_insights.ml.manifest import MODEL_VERSIONS, load_manifest, verify_artifacts
from nba_insights.ml.player_backtest import PLAYER_SEASON_METRICS_PATH
from nba_insights.ml.train import METRICS_PATH, OUTCOME_PATH, POINTS_PATH, WIN_CURVE_PATH

logger = logging.getLogger(__name__)

_UNTRAINED = "models not trained: run `uv run python -m nba_insights.ml.train`"


@lru_cache(maxsize=1)
def get_client() -> NBAClient:
    client = NBAClient()
    # Keep the prior season current until the new one has regular-season games.
    set_season_started_check(client.season_has_started)
    return client


Client = Annotated[NBAClient, Depends(get_client)]


T = TypeVar("T")


class Reloading(Generic[T]):
    """An artifact loaded once, then again whenever its file changes.

    The nightly pipeline retrains while the API runs. If the new file is gone
    or can't be loaded, the last good copy keeps serving; the bad file is
    tried once, not on every request. *load* raises when nothing is there yet.
    """

    def __init__(self, load: Callable[[], T], path: Path) -> None:
        self._load = load
        self._path = path
        self._lock = threading.Lock()
        self._seen: tuple[int, int, int] | None = None
        self._value: T | None = None
        self._behind = False

    def behind(self) -> bool:
        """Whether an older copy is serving because the current file is gone or bad."""
        if self._value is not None:
            self.get()  # notice a file that changed since the last request
        return self._behind

    def get(self) -> T:
        # signature first: a file replaced while loading is loaded again next time
        signature = file_signature(self._path)
        with self._lock:
            if self._value is not None and signature is None:
                self._seen, self._behind = None, True  # reload when it returns
                return self._value
            if self._value is not None and signature == self._seen:
                return self._value
            try:
                value = self._load()
            except Exception:
                if self._value is None:
                    raise
                logger.warning("%s: reload failed, serving the previous copy", self._path.name)
                self._seen = signature
                self._behind = True
                return self._value
            if self._value is not None:
                logger.info("reloaded %s", self._path.name)
            self._value, self._seen, self._behind = value, signature, False
            return value


def _trained(path: Path, load: Callable[[Path], T]) -> Reloading[T]:
    def read() -> T:
        if not path.exists():
            raise ArtifactUnavailableError(_UNTRAINED)
        return load(path)

    return Reloading(read, path)


_outcome_model = _trained(OUTCOME_PATH, GameOutcomeModel.load)
_points_model = _trained(POINTS_PATH, PlayerPointsModel.load)
_win_curve = _trained(WIN_CURVE_PATH, WinCurve.load)


def get_outcome_model() -> GameOutcomeModel:
    return _outcome_model.get()


def get_points_model() -> PlayerPointsModel:
    return _points_model.get()


def get_win_curve() -> WinCurve:
    return _win_curve.get()


OutcomeModel = Annotated[GameOutcomeModel, Depends(get_outcome_model)]
PointsModel = Annotated[PlayerPointsModel, Depends(get_points_model)]
LineupCurve = Annotated[WinCurve, Depends(get_win_curve)]


def models_behind() -> list[str]:
    """Models still serving an older copy because the latest one can't be loaded."""
    loaded: dict[str, Reloading[Any]] = {
        "outcome": _outcome_model,
        "points": _points_model,
        "lineup": _win_curve,
    }
    return [name for name, model in loaded.items() if model.behind()]


def model_availability() -> dict[str, bool]:
    return {
        "outcome": OUTCOME_PATH.exists(),
        "points": POINTS_PATH.exists(),
        "lineup": WIN_CURVE_PATH.exists(),
    }


def _json_file(path: Path) -> Reloading[dict[str, Any]]:
    return Reloading(lambda: json.loads(path.read_text()), path)


_model_metrics = _json_file(METRICS_PATH)
_season_forecast_metrics = _json_file(SEASON_FORECAST_METRICS_PATH)
_player_season_metrics = _json_file(PLAYER_SEASON_METRICS_PATH)


def _or_empty(metrics: Reloading[dict[str, Any]]) -> dict[str, Any]:
    try:
        value = metrics.get()
    except (OSError, ValueError):  # not produced yet, or unreadable JSON
        return {}
    # an older evaluation must not pass for the current model's
    return {} if metrics.behind() else value


def get_model_metrics() -> dict[str, Any]:
    return _or_empty(_model_metrics)


def get_season_forecast_metrics() -> dict[str, Any]:
    return _or_empty(_season_forecast_metrics)


def get_player_season_metrics() -> dict[str, Any]:
    return _or_empty(_player_season_metrics)


def get_model_registry() -> dict[str, dict[str, Any]]:
    trained = get_model_metrics()
    forecast = get_season_forecast_metrics()
    forecast_metrics = forecast.get("metrics", {})
    record = forecast_metrics.get("record", {})
    player_season = get_player_season_metrics()
    registry: dict[str, dict[str, Any]] = {
        "outcome": {
            "kind": "trained supervised model",
            "status": (
                "temporal holdout evaluated" if trained.get("outcome") else "artifact missing"
            ),
            "version": MODEL_VERSIONS["outcome"],
            "data_cutoff": trained.get("holdout_season"),
            "metrics": trained.get("outcome", {}),
        },
        "player_points": {
            "kind": "trained supervised model",
            "status": "temporal holdout evaluated" if trained.get("points") else "artifact missing",
            "version": MODEL_VERSIONS["player_points"],
            "data_cutoff": trained.get("holdout_season"),
            "metrics": trained.get("points", {}),
        },
        "player_season": {
            "kind": "age/role carry-forward projection",
            "status": (
                "stable-returner historical holdout evaluated"
                if player_season.get("metrics")
                else "holdout artifact missing"
            ),
            "version": MODEL_VERSIONS["player_season"],
            "data_cutoff": player_season.get("holdout_season"),
            "metrics": player_season.get("metrics", {}),
            "awards_status": player_season.get("awards_validation"),
        },
        "lineup": {
            "kind": "observed/proxy blend",
            "status": "heuristic blend; win curve fitted, no lineup holdout",
            "version": MODEL_VERSIONS["lineup"],
            "data_cutoff": trained.get("holdout_season"),
            "metrics": {"win_curve_slope": trained.get("win_curve_slope")},
        },
        "score_simulator": {
            "kind": "mechanistic Monte Carlo",
            "status": "distribution diagnostic; not the calibrated headline probability",
            "version": MODEL_VERSIONS["score_simulator"],
            "data_cutoff": trained.get("holdout_season"),
            "metrics": {},
        },
        "season_forecast": {
            "kind": "Monte Carlo simulation",
            "status": (
                "historically backtested"
                if forecast_metrics
                else "heuristic; backtest artifact missing"
            ),
            "version": MODEL_VERSIONS["season_forecast"],
            "data_cutoff": forecast.get("data_cutoffs"),
            "metrics": forecast_metrics,
            "roster_overlay": {
                "version": ROSTER_INPUT_VERSION,
                "status": (
                    "prospective explainable overlay; base simulator is historically "
                    "backtested, roster overlay is not separately calibrated"
                ),
            },
            "beats_baseline": bool(
                record and record.get("mae", float("inf")) < record.get("baseline_mae", 0)
            ),
        },
    }
    for name in models_behind():
        entry = registry["player_points" if name == "points" else name]
        entry["status"] = (
            "previous model in use: the latest one could not be loaded; "
            "the metrics shown may be the latest one's"
        )
    return registry


def get_manifest_report() -> dict[str, Any]:
    """The tracked manifest plus a live check of the artifacts serving loads.

    Read per request: it is small, and a retrain or redeploy must show up
    without restarting the server.
    """
    manifest = load_manifest()
    verification = verify_artifacts(manifest)
    return {
        "status": "available" if manifest is not None else "missing",
        "path": str(MANIFEST_PATH),
        "verification": verification,
        "manifest": manifest,
    }


def get_drift_report() -> dict[str, Any] | None:
    """Latest live-calibration report written by the nightly pipeline, if any.

    Read per request so a new nightly report shows up without a restart.
    """
    try:
        return json.loads(DRIFT_PATH.read_text())
    except (OSError, ValueError):
        return None


PIPELINE_STALE_HOURS = 36.0


def pipeline_freshness(now: datetime | None = None) -> dict[str, Any]:
    """When the nightly pipeline last finished, and whether that is stale.

    Read from the tail of data/pipeline.jsonl per request; an uptime monitor
    (``python -m nba_insights.ops check``) alerts on ``stale``.
    """
    path = DATA_DIR / "pipeline.jsonl"
    try:
        last = json.loads(path.read_text().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        return {"last_pipeline_run": None, "hours_since_pipeline": None, "stale": True}
    finished = last.get("finished_at") or last.get("started_at")
    try:
        hours = (
            (now or datetime.now(UTC)) - datetime.fromisoformat(finished)
        ).total_seconds() / 3600
    except (TypeError, ValueError):
        return {"last_pipeline_run": finished, "hours_since_pipeline": None, "stale": True}
    return {
        "last_pipeline_run": finished,
        "hours_since_pipeline": round(hours, 1),
        "stale": hours > PIPELINE_STALE_HOURS,
        "last_run_alerts": len(last.get("alerts") or []),
    }
