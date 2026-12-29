"""Feature engineering for the ML models. Pure pandas, no I/O.

Inputs are LeagueGameFinder frames (team mode: two rows per game; player
mode: one row per player per game). Every rolling feature is shifted one
game so a row's features describe form *entering* that game — the models
never see the game they are predicting.

Beyond raw scoring form, each team-game row carries Dean Oliver's four
factors (eFG%, TOV%, OREB%, FT rate), possession estimates (pace) and
per-100 ratings (ORtg/DRtg), all derived from the box columns of the same
frame plus the opponent's row joined on GAME_ID — no extra endpoints.
"""

from __future__ import annotations

from collections.abc import Mapping

import pandas as pd

REST_CAP = 10  # days; longer breaks (injury, all-star) aren't "more rested"
# game logs date games by their US Eastern calendar day
GAME_DAY_TZ = "America/New_York"
# tip-off to expected final (as ingest.client's GAME_LENGTH)
SLATE_GAME_LENGTH = pd.Timedelta(hours=3)

# neutral fill values when opponent/team context is unavailable
_LEAGUE_AVG_DRTG = 112.0
_LEAGUE_AVG_PACE = 99.0
_LEAGUE_AVG_MISSING = 57.0  # league-mean expected minutes out per team-game

# rolling form columns produced by team_form_features / team_form_snapshot
TEAM_FORM_COLS = [
    "form_win_pct",
    "form_pts",
    "form_net",
    "form_efg",
    "form_tov_pct",
    "form_oreb_pct",
    "form_ft_rate",
    "form_pace",
    "form_ortg",
    "form_drtg",
]

OUTCOME_FEATURES = [f"{c}_diff" for c in TEAM_FORM_COLS] + [
    "rest_diff",
    "b2b_diff",
    "three_in_four_diff",
    "missing_min_diff",
    "elo_diff",
]

# The projected stat line: PTS first (the headline), then the rest of the box.
# BLK was built and rejected (2026-07-15): every rate-stage and single-stage
# variant lost to the player's own 10-game average on the holdout (best 0.531
# vs 0.522 MAE) — blocks are too rare for regression to beat the form
# average, so blocks are shown as that labeled average instead.
STAT_LINE = ["PTS", "REB", "AST", "STL", "FG3M"]


def stat_rate_col(stat: str) -> str:
    """Per-minute EWMA column for *stat*; PTS keeps its original name."""
    return "rate_ewm" if stat == "PTS" else f"{stat.lower()}_rate_ewm"


def stat_baseline_col(stat: str) -> str:
    """The player's own 10-game average for *stat* (the baseline to beat)."""
    return f"{stat.lower()}_r10"


POINTS_FEATURES = [
    "pts_r5",
    "pts_r10",
    "min_r5",
    "fga_r5",
    "home",
    "rest_days",
    "opp_form_net",
    "opp_form_drtg",
    "opp_form_pace",
    "rate_ewm",
    "min_ewm",
    "own_missing_min",
]

_BOX_COLS = ["PTS", "FGM", "FGA", "FG3M", "FTM", "FTA", "TOV", "OREB", "DREB"]

_FORM_SOURCES = {
    "form_win_pct": "win",
    "form_pts": "PTS",
    "form_net": "PLUS_MINUS",
    "form_efg": "efg",
    "form_tov_pct": "tov_pct",
    "form_oreb_pct": "oreb_pct",
    "form_ft_rate": "ft_rate",
    "form_pace": "pace",
    "form_ortg": "ortg",
    "form_drtg": "drtg",
}


def _prepare(games: pd.DataFrame) -> pd.DataFrame:
    df = games.copy()
    df["GAME_DATE"] = pd.to_datetime(df["GAME_DATE"])
    df["home"] = df["MATCHUP"].str.contains("vs.", regex=False).astype(int)
    df["win"] = (df["WL"] == "W").astype(int)
    return df


def _rest_days(dates: pd.Series) -> pd.Series:
    rest = dates.diff().dt.days
    return rest.clip(upper=REST_CAP).fillna(REST_CAP)


