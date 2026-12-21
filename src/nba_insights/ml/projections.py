"""Next-game points projections for a team's rotation, and their pre-game log.

Shared by ``/predict/matchup-players`` and the markets job, which logs the
projections for upcoming games so the points model can be scored on real
slates later (the same idea as the logged win probabilities behind the
model track record). No injury inputs: each team is assumed to play its
usual rotation, so the log may be shown in the PWA.

Pure functions: DataFrames and a fitted model in, records out.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from nba_insights.ml.features import player_next_game_features, rotation_players

PROJECTION_COLUMNS = [
    "LOGGED_AT",
    "GAME_ID",
    "GAME_DATE",
    "TIP_UTC",
    "TEAM",
    "OPPONENT",
    "HOME",
    "PLAYER_ID",
    "PLAYER_NAME",
    "MIN_RECENT",
    "PROJ_PTS",
    "PI80_LO",
    "PI80_HI",
    "PROJ_REB",
    "PROJ_AST",
    "PROJ_STL",
    "PROJ_FG3M",
    "PTS_R10",
]


def projection_key(season: str) -> str:
    """Cache key of *season*'s pre-game points projection log."""
    return f"predictions/points/{season}"


def project_points(
    rows: pd.DataFrame,
    opponent_form: pd.Series,
    home: bool,
    model: Any,
    own_missing_min: float | None = None,
) -> tuple[pd.DataFrame, pd.Series, float, tuple[float, float] | None]:
    """Next-game features, stat line, points, and 80% interval for one player."""
    kwargs = {} if own_missing_min is None else {"own_missing_min": own_missing_min}
    features = player_next_game_features(
        rows,
        home=home,
        opp_form_net=float(opponent_form["form_net"]),
        opp_form_drtg=float(opponent_form["form_drtg"]),
        opp_form_pace=float(opponent_form["form_pace"]),
        **kwargs,
    )
    line = model.predict_line(features).iloc[0]
    prediction = float(line["PTS"])
    return features, line, prediction, model.interval(prediction)


def project_rotation(
    season_games: pd.DataFrame,
    team: str,
    opponent_form: pd.Series,
    home: bool,
    model: Any,
    *,
    top: int = 5,
    own_missing_min: float | None = None,
) -> list[dict[str, Any]]:
    """The team's top-*top* rotation players with projections, best first.

    Rotation: most minutes over the team's last five games, current team only
    (see :func:`nba_insights.ml.features.rotation_players`).
    """
    players: list[dict[str, Any]] = []
    for player_id, minutes in rotation_players(season_games, team, top=top).items():
        rows = season_games[season_games["PLAYER_ID"] == player_id]
        features, line, prediction, interval = project_points(
            rows, opponent_form, home, model, own_missing_min
        )
        players.append(
            {
                "player_id": int(player_id),
                "player": str(rows.sort_values("GAME_DATE")["PLAYER_NAME"].iloc[-1]),
                "minutes_recent": float(minutes),
                "projected_points": prediction,
                "interval_80": list(interval) if interval else None,
                "projected_line": {stat: float(value) for stat, value in line.items()},
                "last_10": float(features["pts_r10"].iloc[0]),
            }
        )
    players.sort(key=lambda player: float(player["projected_points"]), reverse=True)
    return players


# a player listed at this weight or more (Out, Doubtful) is left off the
# injury-adjusted list; lower (Questionable) is kept and flagged
OUT_WEIGHT = 1.0
MAX_MISSING_MIN = 240.0  # the model input's valid range per team
# The model's own_missing_min was trained on box-score absences (league mean
# 57 min per team-game, features._LEAGUE_AVG_MISSING); the injury report lists
# fewer (mean 38.5 over 306 team-games, Nov 19 - Dec 20, 2026: it leaves out
# coach's decisions and unlisted rest). Shifting the report onto the training
# scale fixed the bias (-1.03 -> -0.55 pts) and cut MAE 4.927 -> 4.909 in that
# backtest; unshifted, a normal report read as a healthier-than-usual night.
REPORT_MINUTES_OFFSET = 18.5


