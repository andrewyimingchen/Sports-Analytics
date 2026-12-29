"""Kalshi/Polymarket price tracker: snapshot NBA game prices, score the model.

    uv run python -m nba_insights.markets snapshot   # record current prices
    uv run python -m nba_insights.markets report     # model vs market scorecard
    uv run python -m nba_insights.markets note       # Obsidian game-day note

Each ``snapshot`` run records, for every game that hasn't tipped yet, each
exchange's home-win price next to the outcome model's home-win probability
(full-strength rosters, as served by ``/predict/game``) and, for games in
the latest official injury report, the model's probability with that
report's expected minutes out (see :mod:`nba_insights.injuries`, which each
snapshot also keeps up to date). Run it on a timer
(see deploy/systemd/possession-lab-markets.timer): a game's first snapshot is
its "opening" line, its last one before tip-off its "closing" line. The
nightly schedule refresh then supplies results for ``report``.

The log lives in the cache database under ``markets/snapshots/<season>`` so it
is backed up with everything else. Prices are personal research data: they
stay in this CLI and the internal console, never the public API/PWA.

``note`` writes the day's slate as a Markdown note into a local Obsidian
vault (``--vault`` or ``POSSESSION_LAB_OBSIDIAN_VAULT``): see
:mod:`nba_insights.analysis.slate_note`. Run after each snapshot, it only
rewrites today's note when an injury checkpoint has passed since its last
write, and rewrites the previous game day's note once with its results.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

import pandas as pd

from nba_insights.analysis.injuries import EASTERN, injury_checkpoints
from nba_insights.analysis.markets import (
    MODELS,
    SNAPSHOT_COLUMNS,
    game_lines,
    market_scorecard,
    match_prices,
    opening_closing,
    schedule_games,
    snapshot_key,
)
from nba_insights.analysis.points_record import points_record
from nba_insights.analysis.slate_note import (
    NOTE_FOLDER,
    merge_note,
    note_frontmatter,
    note_name,
    render_note,
    report_label,
    slate_table,
)
from nba_insights.analysis.track_record import describe_gap, missed_game_days
from nba_insights.analysis.track_record import track_record as model_track_record
from nba_insights.config import DRIFT_PATH, calendar_season
from nba_insights.errors import EXPECTED_ERRORS, reason_for
from nba_insights.ingest import NBAClient, serving_client

logger = logging.getLogger(__name__)

VAULT_ENV = "POSSESSION_LAB_OBSIDIAN_VAULT"

# older than the client's 5-minute price cache allows for: a stale fallback
MAX_PRICE_AGE = pd.Timedelta(minutes=10)

# a missing/unreadable model artifact costs only the model column
_MODEL_ERRORS: tuple[type[BaseException], ...] = (*EXPECTED_ERRORS, OSError)


def load_snapshots(client: NBAClient, season: str | None = None) -> pd.DataFrame:
    """Every recorded snapshot row for *season* (empty frame if none yet)."""
    stored = client.cache.get(snapshot_key(season or calendar_season()))
    if stored is None:
        return pd.DataFrame(columns=SNAPSHOT_COLUMNS)
    return stored


def model_probabilities(
    client: NBAClient,
    rows: pd.DataFrame,
    missing: dict[tuple[str, str, str], tuple[float, float]] | None = None,
) -> pd.DataFrame:
    """Outcome-model home-win probabilities per row (NaN when unavailable).

    MODEL_HOME_PROB is the full-strength probability ``/predict/game``
    serves; MODEL_HOME_PROB_INJ adds the injury report's expected minutes
    out (*missing*, keyed by (GAME_DATE, AWAY, HOME)) and is NaN for games
    the latest report doesn't cover.
    """
    # Imported lazily: loading the model and team snapshot is the slow part,
    # and a missing artifact should only cost the model columns.
    from nba_insights.api.shared import snapshot_for_day, today
    from nba_insights.ml import GameOutcomeModel
    from nba_insights.ml.features import matchup_features
    from nba_insights.ml.train import OUTCOME_PATH

    missing = missing or {}
    probs = pd.DataFrame(
        float("nan"), index=rows.index, columns=["MODEL_HOME_PROB", "MODEL_HOME_PROB_INJ"]
    )
    try:
        model = GameOutcomeModel.load(OUTCOME_PATH)
        snapshot = snapshot_for_day(today(), client)
    except _MODEL_ERRORS as error:
        logger.warning("model probabilities unavailable: %s", reason_for(error))
        return probs

    def predict(home: str, away: str, home_min: float = 0.0, away_min: float = 0.0) -> float:
        features = matchup_features(
            snapshot, home, away, home_missing_min=home_min, away_missing_min=away_min
        )
        return round(float(model.predict_proba(features).iloc[0]), 4)

    for index, row in rows.iterrows():
        home, away = row["HOME"], row["AWAY"]
        if home not in snapshot.index or away not in snapshot.index:
            continue
        probs.loc[index, "MODEL_HOME_PROB"] = predict(home, away)
        out = missing.get((row["GAME_DATE"], away, home))
        if out is not None:
            probs.loc[index, "MODEL_HOME_PROB_INJ"] = predict(home, away, *out)
    return probs


LOG_AHEAD = pd.Timedelta(hours=36)  # project games tipping within this


def log_projections(client: NBAClient, now: pd.Timestamp | None = None) -> int:
    """Re-project every upcoming game's rotations and update the projection log.

    Games tipping within :data:`LOG_AHEAD` get each side's top-five rotation
    projected by the points model (no injury inputs); their rows replace the
    previous run's until tip-off (see ml.projections.merge_projection_log).
    Returns the number of player rows written this run. A missing model or
    data source costs only this log, never the price snapshot.
    """
    from nba_insights.api.shared import snapshot_for_day, today
    from nba_insights.ml.features import ROTATION_SIZE
    from nba_insights.ml.performance import PlayerPointsModel
    from nba_insights.ml.projections import (
        merge_projection_log,
        project_rotation,
        projection_key,
        projection_rows,
    )
    from nba_insights.ml.train import POINTS_PATH

    clock_given = now is not None
    now = now or pd.Timestamp.now("UTC")
    season = calendar_season()
    games = schedule_games(client.schedule(season))
    upcoming = games[(games["TIP_UTC"] > now) & (games["TIP_UTC"] <= now + LOG_AHEAD)]
    if upcoming.empty:
        return 0
    try:
        model = PlayerPointsModel.load(POINTS_PATH)
        snapshot = snapshot_for_day(today(), client)
        season_games = client.player_games(season)
    except _MODEL_ERRORS as error:
        logger.warning("points projections unavailable: %s", reason_for(error))
        return 0

    rows: list[dict] = []
    for game in upcoming.to_dict("records"):
        home, away = game["HOME"], game["AWAY"]
        if home not in snapshot.index or away not in snapshot.index:
            continue
        for team, opponent, is_home in ((home, away, True), (away, home, False)):
            players = project_rotation(
                season_games, team, snapshot.loc[opponent], is_home, model, top=ROTATION_SIZE
            )
            rows.extend(projection_rows(game, team, opponent, is_home, players))
    if not rows:
        return 0
    # re-read the clock: a game that tipped while this run worked must keep
    # its earlier, genuinely pre-game rows
    done = now if clock_given else pd.Timestamp.now("UTC")
    fresh = pd.DataFrame(rows).assign(LOGGED_AT=done)
    key = projection_key(season)
    client.cache.put(key, merge_projection_log(client.cache.get(key), fresh, done))
    logger.info("logged %d player projections for %d games", len(rows), fresh["GAME_ID"].nunique())
    return len(rows)


def first_tip_today(games: pd.DataFrame, now: pd.Timestamp) -> pd.Timestamp | None:
    """Earliest tip-off on today's (US Eastern) slate, or None on an off day."""
    today = now.tz_convert(EASTERN).strftime("%Y-%m-%d")
    tips = games.loc[games["GAME_DATE"] == today, "TIP_UTC"]
    return None if tips.empty else tips.min()


