"""League-wide leaders, form, tracking tables, and the player explorer."""

from __future__ import annotations

import logging
from typing import Annotated
from urllib.parse import urlencode

import pandas as pd
from fastapi import APIRouter, HTTPException, Query

from nba_insights.analysis import (
    TRACKING_CATEGORIES,
    filter_players,
    league_leaders,
    per_minutes_table,
    tracking_table,
)
from nba_insights.analysis.markets import SNAPSHOT_COLUMNS, snapshot_key
from nba_insights.analysis.points_record import points_record
from nba_insights.analysis.track_record import (
    MAX_LEAD,
    describe_gap,
    missed_game_days,
    track_record,
)
from nba_insights.api import schemas
from nba_insights.api.deps import Client, get_outcome_model
from nba_insights.api.schemas import errors
from nba_insights.api.shared import (
    Degradations,
    cache_freshness,
    finite_records,
    snapshot_for_day,
    today,
)
from nba_insights.config import calendar_season, current_season, seasons_since
from nba_insights.errors import EXPECTED_ERRORS, FAILURES, reason_for
from nba_insights.ml.features import (
    GAME_DAY_TZ,
    matchup_features,
    team_form_snapshot,
    team_rest_features,
    upcoming_games,
)
from nba_insights.ml.outcome import why_chips
from nba_insights.ml.projections import projection_key
from nba_insights.serve import league_with_ratings

logger = logging.getLogger(__name__)

router = APIRouter(tags=["league"])


def slate_predictions(client: Client, snapshot: pd.DataFrame) -> list[dict]:
    """Win probability plus rest flags for every game on the next slate.

    *snapshot* is the day's team form snapshot indexed by tricode. Shared by
    League pulse (its slate strip) and Tonight.
    """
    slate = upcoming_games(client.schedule())
    # loaded even for an empty slate: a missing model is reported as degraded,
    # so "no games" is never confused with "can't predict games"
    model = get_outcome_model()
    if slate.empty:
        return []
    rest = team_rest_features(client.team_games(), tipoff=slate["tipoff"].iloc[0])
    games = []
    for game in slate.itertuples():
        fatigue = {}
        flags: dict[str, float | bool | None] = {
            "home_rest_days": None,
            "away_rest_days": None,
            "home_b2b": False,
            "away_b2b": False,
        }
        if game.home in rest.index and game.away in rest.index:
            home_rest, away_rest = rest.loc[game.home], rest.loc[game.away]
            fatigue = {
                "rest_diff": float(home_rest["rest_days"] - away_rest["rest_days"]),
                "b2b_diff": float(home_rest["b2b"] - away_rest["b2b"]),
                "three_in_four_diff": float(
                    home_rest["three_in_four"] - away_rest["three_in_four"]
                ),
            }
            flags = {
                "home_rest_days": float(home_rest["rest_days"]),
                "away_rest_days": float(away_rest["rest_days"]),
                "home_b2b": bool(home_rest["b2b"]),
                "away_b2b": bool(away_rest["b2b"]),
            }
        features = matchup_features(snapshot, game.home, game.away, **fatigue)
        probability = float(model.predict_proba(features).iloc[0])
        try:
            why = why_chips(model.explain(features), game.home, game.away)
        except (TypeError, ValueError):  # a non-linear estimator has no exact split
            why = []
        games.append(
            {
                "home": game.home,
                "away": game.away,
                "tipoff": pd.Timestamp(game.tipoff).isoformat(),
                "home_win_prob": probability,
                **flags,
                "why": why,
            }
        )
    return games