def _with_derived_stats(df: pd.DataFrame) -> pd.DataFrame:
    """Attach per-game four factors, possessions, pace, and ratings.

    Requires the opponent's box columns, joined on GAME_ID.
    """
    opp = df[["GAME_ID", "TEAM_ID", *_BOX_COLS]].rename(
        columns={"TEAM_ID": "OPP_TEAM_ID", **{c: f"OPP_{c}" for c in _BOX_COLS}}
    )
    df = df.merge(opp, on="GAME_ID")
    df = df[df["OPP_TEAM_ID"] != df["TEAM_ID"]].copy()

    poss = df["FGA"] + 0.44 * df["FTA"] - df["OREB"] + df["TOV"]
    opp_poss = df["OPP_FGA"] + 0.44 * df["OPP_FTA"] - df["OPP_OREB"] + df["OPP_TOV"]

    df["efg"] = (df["FGM"] + 0.5 * df["FG3M"]) / df["FGA"]
    df["tov_pct"] = df["TOV"] / poss
    df["oreb_pct"] = df["OREB"] / (df["OREB"] + df["OPP_DREB"])
    df["ft_rate"] = df["FTM"] / df["FGA"]
    df["pace"] = (poss + opp_poss) / 2
    df["ortg"] = 100 * df["PTS"] / poss
    df["drtg"] = 100 * df["OPP_PTS"] / opp_poss
    return df


def prior_minute_rates(prior_player_games: pd.DataFrame) -> pd.Series:
    """Per player: previous-season minutes per team game (82-game basis).

    Used to seed availability expectations at the start of a season, when a
    player has no current-season history yet. Indexed by PLAYER_ID.
    """
    pg = prior_player_games.copy()
    pg["MIN"] = pd.to_numeric(pg["MIN"], errors="coerce").fillna(0)
    return pg.groupby("PLAYER_ID")["MIN"].sum() / 82


def availability_features(
    team_games: pd.DataFrame,
    player_games: pd.DataFrame,
    prior_rates: pd.Series | None = None,
    prior_weight: float = 20.0,
) -> pd.DataFrame:
    """Expected minutes missing per team-game, derived from absences.

    A player with no player-game row for one of their team's games didn't
    play (injury, rest, DNP — indistinguishable, and mostly irrelevant for
    prediction). Each absentee is weighted by the minutes they were expected
    to play: current-season cumulative minutes per team game (shifted —
    pre-game knowledge only), blended with *prior_rates* (last season's
    minutes per game) counting as *prior_weight* pseudo-games, so a star
    missing the season opener still registers. Returns one row per
    (GAME_ID, TEAM_ID) with missing_min.
    """
    tg = _prepare(team_games)[["GAME_ID", "TEAM_ID", "GAME_DATE"]]
    pg = player_games[["GAME_ID", "TEAM_ID", "PLAYER_ID", "MIN"]].copy()
    pg["MIN"] = pd.to_numeric(pg["MIN"], errors="coerce").fillna(0)

    out = []
    for team_id, games in tg.groupby("TEAM_ID"):
        games = games.sort_values("GAME_DATE")
        # games × players minutes matrix; NaN = did not play
        matrix = (
            pg[pg["TEAM_ID"] == team_id]
            .pivot_table(index="GAME_ID", columns="PLAYER_ID", values="MIN")
            .reindex(games["GAME_ID"])
        )
        seed = pd.Series(0.0, index=matrix.columns)
        if prior_rates is not None:
            seed = prior_rates.reindex(matrix.columns).fillna(0.0)
        n_prior = pd.Series(range(len(matrix)), index=matrix.index, dtype=float)
        cum = matrix.fillna(0).cumsum().shift(1).fillna(0.0)
        expected = (cum + seed * prior_weight).div(n_prior + prior_weight, axis=0)
        missing = expected.where(matrix.isna()).sum(axis=1)
        out.append(
            pd.DataFrame(
                {"GAME_ID": matrix.index, "TEAM_ID": team_id, "missing_min": missing.values}
            )
        )
    return pd.concat(out, ignore_index=True)


def prior_team_form(prior_team_games: pd.DataFrame) -> pd.DataFrame:
    """Per-team means of every form source stat over a (prior) season.

    Used to seed season-to-date form at the start of the next season, so
    the outcome model has features from game 1 instead of dropping each
    team's first ~10 games. Indexed by TEAM_ID.
    """
    df = _with_derived_stats(_prepare(prior_team_games))
    return df.groupby("TEAM_ID").agg({source: "mean" for source in set(_FORM_SOURCES.values())})