def injury_minutes(
    client: NBAClient, now: pd.Timestamp, games: pd.DataFrame
) -> dict[tuple[str, str, str], tuple[float, float]]:
    """Expected minutes out per reported game from the latest injury report.

    Checks for a new report only at the scheduled checkpoints (see
    nba_insights.injuries). Any failure (report, game logs) degrades to {}
    -- no injury column -- rather than costing the price snapshot.
    """
    from nba_insights.injuries import game_missing_minutes, players_out, update_injuries

    try:
        slate = games[games["GAME_DATE"] == now.tz_convert(EASTERN).strftime("%Y-%m-%d")]
        report = update_injuries(
            client, now=now, first_tip=first_tip_today(games, now), slate=slate
        )
        if report.empty:
            return {}
        return game_missing_minutes(report, players_out(client, report))
    except EXPECTED_ERRORS as error:
        logger.warning("injury adjustment unavailable: %s", reason_for(error))
        return {}


def is_fresh(prices: pd.DataFrame, now: pd.Timestamp) -> bool:
    """Whether *prices* came from a fetch within :data:`MAX_PRICE_AGE`."""
    if "FETCHED_AT" not in prices.columns or prices.empty:
        return False
    return bool(now - prices["FETCHED_AT"].max() <= MAX_PRICE_AGE)


