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
