"""How the points model's logged pre-game projections turned out.

The markets job logs each rotation player's last pre-game projection
(``nba_insights.ml.projections``). This scores them against the box score:

- ``mae``: mean absolute error of the projection, beside ``baseline_mae``,
  the same for the player's 10-game average (the bar the model must beat);
- ``bias``: mean projection minus actual (positive: too high);
- ``within_80``: share of results inside the 80% range, which should be
  near 0.8 if the range is honest.

Only players who played are scored. A projected rotation player with no
minutes in a finished game is counted in ``did_not_play``: the projection
assumed the usual rotation. Games final in the schedule with no rows yet in
the player log are counted in ``results_pending`` (the log is behind).

Pure functions: DataFrames in, dicts out.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from nba_insights.analysis.markets import schedule_games

RECENT_DAYS = 7


def _summary(scored: pd.DataFrame) -> dict[str, Any]:
    if scored.empty:
        return {"players": 0, "mae": None, "baseline_mae": None, "bias": None, "within_80": None}
    error = scored["PROJ_PTS"] - scored["PTS"]
    ranged = scored.dropna(subset=["PI80_LO", "PI80_HI"])
    inside = (ranged["PTS"] >= ranged["PI80_LO"]) & (ranged["PTS"] <= ranged["PI80_HI"])
    baseline = scored.dropna(subset=["PTS_R10"])
    return {
        "players": len(scored),
        "mae": float(error.abs().mean()),
        "baseline_mae": (
            float((baseline["PTS_R10"] - baseline["PTS"]).abs().mean())
            if not baseline.empty
            else None
        ),
        "bias": float(error.mean()),
        "within_80": float(inside.mean()) if not ranged.empty else None,
    }


def points_record(
    log: pd.DataFrame,
    player_games: pd.DataFrame,
    schedule: pd.DataFrame,
    *,
    recent_days: int = RECENT_DAYS,
) -> dict[str, Any]:
    """Score logged projections for finished games.

    *log* is the projection log (PROJECTION_COLUMNS); *player_games* the
    season's player game log (PLAYER_ID, GAME_ID, PTS, MIN); *schedule* the
    stats.nba.com season schedule (which games are final). Returns
    ``last_day`` (latest game date with scored players: summary plus each
    player, worst miss first), ``recent``, ``season_to_date``,
    ``did_not_play``, ``results_pending`` and ``since``.
    """
    empty_summary = _summary(pd.DataFrame())
    record: dict[str, Any] = {
        "since": None,
        "last_day": None,
        "recent": {"days": recent_days, **empty_summary},
        "season_to_date": empty_summary,
        "did_not_play": 0,
        "results_pending": 0,
    }
    if log is None or log.empty or schedule.empty:
        return record

    final_ids = set(schedule_games(schedule).dropna(subset=["HOME_WIN"])["GAME_ID"])
    finished = log[log["GAME_ID"].astype(str).isin(final_ids)].astype({"GAME_ID": str})
    if finished.empty:
        return record
    box = player_games[["PLAYER_ID", "GAME_ID", "PTS", "MIN"]].astype({"GAME_ID": str})
    logged_games = set(box["GAME_ID"])
    in_log = finished[finished["GAME_ID"].isin(logged_games)]
    record["results_pending"] = int(finished["GAME_ID"].nunique() - in_log["GAME_ID"].nunique())

    merged = in_log.merge(box, on=["GAME_ID", "PLAYER_ID"], how="left")
    played = merged["MIN"].fillna(0) > 0
    record["did_not_play"] = int((~played).sum())
    scored = merged[played].copy()
    if scored.empty:
        return record

    dates = pd.to_datetime(scored["GAME_DATE"])
    last_date = dates.max()
    last = scored[dates == last_date].assign(MISS=lambda df: (df["PROJ_PTS"] - df["PTS"]).abs())
    last = last.sort_values("MISS", ascending=False)
    recent = scored[dates > last_date - pd.Timedelta(days=recent_days)]
    record.update(
        since=dates.min().strftime("%Y-%m-%d"),
        last_day={
            "date": last_date.strftime("%Y-%m-%d"),
            **_summary(last),
            "results": [
                {
                    "player_id": int(row.PLAYER_ID),
                    "player": str(row.PLAYER_NAME),
                    "team": str(row.TEAM),
                    "opponent": str(row.OPPONENT),
                    "projected_points": float(row.PROJ_PTS),
                    "interval_80": (
                        None
                        if pd.isna(row.PI80_LO) or pd.isna(row.PI80_HI)
                        else [float(row.PI80_LO), float(row.PI80_HI)]
                    ),
                    "points": int(row.PTS),
                    "last_10": None if pd.isna(row.PTS_R10) else float(row.PTS_R10),
                }
                for row in last.itertuples(index=False)
            ],
        },
        recent={"days": recent_days, **_summary(recent)},
        season_to_date=_summary(scored),
    )
    return record