def take_snapshot(client: NBAClient, now: pd.Timestamp | None = None) -> tuple[int, int]:
    """Append one snapshot of every upcoming game's prices to the log.

    Returns (rows recorded, sources that failed). A failed exchange is
    logged and skipped so the other one is still recorded.
    """
    now = now or pd.Timestamp.now("UTC")
    # the calendar season, not current_season(): that one stays on last
    # season until opening night has a result, which would miss the opener
    season = calendar_season()
    frames, failures = [], 0
    for name, fetch in (
        ("kalshi", client.kalshi_nba_games),
        ("polymarket", lambda: client.polymarket_nba_games(season)),
    ):
        try:
            prices = fetch()
        except EXPECTED_ERRORS as error:
            failures += 1
            logger.warning("%s prices unavailable: %s", name, reason_for(error))
            continue
        if not is_fresh(prices, now):
            # a failed refresh served the cache's last good copy
            failures += 1
            logger.warning("%s prices are stale; skipping this snapshot", name)
            continue
        frames.append(prices)
    if not frames:
        return 0, failures

    games = schedule_games(client.schedule(season))
    rows = match_prices(games, pd.concat(frames, ignore_index=True), now)
    if rows.empty:
        logger.info("no upcoming games with prices")
        return 0, failures
    rows[["MODEL_HOME_PROB", "MODEL_HOME_PROB_INJ"]] = model_probabilities(
        client, rows, injury_minutes(client, now, games)
    )
    rows = rows[SNAPSHOT_COLUMNS]

    log = load_snapshots(client, season)
    combined = rows if log.empty else pd.concat([log, rows], ignore_index=True)
    client.cache.put(snapshot_key(season), combined)
    logger.info("recorded %d prices (%d snapshot rows total)", len(rows), len(combined))
    return len(rows), failures


def report(client: NBAClient, season: str | None = None, edge: float = 0.03) -> pd.DataFrame:
    """Model-vs-market scorecard over every finished, tracked game.

    One row per (model column, exchange): MODEL is full strength, MODEL_INJ
    injury-adjusted (only games the injury report covered).
    """
    season = season or calendar_season()
    snapshots = load_snapshots(client, season)
    if snapshots.empty:
        return pd.DataFrame()
    games = schedule_games(client.schedule(season))
    lines = opening_closing(snapshots)
    cards = [market_scorecard(lines, games, edge=edge, model=model) for model in MODELS]
    scored = [card for card in cards if not card.empty]
    return pd.concat(scored, ignore_index=True) if scored else pd.DataFrame()


def game_report(client: NBAClient, season: str | None = None) -> pd.DataFrame:
    """Per-game open/close prices beside the model (see analysis.markets.game_lines)."""
    season = season or calendar_season()
    snapshots = load_snapshots(client, season)
    if snapshots.empty:
        return game_lines(pd.DataFrame(), pd.DataFrame())
    return game_lines(opening_closing(snapshots), schedule_games(client.schedule(season)))