def injury_adjusted_scorers(
    season_games: pd.DataFrame,
    team: str,
    opponent_form: pd.Series,
    home: bool,
    model: Any,
    listed: pd.DataFrame,
    *,
    top: int = 3,
    pool: int = 8,
) -> dict[str, Any]:
    """*team*'s top scorers with the injury report applied, beside the usual ones.

    *listed* is analysis.injuries.injured_minutes output (TEAM, PLAYER_ID,
    PLAYER_NAME, STATUS, WEIGHT, EXP_MIN, MISSING_MIN). Players listed Out
    or Doubtful are dropped; the team's weighted minutes out go to the
    model as ``own_missing_min`` (shifted onto the training scale, see
    :data:`REPORT_MINUTES_OFFSET`),
    so teammates' minutes and usage rise. ``usual`` is each player's
    projection with league-average absences (what Tonight shows). The rotation
    pool is wider than *top* so replacements can enter.
    For the personal note only: the injury report is scraped and must never
    reach the API or PWA.
    """
    rows = listed[listed["TEAM"] == team] if not listed.empty else listed
    ids = pd.to_numeric(rows.get("PLAYER_ID"), errors="coerce") if len(rows) else pd.Series()
    weights = rows["WEIGHT"] if len(rows) else pd.Series(dtype=float)
    out_ids = {int(i) for i in ids[weights >= OUT_WEIGHT].dropna()}
    questionable = {int(i) for i in ids[(weights > 0) & (weights < OUT_WEIGHT)].dropna()}
    missing = float(min(rows["MISSING_MIN"].sum(), MAX_MISSING_MIN)) if len(rows) else 0.0
    model_missing = min(missing + REPORT_MINUTES_OFFSET, MAX_MISSING_MIN)
    usual = project_rotation(season_games, team, opponent_form, home, model, top=pool)
    adjusted = project_rotation(
        season_games, team, opponent_form, home, model, top=pool, own_missing_min=model_missing
    )
    usual_points = {p["player_id"]: p["projected_points"] for p in usual}
    players = [
        {
            "player": p["player"],
            "projected_points": float(p["projected_points"]),
            "usual_points": usual_points.get(p["player_id"]),
            "questionable": p["player_id"] in questionable,
        }
        for p in adjusted
        if p["player_id"] not in out_ids
    ][:top]
    out = rows[(weights >= OUT_WEIGHT) & (rows["EXP_MIN"] >= 5)] if len(rows) else rows
    return {
        "team": team,
        "missing_min": missing,
        "out": [str(name) for name in out.sort_values("EXP_MIN", ascending=False)["PLAYER_NAME"]]
        if len(out)
        else [],
        "players": players,
    }


def projection_rows(
    game: dict[str, Any], team: str, opponent: str, home: bool, players: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Log rows (PROJECTION_COLUMNS minus LOGGED_AT) for one side of *game*.

    *game* needs GAME_ID, GAME_DATE and TIP_UTC.
    """
    rows = []
    for player in players:
        line = player["projected_line"]
        low, high = player["interval_80"] or (None, None)
        rows.append(
            {
                "GAME_ID": str(game["GAME_ID"]),
                "GAME_DATE": game["GAME_DATE"],
                "TIP_UTC": game["TIP_UTC"],
                "TEAM": team,
                "OPPONENT": opponent,
                "HOME": home,
                "PLAYER_ID": player["player_id"],
                "PLAYER_NAME": player["player"],
                "MIN_RECENT": player["minutes_recent"],
                "PROJ_PTS": player["projected_points"],
                "PI80_LO": low,
                "PI80_HI": high,
                **{f"PROJ_{stat}": line.get(stat) for stat in ("REB", "AST", "STL", "FG3M")},
                "PTS_R10": player["last_10"],
            }
        )
    return rows


def merge_projection_log(
    log: pd.DataFrame | None, fresh: pd.DataFrame, now: pd.Timestamp
) -> pd.DataFrame:
    """The log with each not-yet-tipped game in *fresh* replaced by its new rows.

    A game's rows are rewritten on every run until tip-off and frozen after,
    so the log keeps the last pre-game projection. Fresh rows for a game that
    has already tipped (by *fresh*'s TIP_UTC, from the current schedule) are
    ignored; otherwise every logged row of that game is replaced, including
    rows stored under an earlier tip-off if the game was rescheduled.
    """
    fresh = fresh[fresh["TIP_UTC"] > now].reindex(columns=PROJECTION_COLUMNS)
    if log is None or log.empty:
        return fresh.reset_index(drop=True)
    log = log.reindex(columns=PROJECTION_COLUMNS)
    replaced = log["GAME_ID"].isin(fresh["GAME_ID"])
    kept = log[~replaced]
    if fresh.empty:
        return kept.reset_index(drop=True)
    return pd.concat([kept, fresh], ignore_index=True)