FORM_PRIOR_WEIGHT = 10.0  # prior-season mean counts as this many pseudo-games


def team_form_features(
    team_games: pd.DataFrame,
    window: int | None = 10,
    player_games: pd.DataFrame | None = None,
    prior_rates: pd.Series | None = None,
    elo: pd.DataFrame | None = None,
    form_priors: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Per team-game rolling form, shifted so each row is pre-game knowledge.

    One row per team per game: fatigue flags (rest_days, b2b, three_in_four
    — known pre-game, unshifted), rolling form over the previous *window*
    games (or season-to-date when ``window=None``, minimum 10 games) for
    every column in TEAM_FORM_COLS, and win (the label). Early games
    without enough history are NaN and dropped by callers.

    With *player_games*, each row also carries missing_min — the expected
    minutes absent from that game's roster (see availability_features);
    without it the column is 0.
    """
    df = _with_derived_stats(_prepare(team_games))
    if player_games is not None:
        df = df.merge(
            availability_features(team_games, player_games, prior_rates=prior_rates),
            on=["GAME_ID", "TEAM_ID"],
        )
    else:
        df["missing_min"] = 0.0
    if elo is not None:
        df = df.merge(elo, on=["GAME_ID", "TEAM_ID"], how="left")
    else:
        df["elo"] = 0.0  # neutral: both sides equal, elo_diff = 0
    df = df.sort_values(["TEAM_ID", "GAME_DATE"]).reset_index(drop=True)
    grouped = df.groupby("TEAM_ID", sort=False)

    df["rest_days"] = grouped["GAME_DATE"].transform(_rest_days)
    # pre-game fatigue flags: back-to-back, and third game in four days
    gap1 = grouped["GAME_DATE"].transform(lambda s: (s - s.shift(1)).dt.days)
    gap2 = grouped["GAME_DATE"].transform(lambda s: (s - s.shift(2)).dt.days)
    df["b2b"] = (gap1 == 1).astype(int)
    df["three_in_four"] = ((gap2 <= 3) & gap2.notna()).astype(int)

    if window is None and form_priors is not None:
        # season-to-date seeded with prior-season means: defined from game 1
        league_prior = form_priors.mean()
        for team_id, g in df.groupby("TEAM_ID", sort=False):
            prior = form_priors.loc[team_id] if team_id in form_priors.index else league_prior
            n = pd.Series(range(len(g)), index=g.index, dtype=float)
            for col, source in _FORM_SOURCES.items():
                cum = g[source].shift(1).cumsum().fillna(0.0)
                df.loc[g.index, col] = (prior[source] * FORM_PRIOR_WEIGHT + cum) / (
                    FORM_PRIOR_WEIGHT + n
                )
    else:
        for col, source in _FORM_SOURCES.items():
            if window is None:
                df[col] = grouped[source].transform(
                    lambda s: s.shift(1).expanding(min_periods=10).mean()
                )
            else:
                df[col] = grouped[source].transform(
                    lambda s, w=window: s.shift(1).rolling(w).mean()
                )

    keep = [
        "GAME_ID",
        "GAME_DATE",
        "TEAM_ID",
        "TEAM_ABBREVIATION",
        "home",
        "rest_days",
        "b2b",
        "three_in_four",
        "missing_min",
        "elo",
        *TEAM_FORM_COLS,
        "win",
    ]
    return df[keep]


def game_matchup_frame(team_form: pd.DataFrame) -> pd.DataFrame:
    """One row per game: home-minus-away differentials + home_win label.

    Games where either side lacks a full form window are dropped.
    """
    home = team_form[team_form["home"] == 1]
    away = team_form[team_form["home"] == 0]
    merged = home.merge(away, on="GAME_ID", suffixes=("_h", "_a"))

    out = pd.DataFrame(
        {
            "GAME_ID": merged["GAME_ID"],
            "GAME_DATE": merged["GAME_DATE_h"],
            "home_team": merged["TEAM_ABBREVIATION_h"],
            "away_team": merged["TEAM_ABBREVIATION_a"],
            "rest_diff": merged["rest_days_h"] - merged["rest_days_a"],
            "b2b_diff": merged["b2b_h"] - merged["b2b_a"],
            "three_in_four_diff": merged["three_in_four_h"] - merged["three_in_four_a"],
            "missing_min_diff": merged["missing_min_h"] - merged["missing_min_a"],
            "elo_diff": merged["elo_h"] - merged["elo_a"],
            "home_win": merged["win_h"],
        }
    )
    for col in TEAM_FORM_COLS:
        out[f"{col}_diff"] = merged[f"{col}_h"] - merged[f"{col}_a"]
    return out.dropna(subset=[*OUTCOME_FEATURES, "home_win"]).reset_index(drop=True)


def team_form_snapshot(
    team_games: pd.DataFrame,
    window: int | None = None,
    form_priors: pd.DataFrame | None = None,
    prior_weight: float = FORM_PRIOR_WEIGHT,
    team_codes: Mapping[int, str] | None = None,
) -> pd.DataFrame:
    """Current form per team (season-to-date, or the most recent *window* games).

    Unlike :func:`team_form_features` this is not shifted — it summarises
    everything played so far, i.e. form entering each team's *next* game.
    The default (``window=None``, season-to-date) matches how the shipped
    outcome model is trained. One row per team, indexed by
    TEAM_ABBREVIATION, columns TEAM_FORM_COLS plus last_game_date.

    With *form_priors* (see :func:`prior_team_form`; season-to-date only)
    each mean is shrunk toward the team's prior-season mean, the prior
    counting as *prior_weight* pseudo-games — the same seeding the outcome
    model is trained with, so early-season serving features match the
    training distribution instead of being raw small-sample means.

    *team_codes* (TEAM_ID -> tricode) lists every team that should appear.
    Early in a season some teams have not played yet; with priors they get
    their prior-season form (zero games of evidence) instead of vanishing,
    so the team list, matchups, and forecasts cover the whole league from
    opening night.
    """
    df = _with_derived_stats(_prepare(team_games))
    df = df.sort_values(["TEAM_ID", "GAME_DATE"])
    tail = df.groupby("TEAM_ABBREVIATION", sort=False)
    scoped = tail.tail(window) if window is not None else df
    grouped = scoped.groupby("TEAM_ABBREVIATION")
    snap = grouped.agg(
        **{form: (source, "mean") for form, source in _FORM_SOURCES.items()},
        last_game_date=("GAME_DATE", "max"),
    )
    if form_priors is not None and window is None:
        n = grouped.size()
        team_ids = grouped["TEAM_ID"].last()
        if team_codes:
            unplayed = {code: tid for tid, code in team_codes.items() if code not in snap.index}
            if unplayed:
                snap = snap.reindex(snap.index.union(list(unplayed)))
                n = n.reindex(snap.index).fillna(0)
                team_ids = team_ids.reindex(snap.index).fillna(pd.Series(unplayed))
        league_prior = form_priors.mean()
        priors = form_priors.reindex(team_ids.astype(int).to_numpy()).fillna(league_prior)
        priors.index = team_ids.index
        for form, source in _FORM_SOURCES.items():
            observed = snap[form].fillna(0) * n
            snap[form] = (priors[source] * prior_weight + observed) / (prior_weight + n)
    return snap


def team_rest_features(
    team_games: pd.DataFrame, tipoff: pd.Timestamp | None = None
) -> pd.DataFrame:
    """Rest and fatigue flags per team entering a game on *tipoff*'s date.

    One row per TEAM_ABBREVIATION: rest_days (days since last game, capped
    at REST_CAP), b2b, three_in_four — the same pre-game flags the outcome
    model is trained on, computed from each team's last two played games.
    """
    df = _prepare(team_games).sort_values("GAME_DATE")
    when = pd.Timestamp(tipoff) if tipoff is not None else pd.Timestamp.now(tz="UTC")
    if when.tzinfo is not None:
        # an aware tip-off (UTC) -> its Eastern game day; a 7:30 pm ET tip is
        # 00:30 UTC the next day
        when = when.tz_convert(GAME_DAY_TZ).tz_localize(None)
    date = when.normalize()
    rows = {}
    for team, dates in df.groupby("TEAM_ABBREVIATION")["GAME_DATE"]:
        recent = dates.tail(2).tolist()
        gap1 = (date - recent[-1]).days
        rows[team] = {
            "rest_days": float(min(max(gap1, 0), REST_CAP)),
            "b2b": int(gap1 == 1),
            "three_in_four": int(len(recent) == 2 and (date - recent[-2]).days <= 3),
        }
    return pd.DataFrame.from_dict(rows, orient="index")


def matchup_features(
    snapshot: pd.DataFrame,
    home_team: str,
    away_team: str,
    rest_diff: float = 0.0,
    b2b_diff: float = 0.0,
    three_in_four_diff: float = 0.0,
    home_missing_min: float = 0.0,
    away_missing_min: float = 0.0,
) -> pd.DataFrame:
    """Single-row outcome-model input for a matchup between two teams.

    If the snapshot carries an ``elo`` column (see ml.elo.current_elo), the
    Elo differential is included; otherwise it is neutral (0).
    """
    h, a = snapshot.loc[home_team], snapshot.loc[away_team]
    row = {f"{col}_diff": h[col] - a[col] for col in TEAM_FORM_COLS}
    row.update(
        rest_diff=rest_diff,
        b2b_diff=b2b_diff,
        three_in_four_diff=three_in_four_diff,
        missing_min_diff=home_missing_min - away_missing_min,
        elo_diff=(h["elo"] - a["elo"]) if "elo" in snapshot.columns else 0.0,
    )
    return pd.DataFrame([row])


def tipoff_utc(schedule: pd.DataFrame) -> pd.Series:
    """Real UTC tip-off times from a schedule frame (see :func:`upcoming_games`).

    ``gameDateTimeUTC`` where present; a row missing it falls back to
    ``gameDateTimeEst`` read as Eastern wall-clock time.
    """
    tip = pd.Series(pd.NaT, index=schedule.index, dtype="datetime64[ns, UTC]")
    if "gameDateTimeUTC" in schedule:
        tip = pd.to_datetime(
            schedule["gameDateTimeUTC"], format="ISO8601", utc=True, errors="coerce"
        )
    if "gameDateTimeEst" in schedule and tip.isna().any():
        wall = pd.to_datetime(
            schedule["gameDateTimeEst"], format="ISO8601", utc=True, errors="coerce"
        )
        eastern = (
            wall.dt.tz_localize(None)
            .dt.tz_localize(GAME_DAY_TZ, ambiguous="NaT", nonexistent="shift_forward")
            .dt.tz_convert("UTC")
        )
        tip = tip.fillna(eastern)
    return tip


def upcoming_games(schedule: pd.DataFrame, today: pd.Timestamp | None = None) -> pd.DataFrame:
    """The next slate of unfinished games: one row per game, tricodes + tipoff.

    A game stays on the slate until it is final or expected to be over
    (tip-off plus :data:`SLATE_GAME_LENGTH`; a cached schedule can still call
    a finished game scheduled), so tonight's games in progress stay on it.
    Returns the earliest such Eastern game day's games only; empty frame in
    the offseason. ``tipoff`` is UTC.

    The schedule's ``gameDateTimeEst`` is Eastern wall-clock time despite its
    "Z" suffix (3:00 pm ET reads ``15:00:00Z``); ``gameDateTimeUTC`` is the
    real UTC time and is preferred.
    """
    df = schedule.copy()
    df["tipoff"] = tipoff_utc(df)
    today = today or pd.Timestamp.now(tz="UTC")
    unfinished = (df["gameStatus"] != 3) & (df["tipoff"] + SLATE_GAME_LENGTH >= today)
    pending = df[unfinished].sort_values("tipoff")
    if pending.empty:
        return pd.DataFrame(columns=["home", "away", "tipoff"])
    game_day = pending["tipoff"].dt.tz_convert(GAME_DAY_TZ).dt.date
    slate = pending[game_day == game_day.iloc[0]]
    return pd.DataFrame(
        {
            "home": slate["homeTeam_teamTricode"].to_numpy(),
            "away": slate["awayTeam_teamTricode"].to_numpy(),
            "tipoff": slate["tipoff"].to_numpy(),
        }
    )


def player_game_features(
    player_games: pd.DataFrame, team_form: pd.DataFrame | None = None
) -> pd.DataFrame:
    """Per player-game features (pre-game knowledge only) with PTS target.

    *team_form* (from :func:`team_form_features`) supplies the opponent's
    rolling net rating, defensive rating, and pace; without it those
    features sit at league-neutral values, which keeps the function usable
    on a lone player log.
    """
    df = _prepare(player_games)
    df["MIN"] = pd.to_numeric(df["MIN"], errors="coerce").fillna(0)
    df = df.sort_values(["PLAYER_ID", "GAME_DATE"]).reset_index(drop=True)
    grouped = df.groupby("PLAYER_ID", sort=False)

    df["rest_days"] = grouped["GAME_DATE"].transform(_rest_days)
    for col, source, window in [
        ("pts_r5", "PTS", 5),
        ("pts_r10", "PTS", 10),
        ("min_r5", "MIN", 5),
        ("fga_r5", "FGA", 5),
    ]:
        df[col] = grouped[source].transform(lambda s, w=window: s.shift(1).rolling(w).mean())

    # EWMA form (halflife 10 games): minutes trend plus a per-minute rate and
    # a 10-game average for every stat in the projected line. Stats absent
    # from the input (a lone player log, test fixtures) are skipped.
    df["min_ewm"] = grouped["MIN"].transform(lambda s: s.shift(1).ewm(halflife=10).mean())
    line_cols: list[str] = []
    for stat in STAT_LINE:
        if stat not in df.columns:
            continue
        df[stat] = pd.to_numeric(df[stat], errors="coerce")
        rate = df[stat] / df["MIN"].where(df["MIN"] > 0)
        df[stat_rate_col(stat)] = rate.groupby(df["PLAYER_ID"], sort=False).transform(
            lambda s: s.shift(1).ewm(halflife=10).mean()
        )
        if stat_baseline_col(stat) not in df.columns:
            df[stat_baseline_col(stat)] = grouped[stat].transform(
                lambda s: s.shift(1).rolling(10).mean()
            )
        line_cols += [stat, stat_rate_col(stat), stat_baseline_col(stat)]

    df["opp_form_net"] = 0.0
    df["opp_form_drtg"] = _LEAGUE_AVG_DRTG
    df["opp_form_pace"] = _LEAGUE_AVG_PACE
    df["own_missing_min"] = _LEAGUE_AVG_MISSING
    if team_form is not None:
        opp = team_form[["GAME_ID", "TEAM_ID", "form_net", "form_drtg", "form_pace"]].rename(
            columns={
                "TEAM_ID": "OPP_TEAM_ID",
                "form_net": "j_net",
                "form_drtg": "j_drtg",
                "form_pace": "j_pace",
            }
        )
        df = df.merge(opp, on="GAME_ID", how="left")
        df = df[df["OPP_TEAM_ID"] != df["TEAM_ID"]]
        df["opp_form_net"] = df["j_net"].fillna(0.0)
        df["opp_form_drtg"] = df["j_drtg"].fillna(_LEAGUE_AVG_DRTG)
        df["opp_form_pace"] = df["j_pace"].fillna(_LEAGUE_AVG_PACE)
        df = df.drop(columns=["OPP_TEAM_ID", "j_net", "j_drtg", "j_pace"])
        if "missing_min" in team_form.columns:
            # the player's OWN team's expected minutes out: teammates absent
            # means more shots for whoever plays (usage boost)
            own = team_form[["GAME_ID", "TEAM_ID", "missing_min"]].rename(
                columns={"missing_min": "j_own"}
            )
            df = df.merge(own, on=["GAME_ID", "TEAM_ID"], how="left")
            df["own_missing_min"] = df["j_own"].fillna(_LEAGUE_AVG_MISSING)
            df = df.drop(columns=["j_own"])

    keep = [
        "PLAYER_ID",
        "PLAYER_NAME",
        "GAME_ID",
        "GAME_DATE",
        *POINTS_FEATURES,
        "rate_ewm",
        "min_ewm",
        "own_missing_min",
        "MIN",
        *line_cols,
    ]
    keep = list(dict.fromkeys(keep))  # POINTS_FEATURES overlaps the PTS line columns
    return df[keep].dropna().reset_index(drop=True)


ROTATION_SIZE = 5  # players per team the live projection log (and its record) covers


def rotation_players(
    player_games: pd.DataFrame, team: str, top: int = ROTATION_SIZE, games: int = 5
) -> pd.Series:
    """A team's *top* players by minutes over its last *games* games.

    Only players whose most recent game was for *team* count (a traded
    player shows up on his new team). Minutes average over the team's games,
    so a game a player sat out counts as zero; players with no minutes in
    the window are left out. Returns minutes per game indexed by PLAYER_ID,
    highest first; empty when the team has no games.
    """
    df = player_games.copy()
    df["GAME_DATE"] = pd.to_datetime(df["GAME_DATE"])
    df["MIN"] = pd.to_numeric(df["MIN"], errors="coerce").fillna(0)
    latest = df.sort_values("GAME_DATE").groupby("PLAYER_ID").tail(1)
    current = latest.loc[latest["TEAM_ABBREVIATION"] == team, "PLAYER_ID"]
    team_rows = df[df["TEAM_ABBREVIATION"] == team]
    dates = team_rows["GAME_DATE"].drop_duplicates().nlargest(games)
    if dates.empty:
        return pd.Series(dtype=float, name="MIN")
    recent = team_rows[team_rows["PLAYER_ID"].isin(current) & team_rows["GAME_DATE"].isin(dates)]
    minutes = recent.groupby("PLAYER_ID")["MIN"].sum() / len(dates)
    minutes = minutes[minutes > 0]  # no minutes, no per-minute rates to project from
    return minutes.sort_values(ascending=False, kind="stable").head(top).rename("MIN")


def rotation_player_games(player_games: pd.DataFrame, top: int = ROTATION_SIZE) -> pd.DataFrame:
    """GAME_ID/PLAYER_ID pairs the live log would have projected.

    Each team's :func:`rotation_players` going into each of its games, from
    earlier dates only. A listed player may not have played the game.
    """
    df = player_games.copy()
    df["GAME_DATE"] = pd.to_datetime(df["GAME_DATE"])
    pairs = [
        (game_id, player_id)
        for date, day in df.groupby("GAME_DATE")
        for (game_id, team), _ in day.groupby(["GAME_ID", "TEAM_ABBREVIATION"])
        for player_id in rotation_players(df[df["GAME_DATE"] < date], team, top=top).index
    ]
    return pd.DataFrame(pairs, columns=["GAME_ID", "PLAYER_ID"])


def player_next_game_features(
    player_rows: pd.DataFrame,
    home: bool,
    opp_form_net: float,
    rest_days: float = 2.0,
    opp_form_drtg: float = _LEAGUE_AVG_DRTG,
    opp_form_pace: float = _LEAGUE_AVG_PACE,
    own_missing_min: float = _LEAGUE_AVG_MISSING,
) -> pd.DataFrame:
    """Single-row points-model input for a player's *next* game.

    *player_rows* is that player's slice of a player-games frame; rolling
    stats use their most recent games (unshifted — the next game hasn't
    happened yet). *own_missing_min* defaults to the league-average roster
    absence; pass a real value to model teammates sitting out.
    """
    df = player_rows.copy()
    df["GAME_DATE"] = pd.to_datetime(df["GAME_DATE"])
    df["MIN"] = pd.to_numeric(df["MIN"], errors="coerce").fillna(0)
    df = df.sort_values("GAME_DATE")
    row = {
        "pts_r5": df["PTS"].tail(5).mean(),
        "min_r5": df["MIN"].tail(5).mean(),
        "fga_r5": df["FGA"].tail(5).mean(),
        "home": int(home),
        "rest_days": rest_days,
        "opp_form_net": opp_form_net,
        "opp_form_drtg": opp_form_drtg,
        "opp_form_pace": opp_form_pace,
        "min_ewm": df["MIN"].ewm(halflife=10).mean().iloc[-1],
        "own_missing_min": own_missing_min,
    }
    # Per-minute EWMA and 10-game average for each stat in the line; BLK gets
    # only its average, which is what the product shows for blocks.
    for stat in [*STAT_LINE, "BLK"]:
        if stat not in df.columns:
            continue
        values = pd.to_numeric(df[stat], errors="coerce")
        row[stat_baseline_col(stat)] = values.tail(10).mean()
        if stat in STAT_LINE:
            rate = values / df["MIN"].where(df["MIN"] > 0)
            row[stat_rate_col(stat)] = rate.ewm(halflife=10).mean().iloc[-1]
    return pd.DataFrame([row])