def note_path(vault: Path, date: str) -> Path:
    return vault / NOTE_FOLDER / f"{note_name(date)}.md"


def day_injuries(client: NBAClient, date: str) -> tuple[pd.DataFrame, pd.Timestamp | None]:
    """Players listed for *date* in the last report that covered it.

    Reads the logged reports only (no new report check); any failure
    degrades to no injury section.
    """
    from nba_insights.injuries import load_injury_log, players_out

    log = load_injury_log(client)
    if log.empty:
        return pd.DataFrame(), None
    rows = log[log["GAME_DATE"] == date]
    if rows.empty:
        return pd.DataFrame(), None
    report_at = rows["REPORT_AT"].max()
    try:
        return players_out(client, rows[rows["REPORT_AT"] == report_at]), report_at
    except EXPECTED_ERRORS as error:
        logger.warning("injury minutes unavailable: %s", reason_for(error))
        return pd.DataFrame(), report_at


def load_drift(path: Path = DRIFT_PATH) -> dict | None:
    """The pipeline's latest drift report, or None when missing or unreadable."""
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def last_day_record(client: NBAClient, snapshots: pd.DataFrame) -> dict | None:
    """The latest scored game day of the logged win and points calls, or None.

    A failure here never stops the note: the section then says no record.
    """
    from nba_insights.ml.projections import projection_key  # ML import kept lazy, as above

    season = calendar_season()
    try:
        schedule = client.schedule(season)
    except EXPECTED_ERRORS as exc:
        logger.warning("model record unavailable for the note: %s", reason_for(exc))
        return None
    wins = points = None
    # each half on its own: a points-feed failure keeps the winners
    try:
        if not snapshots.empty:
            wins = model_track_record(snapshots, schedule)["last_day"]
    except EXPECTED_ERRORS as exc:
        logger.warning("win record unavailable for the note: %s", reason_for(exc))
    try:
        log = client.cache.get(projection_key(season))
        if log is not None and not log.empty:
            points = points_record(log, client.player_games(season), schedule)["last_day"]
    except EXPECTED_ERRORS as exc:
        logger.warning("points record unavailable for the note: %s", reason_for(exc))
    return {"wins": wins, "points": points}


# a gap ending within this long is still news in the run log
GAP_LOG_WINDOW = pd.Timedelta(days=3)


def missed_days(client: NBAClient, snapshots: pd.DataFrame) -> list[dict]:
    """Runs of game days with no logged picks this season ([] if unknown)."""
    try:
        return missed_game_days(snapshots, client.schedule(calendar_season()))
    except EXPECTED_ERRORS as exc:
        logger.warning("downtime check skipped: %s", reason_for(exc))
        return []


def report_gaps(client: NBAClient, now: pd.Timestamp | None = None) -> list[dict]:
    """Warn in the run log about a recent run of game days with no snapshots.

    The host can be off for days (it was, Dec 10-15) without anything
    saying so; the first run after it comes back logs the gap.
    """
    now = now or pd.Timestamp.now("UTC")
    today = now.tz_convert(EASTERN).normalize().tz_localize(None)
    recent = [
        run
        for run in missed_days(client, load_snapshots(client))
        if pd.Timestamp(run["end"]) >= today - GAP_LOG_WINDOW
    ]
    for run in recent:
        logger.warning(
            "no snapshots were logged for %s: the host was likely off, "
            "so those games have no logged picks",
            describe_gap(run),
        )
    return recent


