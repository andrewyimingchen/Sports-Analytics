"""How the game-outcome model's logged pre-game picks turned out.

The markets job logs the model's home-win probability beside every exchange
price snapshot (``nba_insights.markets``). Those rows are the predictions as
they stood before tip-off, not a rerun of today's model over old games, so
they make an honest track record.

Only the full-strength column (MODEL_HOME_PROB) is used: the injury-adjusted
one depends on the scraped injury report, which must not reach the public
API. A game counts when its last pre-tip prediction was logged within
``max_lead`` of tip-off; one logged days earlier (the host was down) is left
out and counted separately.

Pure functions: DataFrames in, dicts out.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from nba_insights.analysis.markets import schedule_games

MAX_LEAD = pd.Timedelta(hours=36)
RECENT_DAYS = 7
EPSILON = 1e-6
GAME_LENGTH = pd.Timedelta(hours=3)  # tip-off to expected final, as in ingest.client
PENDING_WINDOW = pd.Timedelta(hours=48)  # a postponed game stops counting after this


def logged_predictions(
    snapshots: pd.DataFrame, max_lead: pd.Timedelta | None = MAX_LEAD
) -> pd.DataFrame:
    """The last full-strength prediction logged before each game's tip-off.

    One row per GAME_ID: HOME_WIN_PROB and LOGGED_AT. With *max_lead*, games
    whose last pre-tip prediction is older than that are dropped.
    """
    columns = ["GAME_ID", "HOME_WIN_PROB", "LOGGED_AT"]
    needed = {"GAME_ID", "SNAPSHOT_AT", "TIP_UTC", "MODEL_HOME_PROB"}
    if snapshots.empty or not needed <= set(snapshots.columns):
        return pd.DataFrame(columns=columns)
    pre = snapshots[
        (snapshots["SNAPSHOT_AT"] < snapshots["TIP_UTC"]) & snapshots["MODEL_HOME_PROB"].notna()
    ]
    last = pre.sort_values("SNAPSHOT_AT").groupby("GAME_ID").tail(1)
    if max_lead is not None:
        last = last[last["TIP_UTC"] - last["SNAPSHOT_AT"] <= max_lead]
    return (
        last.rename(columns={"MODEL_HOME_PROB": "HOME_WIN_PROB", "SNAPSHOT_AT": "LOGGED_AT"})[
            columns
        ]
        .astype({"GAME_ID": str})
        .reset_index(drop=True)
    )


def missed_game_days(
    snapshots: pd.DataFrame,
    schedule: pd.DataFrame,
    *,
    max_lead: pd.Timedelta = MAX_LEAD,
    now: pd.Timestamp | None = None,
) -> list[dict[str, Any]]:
    """Runs of game days the markets job logged nothing for (the host was down).

    A game day is missed when none of its games has *any* snapshot row
    (prices, with or without a model value) within *max_lead* before
    tip-off: the tracker wasn't running. A day it ran but the model was
    unavailable is not a gap (those games show up as logged too early).
    One unlisted market can't make a day missed, and days without games
    never count, so the All-Star break is not a gap. Only days after the
    first snapshot whose *last* game has tipped by *now* are judged, so a
    tracker that comes back mid-day isn't reported as missing it. Consecutive missed game days (in
    schedule order) form one run: ``start``, ``end`` (YYYY-MM-DD),
    ``game_days`` and ``games``. Oldest first.
    """
    if snapshots.empty or schedule.empty or "SNAPSHOT_AT" not in snapshots.columns:
        return []
    now = now or pd.Timestamp.now(tz="UTC")
    games = schedule_games(schedule)
    first = pd.Timestamp(snapshots["SNAPSHOT_AT"].min())
    games = games[(games["TIP_UTC"] > first)]
    days = games.groupby("GAME_DATE").agg(last_tip=("TIP_UTC", "max"), games=("GAME_ID", "size"))
    days = days[days["last_tip"] <= now].sort_index()
    if days.empty:
        return []
    lead = snapshots["TIP_UTC"] - snapshots["SNAPSHOT_AT"]
    running = snapshots[(lead > pd.Timedelta(0)) & (lead <= max_lead)]
    covered_ids = set(running["GAME_ID"].astype(str))
    covered = games[games["GAME_ID"].isin(covered_ids)]["GAME_DATE"].unique()
    days["missed"] = ~days.index.isin(covered)
    runs: list[dict[str, Any]] = []
    for date, day in days.iterrows():
        if not day["missed"]:
            continue
        previous = days.index.get_loc(date) - 1
        if runs and previous >= 0 and days.index[previous] == runs[-1]["end"]:
            runs[-1].update(end=date, game_days=runs[-1]["game_days"] + 1)
            runs[-1]["games"] += int(day["games"])
        else:
            runs.append({"start": date, "end": date, "game_days": 1, "games": int(day["games"])})
    return runs


def describe_gap(run: dict[str, Any]) -> str:
    """'Dec 9-16 (8 game days, 58 games)' for a :func:`missed_game_days` run."""
    start, end = pd.Timestamp(run["start"]), pd.Timestamp(run["end"])
    if start == end:
        span = f"{start:%b} {start.day}"
    elif start.month == end.month:
        span = f"{start:%b} {start.day}–{end.day}"
    else:
        span = f"{start:%b} {start.day}–{end:%b} {end.day}"
    days = "1 game day" if run["game_days"] == 1 else f"{run['game_days']} game days"
    games = "1 game" if run["games"] == 1 else f"{run['games']} games"
    return f"{span} ({days}, {games})"


def _summary(scored: pd.DataFrame) -> dict[str, Any]:
    if scored.empty:
        return {"games": 0, "correct": 0, "accuracy": None, "log_loss": None, "brier": None}
    p = scored["HOME_WIN_PROB"].clip(EPSILON, 1 - EPSILON)
    y = scored["HOME_WIN"]
    return {
        "games": len(scored),
        "correct": int(scored["CORRECT"].sum()),
        "accuracy": float(scored["CORRECT"].mean()),
        "log_loss": float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean()),
        "brier": float(((scored["HOME_WIN_PROB"] - y) ** 2).mean()),
    }


def _game(row: Any) -> dict[str, Any]:
    def score(value: Any) -> int | None:
        return None if pd.isna(value) else int(value)

    return {
        "game_id": row.GAME_ID,
        "away": row.AWAY,
        "home": row.HOME,
        "tipoff": row.TIP_UTC.isoformat(),
        "home_win_prob": float(row.HOME_WIN_PROB),
        "away_score": score(row.AWAY_SCORE),
        "home_score": score(row.HOME_SCORE),
        "home_win": bool(row.HOME_WIN == 1),
        "correct": bool(row.CORRECT),
        "logged_at": row.LOGGED_AT.isoformat(),
    }


def track_record(
    snapshots: pd.DataFrame,
    schedule: pd.DataFrame,
    *,
    max_lead: pd.Timedelta = MAX_LEAD,
    recent_days: int = RECENT_DAYS,
    now: pd.Timestamp | None = None,
) -> dict[str, Any]:
    """Score logged pre-game picks against final results.

    *snapshots* is the markets snapshot log; *schedule* the stats.nba.com
    season schedule. Returns ``since`` (first scored game date),
    ``last_day`` (the latest game day with scored games: summary plus each
    game), ``recent`` (the *recent_days* ending on that day), ``season_to_date``,
    ``logged_too_early`` (finished games whose only predictions predate
    *max_lead*), ``last_logged_at`` (the newest snapshot of any game) and
    ``results_pending``: games with a logged prediction that should have
    ended by *now* (within the last two days) but have no final score in
    *schedule*, i.e. its results are behind and those games aren't scored.
    A pick is the side the model gave at least 50%.
    """
    last_logged = (
        pd.Timestamp(snapshots["SNAPSHOT_AT"].max()).isoformat()
        if not snapshots.empty and "SNAPSHOT_AT" in snapshots
        else None
    )
    empty: dict[str, Any] = {
        "since": None,
        "last_day": None,
        "recent": {"days": recent_days, **_summary(pd.DataFrame())},
        "season_to_date": _summary(pd.DataFrame()),
        "logged_too_early": 0,
        "last_logged_at": last_logged,
        "results_pending": 0,
        "picks": [],
    }
    predictions = logged_predictions(snapshots, max_lead)
    if predictions.empty and snapshots.empty:
        return empty

    games = schedule_games(schedule).assign(
        AWAY_SCORE=schedule["awayTeam_score"].to_numpy(),
        HOME_SCORE=schedule["homeTeam_score"].to_numpy(),
    )
    finished = games.dropna(subset=["HOME_WIN"])
    scored = finished.merge(predictions, on="GAME_ID")
    logged_ids = logged_predictions(snapshots, None)[["GAME_ID"]]
    empty["logged_too_early"] = len(finished.merge(logged_ids, on="GAME_ID")) - len(scored)
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    ends = games["TIP_UTC"] + GAME_LENGTH
    overdue = games[games["HOME_WIN"].isna() & (ends <= now) & (ends > now - PENDING_WINDOW)]
    empty["results_pending"] = len(overdue.merge(logged_ids, on="GAME_ID"))
    if scored.empty:
        return empty

    scored["CORRECT"] = (scored["HOME_WIN_PROB"] >= 0.5) == (scored["HOME_WIN"] == 1)
    dates = pd.to_datetime(scored["GAME_DATE"])
    last_date = dates.max()
    last = scored[dates == last_date].sort_values(["TIP_UTC", "GAME_ID"])
    recent = scored[dates > last_date - pd.Timedelta(days=recent_days)]
    return {
        **empty,
        "since": dates.min().strftime("%Y-%m-%d"),
        "last_day": {
            "date": last_date.strftime("%Y-%m-%d"),
            **_summary(last),
            "results": [_game(row) for row in last.itertuples(index=False)],
        },
        "recent": {"days": recent_days, **_summary(recent)},
        "season_to_date": _summary(scored),
        "picks": [
            {
                "game_id": row.GAME_ID,
                "home_win_prob": float(row.HOME_WIN_PROB),
                "correct": bool(row.CORRECT),
            }
            for row in scored.itertuples(index=False)
        ],
    }