@router.get("/league/tonight", response_model=schemas.Tonight)
def tonight(client: Client) -> dict:
    """The next slate: tip-offs, win chances and rest, for the Tonight screen.

    Projected scorers come from /predict/matchup-players per game and the
    model's record from /league/track-record, so this stays one fast call.
    """
    season = current_season()
    degraded = Degradations("tonight", season=season)
    games: list[dict] = []
    with degraded.section("next_slate"):
        games = slate_predictions(client, snapshot_for_day(today(), client))
    sources = [
        info
        for key in (f"game_finder/T/{season}", f"schedule/{season}")
        if (info := cache_freshness(client, key, season)) is not None
    ]
    game_day = (
        pd.Timestamp(games[0]["tipoff"]).tz_convert(GAME_DAY_TZ).strftime("%Y-%m-%d")
        if games
        else None
    )
    return {
        "season": season,
        "game_day": game_day,
        "games": games,
        "data_as_of": min((info["fetched_at"] for info in sources), default=None),
        "stale": any(info["stale"] for info in sources),
        "degraded": degraded.items,
    }


@router.get("/league/pulse", response_model=schemas.LeaguePulse)
def league_pulse(client: Client, season: str | None = None) -> dict:
    """League leaders and all-team form, shared with Streamlit's League pulse."""
    selected = season or current_season()
    league = league_with_ratings(client, None if selected == current_season() else selected)
    max_gp = int(league["GP"].max()) if "GP" in league and not league.empty else 0
    min_gp = min(20, max(1, max_gp // 2))
    specs = {
        "points": "PTS",
        "assists": "AST",
        "rebounds": "REB",
        "threes": "FG3M",
        "net_rating": "NET_RATING",
        "clutch_net": "CLUTCH_NET_RATING",
    }
    leaders: dict[str, list[dict]] = {}
    for label, stat in specs.items():
        if stat not in league:
            continue
        pool = league
        if stat == "NET_RATING" and "MIN" in league:
            pool = pool[pool["MIN"] >= 24]
        elif stat == "CLUTCH_NET_RATING" and {"MIN", "CLUTCH_GP"} <= set(league.columns):
            pool = pool[(pool["MIN"] >= 24) & (pool["CLUTCH_GP"] >= min_gp)]
        board = league_leaders(pool, stat, top=5, min_gp=min_gp)
        leaders[label] = finite_records(board)

    degraded = Degradations("league_pulse", season=selected)
    next_slate: list[dict] = []
    if selected == current_season():
        day = today()
        indexed_snapshot = snapshot_for_day(day, client)
        snapshot = indexed_snapshot.reset_index()
        with degraded.section("next_slate"):
            # Pulse's strip carries only SlateGame's fields (the schema forbids
            # extras); Tonight serves the rest flags.
            fields = schemas.SlateGame.model_fields
            next_slate = [
                {key: value for key, value in game.items() if key in fields}
                for game in slate_predictions(client, indexed_snapshot)
            ]
    else:
        snapshot = team_form_snapshot(client.team_games(selected)).reset_index()
    if snapshot.columns[0] != "team":
        snapshot = snapshot.rename(columns={snapshot.columns[0]: "team"})
    form_columns = [
        column
        for column in (
            "team",
            "form_win_pct",
            "form_pts",
            "form_net",
            "form_ortg",
            "form_drtg",
            "form_pace",
            "elo",
            "last_game_date",
        )
        if column in snapshot
    ]
    if "form_net" in snapshot:
        snapshot = snapshot.sort_values("form_net", ascending=False)
    return {
        "season": selected,
        "minimum_games": min_gp,
        "leaders": leaders,
        "team_form": finite_records(snapshot[form_columns]),
        "next_slate": next_slate,
        "degraded": degraded.items,
    }


_TRACKING_UNAVAILABLE = {
    "upstream_unavailable": "stats.nba.com did not return this tracking table; try again later.",
    "data_unavailable": "The tracking table came back without the columns this view needs.",
    "default": "This tracking table is temporarily unavailable.",
}


@router.get("/league/points-record", response_model=schemas.PointsRecord)
def points_model_record(client: Client, season: str | None = None) -> dict:
    """How the points model's logged pre-game projections turned out.

    Scores each rotation player's last projection logged before tip-off
    (see analysis.points_record) against the box score.
    """
    selected = season or calendar_season()
    cache = getattr(client, "cache", None)
    log = cache.get(projection_key(selected)) if cache is not None else None
    freshness = None
    if log is None or log.empty:
        record = points_record(pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    else:
        record = points_record(log, client.player_games(selected), client.schedule(selected))
        freshness = cache_freshness(client, f"game_finder/P/{selected}", selected)
    last_logged = (
        pd.Timestamp(log["LOGGED_AT"].max()).isoformat()
        if log is not None and not log.empty
        else None
    )
    return {
        "season": selected,
        **record,
        "last_logged_at": last_logged,
        "current_season": selected == calendar_season(),
        "data_as_of": freshness["fetched_at"] if freshness else None,
        "stale": bool(freshness and freshness["stale"]),
        "note": (
            "Each team's top five by recent minutes: the last projection logged before "
            "tip-off, assuming the usual rotation (no injury inputs), against the box score. "
            "Players who didn't play aren't scored. These players score more, so misses run "
            "larger than the all-player error under Methodology."
        ),
    }


@router.get("/league/track-record", response_model=schemas.TrackRecord)
def model_track_record(
    client: Client, season: str | None = None, include_games: bool = False
) -> dict:
    """How the outcome model's logged pre-game picks turned out.

    Scores the full-strength prediction the markets job logged before each
    tip-off (see analysis.track_record), never a rerun of today's model.
    *include_games* adds every scored game's pick (for Game center).
    """
    selected = season or calendar_season()
    cache = getattr(client, "cache", None)
    snapshots = cache.get(snapshot_key(selected)) if cache is not None else None
    schedule_as_of = None
    missed: list[dict] = []
    if snapshots is None or snapshots.empty:
        snapshots = pd.DataFrame(columns=SNAPSHOT_COLUMNS)
        record = track_record(snapshots, pd.DataFrame())
    else:
        schedule = client.schedule(selected)
        record = track_record(snapshots, schedule)
        missed = [
            {**run, "label": describe_gap(run)} for run in missed_game_days(snapshots, schedule)
        ]
        freshness = cache_freshness(client, f"schedule/{selected}", selected)
        schedule_as_of = freshness["fetched_at"] if freshness else None
    hours = MAX_LEAD.total_seconds() / 3600
    picks = record.pop("picks")
    return {
        "season": selected,
        **record,
        "games": picks if include_games else None,
        "missed_days": missed,
        "schedule_as_of": schedule_as_of,
        "current_season": selected == calendar_season(),
        "max_lead_hours": hours,
        "note": (
            "Each game's last win chance logged before tip-off by the full-strength model "
            f"(no injury adjustment), counted when logged within {hours:g} hours of the game."
        ),
    }


@router.get(
    "/tracking",
    response_model=schemas.Tracking,
    response_model_exclude_unset=True,
    responses=errors(422),
)
def tracking_surface(
    client: Client,
    category: str = "drives",
    scope: str = "player",
    season: str | None = None,
    min_games: Annotated[int, Query(ge=0, le=82)] = 10,
    team: str | None = None,
    query: str | None = None,
    sort: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict:
    """Official tracking/hustle table with definitions and cache freshness."""
    selected = season or current_season()
    if selected not in seasons_since():
        raise HTTPException(422, f"season must be one of {', '.join(seasons_since())}")
    if category not in TRACKING_CATEGORIES:
        raise HTTPException(422, f"category must be one of {', '.join(TRACKING_CATEGORIES)}")
    normalized_scope = scope.capitalize()
    if normalized_scope not in {"Player", "Team"}:
        raise HTTPException(422, "scope must be player or team")
    config = TRACKING_CATEGORIES[category]
    key = (
        f"hustle/{scope.lower()}/{selected}"
        if category == "hustle"
        else f"tracking/{scope.lower()}/{config['measure']}/{selected}"
    )
    endpoint = "LeagueHustleStatsPlayer/Team" if category == "hustle" else "LeagueDashPtStats"
    try:
        frame = (
            client.hustle_stats(selected, normalized_scope)
            if category == "hustle"
            else client.tracking_stats(config["measure"], selected, normalized_scope)
        )
        if normalized_scope == "Team" and "TEAM_ABBREVIATION" not in frame and "TEAM_ID" in frame:
            games = client.team_games(selected)
            if {"TEAM_ID", "TEAM_ABBREVIATION"} <= set(games.columns):
                team_codes = games[["TEAM_ID", "TEAM_ABBREVIATION"]].drop_duplicates(
                    "TEAM_ID", keep="last"
                )
                frame = frame.merge(team_codes, on="TEAM_ID", how="left")
        table, metadata = tracking_table(
            frame,
            category,
            scope=normalized_scope,
            min_games=min_games,
            team=team,
            query=query,
            sort=sort,
            limit=limit,
        )
        cache_info = cache_freshness(client, key, selected)
        source = {
            "status": "available" if not frame.empty else "empty",
            "endpoint": endpoint,
            "provider": "stats.nba.com via nba_api",
            "fetched_at": cache_info.get("fetched_at") if cache_info else None,
            "age_seconds": cache_info.get("age_seconds") if cache_info else None,
            "stale": cache_info.get("stale") if cache_info else None,
            "upstream_rows": int(len(frame)),
            "schema_audit": {
                "available": metadata["available_metrics"],
                "missing": metadata["missing_metrics"],
            },
        }
        return {
            "season": selected,
            **metadata,
            "source": source,
            "count": int(len(table)),
            "records": finite_records(table),
            "share_url": (
                "/app/?"
                + urlencode(
                    {
                        "tracking_category": category,
                        "tracking_scope": scope.lower(),
                        "tracking_season": selected,
                        "tracking_team": team or "",
                        "tracking_min_games": min_games,
                        "tracking_query": query or "",
                    }
                )
                + "#tracking"
            ),
        }
    except EXPECTED_ERRORS as exc:
        reason = reason_for(exc)
        FAILURES.record(reason)
        logger.warning(
            "tracking degraded: category=%s scope=%s season=%s %s",
            category,
            normalized_scope,
            selected,
            reason,
            exc_info=True,
        )
        return {
            "season": selected,
            "category": category,
            "label": config["label"],
            "scope": scope.lower(),
            "definitions": config["metrics"],
            "percentage_metrics": [],
            "minimum_games": min_games,
            "source": {
                "status": "unavailable",
                "endpoint": endpoint,
                "provider": "stats.nba.com via nba_api",
                "reason": reason,
                "detail": _TRACKING_UNAVAILABLE.get(reason, _TRACKING_UNAVAILABLE["default"]),
            },
            "count": 0,
            "records": [],
        }


@router.get("/league/explore", response_model=schemas.LeagueExplore)
def explore_league(
    client: Client,
    season: str | None = None,
    rate: Annotated[str, Query(pattern="^(per_game|per_36)$")] = "per_game",
    min_gp: Annotated[int, Query(ge=0, le=82)] = 0,
    min_min: Annotated[float, Query(ge=0, le=48)] = 0,
    teams: Annotated[list[str] | None, Query()] = None,
    q: str = "",
    sort: str = "PTS",
    order: Annotated[str, Query(pattern="^(asc|desc)$")] = "desc",
) -> dict:
    """Filterable, sortable master player table from Streamlit's Explore page."""
    league = league_with_ratings(client, season)
    if rate == "per_36":
        league = per_minutes_table(league, 36)
    filtered = filter_players(
        league,
        min_gp=min_gp,
        min_min=min_min,
        teams=[team.upper() for team in teams] if teams else None,
        name_query=q,
    )
    columns = [
        column
        for column in (
            "PLAYER_ID",
            "PLAYER_NAME",
            "TEAM_ABBREVIATION",
            "GP",
            "MIN",
            "PTS",
            "REB",
            "AST",
            "STL",
            "BLK",
            "TOV",
            "FG_PCT",
            "FG3M",
            "FG3_PCT",
            "NET_RATING",
            "CLUTCH_NET_RATING",
            "DPM",
        )
        if column in filtered
    ]
    sort_column = sort if sort in columns else "PTS" if "PTS" in columns else columns[0]
    filtered = filtered.sort_values(sort_column, ascending=order == "asc", na_position="last")
    return {
        "season": season or current_season(),
        "rate": rate,
        "count": len(filtered),
        "players": finite_records(filtered[columns]),
    }