def note_scorers(
    client: NBAClient,
    date: str,
    games: pd.DataFrame,
    players: pd.DataFrame,
    report_at: pd.Timestamp | None,
    now: pd.Timestamp,
) -> list[dict]:
    """Injury-adjusted top scorers for *date*'s games that haven't tipped.

    Personal note only (the report is scraped; never served by the API).
    Any failure leaves the section empty, never the note.
    """
    from nba_insights.api.shared import snapshot_for_day, today
    from nba_insights.ml.performance import PlayerPointsModel
    from nba_insights.ml.projections import injury_adjusted_scorers
    from nba_insights.ml.train import POINTS_PATH

    upcoming = games[(games["GAME_DATE"] == date) & (games["TIP_UTC"] > now)]
    if upcoming.empty or report_at is None:
        return []
    try:
        from nba_insights.injuries import load_injury_log

        log = load_injury_log(client)
        report = log[(log["GAME_DATE"] == date) & (log["REPORT_AT"] == report_at)]
        pending = set(report.loc[report["STATUS"] == "Not Yet Submitted", "TEAM"])
        covered = set(zip(report["AWAY"], report["HOME"], strict=True))
        listed = report[report["PLAYER"].astype(bool)] if "PLAYER" in report else report.iloc[:0]
        if not listed.empty and players.empty:
            # the report names players but their minutes couldn't be worked out
            # (day_injuries degraded): projecting now would treat them as healthy
            logger.warning(
                "injury-adjusted scorers skipped: the report's players weren't processed"
            )
            return []
        model = PlayerPointsModel.load(POINTS_PATH)
        snapshot = snapshot_for_day(today(), client)
        season_games = client.player_games(calendar_season())
    except _MODEL_ERRORS as error:
        logger.warning("injury-adjusted scorers unavailable: %s", reason_for(error))
        return []
    out = []
    for game in upcoming.sort_values("TIP_UTC").to_dict("records"):
        home, away = game["HOME"], game["AWAY"]
        if home not in snapshot.index or away not in snapshot.index:
            continue
        entry: dict = {"away": away, "home": home, "sides": []}
        if (away, home) not in covered:
            # not in this report: absences unknown, which is not nobody out
            out.append({**entry, "not_in_report": True})
            continue
        waiting = [team for team in (away, home) if team in pending]
        if waiting:
            entry["pending"] = waiting
        for team, opponent, is_home in ((away, home, False), (home, away, True)):
            if team in pending:
                continue
            try:
                entry["sides"].append(
                    injury_adjusted_scorers(
                        season_games, team, snapshot.loc[opponent], is_home, model, players
                    )
                )
            except _MODEL_ERRORS as error:
                logger.warning("scorers for %s unavailable: %s", team, reason_for(error))
        out.append(entry)
    return out


def write_note(
    client: NBAClient,
    vault: Path,
    date: str,
    games: pd.DataFrame,
    now: pd.Timestamp,
    scorecard: pd.DataFrame | None = None,
    drift: dict | None = None,
) -> Path:
    """Write (or refresh) the note for *date*, keeping the owner's own text.

    *drift* defaults to the pipeline's latest drift report (:func:`load_drift`).
    """
    snapshots = load_snapshots(client)
    lines = opening_closing(snapshots[snapshots["GAME_DATE"] == date])
    slate = slate_table(lines, games, date)
    players, report_at = day_injuries(client, date)
    dates = sorted(games["GAME_DATE"].unique())
    position = dates.index(date) if date in dates else None
    frontmatter, block = render_note(
        date,
        slate,
        players=players,
        report_at=report_at,
        scorecard=report(client) if scorecard is None else scorecard,
        updated=now,
        previous=dates[position - 1] if position else None,
        following=(
            dates[position + 1] if position is not None and position + 1 < len(dates) else None
        ),
        drift=load_drift() if drift is None else drift,
        model_record=last_day_record(client, snapshots),
        gaps=missed_days(client, snapshots),
        scorers=note_scorers(client, date, games, players, report_at, now),
    )
    path = note_path(vault, date)
    existing = path.read_text(encoding="utf-8") if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.tmp")
    partial.write_text(merge_note(existing, frontmatter, block), encoding="utf-8")
    partial.replace(path)
    logger.info("wrote %s", path)
    return path


def notes_due(
    vault: Path, games: pd.DataFrame, now: pd.Timestamp, report_at: pd.Timestamp | None = None
) -> list[str]:
    """Game dates whose note should be written now.

    Today's note: when missing, when an injury checkpoint (10:00 ET,
    15:00 ET, 45 minutes before the first tip) has passed since its last
    write, or when it doesn't show today's latest logged report
    (*report_at*). The previous game day's note: once all its games are
    final and the note isn't marked final yet.
    """
    today = now.tz_convert(EASTERN).strftime("%Y-%m-%d")
    due = []
    played = games[games["GAME_DATE"] < today]
    if not played.empty:
        last = played["GAME_DATE"].max()
        if played.loc[played["GAME_DATE"] == last, "HOME_WIN"].notna().all():
            path = note_path(vault, last)
            meta = note_frontmatter(path.read_text(encoding="utf-8")) if path.exists() else {}
            if meta.get("final") != "true":
                due.append(last)
    tips = games.loc[games["GAME_DATE"] == today, "TIP_UTC"]
    if not tips.empty:
        path = note_path(vault, today)
        meta = note_frontmatter(path.read_text(encoding="utf-8")) if path.exists() else {}
        updated = pd.Timestamp(meta["updated"]) if "updated" in meta else None
        passed = [c for c in injury_checkpoints(now, tips.min()) if c <= now]
        shown = meta.get("injury_report")
        new_report = report_at is not None and shown != report_label(report_at)
        if updated is None or (passed and updated < passed[-1]) or new_report:
            due.append(today)
    return due


def latest_report_at(client: NBAClient, now: pd.Timestamp) -> pd.Timestamp | None:
    """When the newest logged report covering today (US Eastern) came out."""
    from nba_insights.injuries import load_injury_log

    log = load_injury_log(client)
    if log.empty:
        return None
    rows = log[log["GAME_DATE"] == now.tz_convert(EASTERN).strftime("%Y-%m-%d")]
    return None if rows.empty else rows["REPORT_AT"].max()


def update_notes(
    client: NBAClient, vault: Path, now: pd.Timestamp | None = None, date: str | None = None
) -> list[Path]:
    """Write the notes that are due (or just *date*'s, unconditionally)."""
    now = now or pd.Timestamp.now("UTC")
    games = schedule_games(client.schedule(calendar_season()))
    dates = [date] if date else notes_due(vault, games, now, latest_report_at(client, now))
    if not dates:
        return []
    scorecard = report(client)
    return [write_note(client, vault, day, games, now, scorecard) for day in dates]


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Kalshi/Polymarket NBA price tracker")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("snapshot", help="record current prices for upcoming games")
    rep = sub.add_parser("report", help="score the model against closing prices")
    rep.add_argument("--season", default=None, metavar="YYYY-YY")
    rep.add_argument(
        "--edge", type=float, default=0.03, help="model-market gap that counts as a disagreement"
    )
    note = sub.add_parser("note", help="write the game-day note into an Obsidian vault")
    note.add_argument(
        "--vault", type=Path, default=None, help=f"vault folder (default: ${VAULT_ENV})"
    )
    note.add_argument(
        "--date", default=None, metavar="YYYY-MM-DD", help="write this day's note now"
    )
    args = parser.parse_args()

    client = serving_client()
    if args.command == "note":
        vault = args.vault or (Path(os.environ[VAULT_ENV]) if os.environ.get(VAULT_ENV) else None)
        if vault is None or not vault.is_dir():
            parser.error(f"pass --vault or set {VAULT_ENV} to an existing vault folder")
        for path in update_notes(client, vault, date=args.date):
            print(path)
        return
    if args.command == "snapshot":
        recorded, failures = take_snapshot(client)
        report_gaps(client)
        try:
            log_projections(client)
        except _MODEL_ERRORS as error:
            logger.warning("points projections not logged: %s", reason_for(error))
        sys.exit(1 if failures and not recorded else 0)

    card = report(client, season=args.season, edge=args.edge)
    if card.empty:
        print("no finished games tracked yet")
        return
    with pd.option_context("display.width", 160, "display.float_format", "{:.3f}".format):
        print(card.to_string(index=False))


if __name__ == "__main__":
    main()
