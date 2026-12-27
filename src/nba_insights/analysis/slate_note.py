"""Game-day slate note for an Obsidian vault (pure, no I/O).

One Markdown note per game day: each game's exchange price next to the
outcome model (full strength and injury-adjusted), the injury report's
notable absences, the model's calibration-drift verdict, the biggest
model-vs-market gaps as a parlay check, and -- once the games are final --
results. :mod:`nba_insights.markets` writes
it (``markets note``); this module only turns frames into text.

The generated part sits between :data:`NOTE_START` and :data:`NOTE_END`
(Obsidian comments, invisible in reading view). Rewrites replace only that
block and the frontmatter, so anything the owner writes below it survives.

Prices and injuries are personal research data (CLAUDE.md guardrails): the
note goes to a local vault, never through the public API/PWA.
"""

from __future__ import annotations

import re

import numpy as np
import pandas as pd

from nba_insights.analysis.injuries import EASTERN
from nba_insights.analysis.markets import PRICE_MAX_AGE
from nba_insights.analysis.track_record import describe_gap

NOTE_START = "%% possession-lab:start %%"
NOTE_END = "%% possession-lab:end %%"
NOTE_FOLDER = "NBA"

# a gap smaller than this is noise (exchange fees alone are ~1-2 cents)
MIN_GAP = 0.03
PARLAY_LEGS = 3
# finished, tracked games before the model's edge counts as evidence
MIN_TRACKED_GAMES = 100
# injury rows shown: players expected to play at least this many minutes
MIN_SHOWN_MINUTES = 5.0
# a drift report older than this means the nightly pipeline missed a run
DRIFT_REPORT_MAX_AGE = pd.Timedelta(hours=36)
STALE_MARK = "⚠️"


def report_label(report_at: pd.Timestamp | None) -> str:
    """How a note names the injury report it shows (naive ET), or ``none``."""
    return "none" if report_at is None else f"{report_at:%Y-%m-%d %H:%M} ET"


def note_name(date: str) -> str:
    """Note title (and file stem) for a game day, e.g. ``2026-11-20 NBA Slate``."""
    return f"{date} NBA Slate"


def slate_table(lines: pd.DataFrame, games: pd.DataFrame, date: str) -> pd.DataFrame:
    """One row per scheduled game on *date* with its latest pre-tip line.

    *lines* is :func:`~nba_insights.analysis.markets.opening_closing` output
    (so "close" means the last snapshot before tip-off seen so far). The
    exchanges are averaged; BID/ASK are the best quotes across them. PROB is
    the injury-adjusted model where the report covered the game, otherwise
    full strength; GAP is PROB minus the market (positive: model likes home).
    PRICE_AT is when the price was taken (the older one if exchanges differ).
    Games without prices keep NaN price columns.
    """
    day = games[games["GAME_DATE"] == date][["GAME_ID", "TIP_UTC", "AWAY", "HOME", "HOME_WIN"]]
    if lines.empty:
        priced = pd.DataFrame(
            columns=["GAME_ID", "OPEN", "PRICE", "PRICE_AT", "BID", "ASK", "MODEL", "MODEL_INJ"]
        )
    else:
        priced = (
            lines.groupby("GAME_ID")
            .agg(
                OPEN=("OPEN_PRICE", "mean"),
                PRICE=("CLOSE_PRICE", "mean"),
                PRICE_AT=("CLOSE_AT", "min"),
                BID=("HOME_BID", "max"),
                ASK=("HOME_ASK", "min"),
                MODEL=("CLOSE_MODEL", "mean"),
                MODEL_INJ=("CLOSE_MODEL_INJ", "mean"),
            )
            .reset_index()
        )
    table = day.merge(priced, on="GAME_ID", how="left").sort_values(["TIP_UTC", "HOME"])
    table["PROB"] = table["MODEL_INJ"].fillna(table["MODEL"])
    table["GAP"] = table["PROB"] - table["PRICE"]
    table["PRICE_AT"] = pd.to_datetime(table["PRICE_AT"], utc=True)
    return table.reset_index(drop=True)


def price_age(slate: pd.DataFrame, now: pd.Timestamp) -> pd.Series:
    """How old each game's price was at tip-off, or at *now* if it hasn't tipped.

    NaT for games without a price.
    """
    return slate["TIP_UTC"].clip(upper=now) - slate["PRICE_AT"]


def parlay_legs(
    slate: pd.DataFrame, n: int = PARLAY_LEGS, min_gap: float = MIN_GAP
) -> pd.DataFrame:
    """The *n* biggest model-over-market sides, each at least *min_gap*.

    Each leg is the side the model likes more than the market: TEAM, PROB
    (model), PRICE (market), RATIO (PROB / PRICE: the expected return per
    unit if the model were right), and WON (1/0, NaN until final).
    """
    rows = []
    for game in slate.dropna(subset=["GAP"]).itertuples():
        home = game.GAP > 0
        won = game.HOME_WIN if home else 1 - game.HOME_WIN
        rows.append(
            {
                "GAME_ID": game.GAME_ID,
                "TEAM": game.HOME if home else game.AWAY,
                "OPPONENT": game.AWAY if home else game.HOME,
                "PROB": game.PROB if home else 1 - game.PROB,
                "PRICE": game.PRICE if home else 1 - game.PRICE,
                "EDGE": abs(game.GAP),
                "WON": won,
            }
        )
    columns = ["GAME_ID", "TEAM", "OPPONENT", "PROB", "PRICE", "EDGE", "WON"]
    legs = pd.DataFrame(rows, columns=columns)
    # an empty frame has object columns, which nlargest rejects
    legs = legs.astype({"EDGE": float})
    legs = legs[legs["EDGE"] >= min_gap].nlargest(n, "EDGE")
    legs["RATIO"] = legs["PROB"] / legs["PRICE"]
    return legs.reset_index(drop=True)


def track_record(scorecard: pd.DataFrame) -> tuple[bool, str]:
    """Whether the model has earned parlays yet, and a one-line summary.

    *scorecard* is ``markets report`` output. It uses the injury-adjusted
    model when it has scored games, otherwise full strength. The model has
    earned it only with at least :data:`MIN_TRACKED_GAMES` finished games
    and a lower log loss than every exchange's closing price.
    """
    if scorecard.empty:
        return False, "No finished games tracked yet: the model has no record against the market."
    model = "MODEL_INJ" if (scorecard["MODEL"] == "MODEL_INJ").any() else "MODEL"
    card = scorecard[scorecard["MODEL"] == model]
    games = int(card["GAMES"].max())
    beats = bool((card["MODEL_LOG_LOSS"] < card["MARKET_LOG_LOSS"]).all())
    label = "injury-adjusted model" if model == "MODEL_INJ" else "model"
    losses = ", ".join(f"{row.SOURCE} {row.MARKET_LOG_LOSS:.3f}" for row in card.itertuples())
    summary = (
        f"{games} finished games with a closing price: {label} log loss "
        f"{card['MODEL_LOG_LOSS'].mean():.3f} vs closing price ({losses}). Lower is better."
    )
    return games >= MIN_TRACKED_GAMES and beats, summary


def _pct(value: float) -> str:
    return "—" if pd.isna(value) else f"{value:.3f}".lstrip("0")


def _gap(game: pd.Series) -> str:
    if pd.isna(game["GAP"]):
        return "—"
    side = game["HOME"] if game["GAP"] > 0 else game["AWAY"]
    text = f"+{abs(game['GAP']):.3f}".replace("0.", ".") + f" {side}"
    return f"**{text}**" if abs(game["GAP"]) >= MIN_GAP else text


def _tip(tip: pd.Timestamp) -> str:
    return tip.tz_convert(EASTERN).strftime("%I:%M %p").lstrip("0")


def _result(game: pd.Series) -> str:
    if pd.isna(game["HOME_WIN"]):
        return ""
    winner = game["HOME"] if game["HOME_WIN"] == 1 else game["AWAY"]
    if pd.isna(game["GAP"]) or abs(game["GAP"]) < MIN_GAP:
        return f"{winner} won"
    hit = (game["GAP"] > 0) == (game["HOME_WIN"] == 1)
    return f"{winner} won {'✅' if hit else '❌'}"


def _price(value: float, stale: bool) -> str:
    return f"{STALE_MARK} {_pct(value)}" if stale else _pct(value)


def _stale_callout(slate: pd.DataFrame, ages: pd.Series) -> list[str]:
    """Warning when some prices are older than PRICE_MAX_AGE (else nothing)."""
    old = ages[ages > PRICE_MAX_AGE]
    if old.empty:
        return []
    low, high = (f"{age.total_seconds() / 3600:.0f}" for age in (old.min(), old.max()))
    hours = high if low == high else f"{low}–{high}"
    unit = "hour" if hours == "1" else "hours"
    return [
        f"> [!warning] Old prices ({STALE_MARK})",
        f"> {len(old)} of {len(slate)} games: the oldest price used is from {hours} {unit} before "
        "tip-off (or before this update, if not tipped yet). These are not closing lines, and "
        "the market may have moved since: don't rely on their gaps.",
        "",
    ]


def _slate_section(slate: pd.DataFrame, stale_games: set[str]) -> list[str]:
    final = slate["HOME_WIN"].notna().any()
    header = "| Tip (ET) | Game | Open | Market | Model | Injury-adj. | Gap |"
    rule = "|---|---|---:|---:|---:|---:|---|"
    if final:
        header += " Result |"
        rule += "---|"
    out = [header, rule]
    for _, game in slate.iterrows():
        row = (
            f"| {_tip(game['TIP_UTC'])} | {game['AWAY']} @ **{game['HOME']}** "
            f"| {_pct(game['OPEN'])} | {_price(game['PRICE'], game['GAME_ID'] in stale_games)} "
            f"| {_pct(game['MODEL'])} "
            f"| {_pct(game['MODEL_INJ'])} | {_gap(game)} |"
        )
        out.append(row + (f" {_result(game)} |" if final else ""))
    return out


def _injury_section(players: pd.DataFrame, teams: list[str]) -> list[str]:
    shown = players[
        players["TEAM"].isin(teams)
        & (players["WEIGHT"] > 0)
        & (players["EXP_MIN"] >= MIN_SHOWN_MINUTES)
    ]
    if shown.empty:
        return ["No regular is listed out or questionable."]
    totals = players.groupby("TEAM")["MISSING_MIN"].sum()
    out = ["| Team | Minutes out | Players |", "|---|---:|---|"]
    order = totals.reindex(shown["TEAM"].unique()).sort_values(ascending=False)
    for team, minutes in order.items():
        rows = shown[shown["TEAM"] == team].sort_values("EXP_MIN", ascending=False)
        names = ", ".join(
            f"**{r.PLAYER_NAME} (Q)**"
            if r.STATUS == "Questionable"
            else f"{r.PLAYER_NAME} ({r.STATUS.lower()})"
            for r in rows.itertuples()
        )
        out.append(f"| {team} | {minutes:.1f} | {names} |")
    return out


def _parlay_section(
    legs: pd.DataFrame, earned: bool, record: str, stale_games: set[str]
) -> list[str]:
    out = []
    if earned:
        out += [
            "> [!success] The model has a track record",
            f"> {record}",
        ]
    else:
        out += [
            "> [!danger] Skip parlays: the model hasn't beaten the market yet",
            f"> {record}",
            f"> Parlays need at least {MIN_TRACKED_GAMES} tracked games and a model that beats "
            "the closing price. Until then, a big gap is more likely a model blind spot than a "
            "market mistake, and a parlay multiplies that error across every leg.",
        ]
    out.append("")
    if legs.empty:
        out.append(f"No side differs from the market by {MIN_GAP:.2f} or more.")
        return out
    out += ["| Leg | Model | Price | Model ÷ price | Won |", "|---|---:|---:|---:|---|"]
    for leg in legs.itertuples():
        won = "" if pd.isna(leg.WON) else ("✅" if leg.WON == 1 else "❌")
        out.append(
            f"| {leg.TEAM} vs {leg.OPPONENT} | {_pct(leg.PROB)} "
            f"| {_price(leg.PRICE, leg.GAME_ID in stale_games)} "
            f"| {leg.RATIO:.3f} | {won} |"
        )
    hit = float(np.prod(legs["PROB"]))
    ratio = float(np.prod(legs["RATIO"]))
    won = "" if legs["WON"].isna().any() else ("✅" if (legs["WON"] == 1).all() else "❌")
    out.append(f"| **{len(legs)}-leg parlay** | **{_pct(hit)}** | — | **{ratio:.3f}** | {won} |")
    out += [
        "",
        f"If the model is right, all legs win {hit:.0%} of the time for an expected return of "
        f"{ratio - 1:+.0%}. This assumes independent legs and ignores exchange fees "
        "(Kalshi charges about 1–2¢ per contract near even odds).",
    ]
    return out


def _report_time(value: object) -> pd.Timestamp | None:
    """A report's generated_at as an aware timestamp (naive read as UTC), or None."""
    try:
        when = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(when):
        return None
    return when if when.tzinfo else when.tz_localize("UTC")


def _health_section(drift: dict | None, now: pd.Timestamp) -> list[str]:
    """Callout for the pipeline's drift report (ml.drift.live_calibration)."""
    if not drift or not isinstance(drift.get("drift"), dict):
        return ["No drift report yet: the nightly pipeline writes one after each run."]
    verdict, recent = drift["drift"], drift.get("recent") or {}
    reference = drift.get("reference") or {}
    status = verdict.get("status")
    title = {
        "ok": "[!success] No calibration drift",
        "drift": "[!warning] The model is drifting",
    }.get(status, "[!info] Drift not judged yet")
    lines = [f"> {title}"]
    ref_loss = verdict.get("reference_log_loss", verdict.get("holdout_log_loss"))
    ref_loss = reference.get("log_loss") if ref_loss is None else ref_loss
    where = (
        "earlier this season"
        if reference.get("source") == "season_before_recent_window"
        else "the holdout"
    )
    if recent.get("log_loss") is not None and ref_loss is not None:
        detail = (
            f"> Last {recent.get('days', 28)} days: log loss {recent['log_loss']:.3f} over "
            f"{recent.get('n_games', 0)} games ({recent.get('accuracy', float('nan')):.1%} "
            f"right) vs {ref_loss:.3f} {where}."
        )
        if verdict.get("threshold") is not None:
            detail += f" Drift fires above {verdict['threshold']:.3f}."
        lines.append(detail)
    if status == "insufficient_games":
        lines.append(
            f"> Needs {verdict.get('needed', '?')} recent games to judge; "
            f"has {verdict.get('games', 0)}."
        )
    elif status == "insufficient_reference":
        lines.append(
            f"> Needs {verdict.get('needed', '?')} games earlier this season to compare "
            f"against; has {verdict.get('games', 0)}."
        )
    elif status == "no_reference":
        lines.append("> No reference log loss recorded for this model.")
    when = _report_time(drift.get("generated_at"))
    if when is None:
        lines.append("> Check time unknown.")
    else:
        stamp = when.tz_convert(EASTERN).strftime("%Y-%m-%d %I:%M %p ET")
        line = f"> Checked {stamp}."
        if now - when > DRIFT_REPORT_MAX_AGE:
            age = (now - when).total_seconds() / 86400
            line += f" That report is {age:.1f} days old: check the nightly pipeline."
        lines.append(line)
    return lines


GAP_NOTE_WINDOW = pd.Timedelta(days=7)


def _gap_callout(gaps: list[dict] | None, date: str) -> list[str]:
    """Warning for downtime that ended in the week up to *date* (else nothing)."""
    day = pd.Timestamp(date)
    recent = [
        run
        for run in gaps or []
        if day - GAP_NOTE_WINDOW <= pd.Timestamp(run["end"]) <= day
        and pd.Timestamp(run["start"]) <= day
    ]
    if not recent:
        return []
    spans = "; ".join(describe_gap(run) for run in recent)
    return [
        "> [!warning] Tracker gap",
        f"> No snapshots were logged for {spans}: the host was likely off, so those games "
        "have no logged picks or closing lines.",
        "",
    ]


def _scorers_section(scorers: list[dict] | None) -> list[str]:
    """Injury-adjusted top scorers per game (see ml.projections.injury_adjusted_scorers).

    Each entry: away, home, and ``sides`` (one dict per team), or
    ``pending`` (teams whose report isn't submitted yet).
    """
    if not scorers:
        return ["Shown before tip-off once an injury report covers the game."]
    if all(set(game.get("pending", [])) >= {game["away"], game["home"]} for game in scorers):
        return ["No team has submitted tonight's injury report yet; refreshed at the next check."]
    out = []
    for game in scorers:
        out.append(f"**{game['away']} @ {game['home']}**")
        if game.get("not_in_report"):
            out.append("- Not in the latest injury report yet.")
        if game.get("pending"):
            out.append(f"- Report not submitted yet for {', '.join(game['pending'])}.")
        for side in game.get("sides", []):
            names = []
            for player in side["players"]:
                text = f"{player['player']} {player['projected_points']:.1f}"
                usual = player.get("usual_points")
                if usual is not None and abs(player["projected_points"] - usual) >= 0.5:
                    text += f" ({player['projected_points'] - usual:+.1f})"
                names.append(f"**{text} (Q)**" if player["questionable"] else text)
            context = (
                f" ({side['missing_min']:.0f} min out"
                + (f": {', '.join(side['out'])}" if side["out"] else "")
                + ")"
                if side["missing_min"] >= 1
                else ""
            )
            out.append(f"- {side['team']}{context}: {', '.join(names) or 'no projections'}")
        out.append("")
    return out[:-1]


def _record_section(record: dict | None, date: str) -> list[str]:
    """How the model's logged pre-game calls did on the latest scored game day.

    *record* holds ``wins`` (analysis.track_record ``last_day``) and
    ``points`` (analysis.points_record ``last_day``); either may be None.
    Shown on the note for that day ("This slate") or a later one ("Last game
    day"); a day after *date* belongs to a later note, so it is left out.
    """
    wins = (record or {}).get("wins")
    points = (record or {}).get("points")
    days = [
        day["date"] for day in (wins, points) if day and day.get("date") and day["date"] <= date
    ]
    if not days:
        return ["No scored game day yet: the record fills in once logged picks have results."]
    out = []
    for day in sorted(set(days), reverse=True):
        label = "This slate" if day == date else f"Last game day ({pd.Timestamp(day):%a %b %-d})"
        out.append(f"**{label}**")
        if wins and wins.get("date") == day and wins.get("games"):
            misses = [
                f"{game['away']} @ {game['home']}"
                for game in wins.get("results", [])
                if not game.get("correct")
            ]
            line = f"- Winners: picked {wins['correct']} of {wins['games']}"
            if wins.get("log_loss") is not None:
                line += f" (log loss {wins['log_loss']:.3f})"
            out.append(line + (f"; missed {', '.join(misses)}." if misses else "."))
        if points and points.get("date") == day and points.get("players"):
            bias = points.get("bias")
            lean = (
                ""
                if bias is None or abs(bias) < 1
                else f"; projections ran {abs(bias):.1f} points {'high' if bias > 0 else 'low'}"
            )
            line = f"- Points: average miss {points['mae']:.1f} over {points['players']} players"
            if points.get("baseline_mae") is not None:
                line += f" (last-10 average: {points['baseline_mae']:.1f})"
            if points.get("within_80") is not None:
                line += f"; {points['within_80']:.0%} inside the 80% range"
            out.append(f"{line}{lean}.")
        out.append("")
    return out[:-1]


def render_note(
    date: str,
    slate: pd.DataFrame,
    *,
    players: pd.DataFrame,
    report_at: pd.Timestamp | None,
    scorecard: pd.DataFrame,
    updated: pd.Timestamp,
    previous: str | None = None,
    following: str | None = None,
    drift: dict | None = None,
    model_record: dict | None = None,
    gaps: list[dict] | None = None,
    scorers: list[dict] | None = None,
) -> tuple[str, str]:
    """(frontmatter, generated block) for one game day's note.

    *players* is :func:`~nba_insights.analysis.injuries.injured_minutes`
    output for the report that applied to *date* (*report_at*, naive ET),
    or empty. *previous* / *following* are adjacent game dates for links.
    *drift* is the pipeline's drift report (``drift.json``), if any.
    *model_record* is the latest scored game day (see :func:`_record_section`).
    *gaps* are runs of game days with no logged picks
    (analysis.track_record.missed_game_days); those ending in the week up
    to *date* get a warning. *scorers* are the injury-adjusted top scorers
    (see :func:`_scorers_section`).
    """
    final = bool(len(slate)) and slate["HOME_WIN"].notna().all()
    earned, record = track_record(scorecard)
    legs = parlay_legs(slate)
    ages = price_age(slate, updated)
    stale_games = set(slate.loc[ages > PRICE_MAX_AGE, "GAME_ID"])
    report_text = report_label(report_at)

    frontmatter = "\n".join(
        [
            "---",
            f"date: {date}",
            "type: nba-slate",
            f"games: {len(slate)}",
            f"updated: {updated.tz_convert('UTC').isoformat(timespec='seconds')}",
            f'injury_report: "{report_text}"',
            f"final: {str(final).lower()}",
            "tags:",
            "  - nba",
            "  - nba/slate",
            "  - prediction-markets",
            "---",
        ]
    )

    nav = []
    if previous:
        nav.append(f"← [[{note_name(previous)}]]")
    if following:
        nav.append(f"[[{note_name(following)}]] →")
    stamp = updated.tz_convert(EASTERN).strftime("%Y-%m-%d %I:%M %p ET")
    if slate["PRICE"].isna().all():
        final_status = "Final: results only; no prices were logged."
    elif stale_games:
        final_status = (
            f"Final: results are in, but prices marked {STALE_MARK} are not closing lines."
        )
    else:
        final_status = "Final: closing lines and results."
    status = (
        final_status
        if final
        else "Lines so far; refreshed at 10:00 ET, 15:00 ET, 45 minutes before the first tip, and "
        "when a later injury report arrives."
    )
    lines = [
        f"# {date} NBA slate",
        "",
        *([" · ".join(nav), ""] if nav else []),
        "> [!info] Snapshot",
        f"> Updated {stamp}. {status}",
        f"> Injury report: {report_text}. Probabilities are for the **home team** (bold); "
        "Market averages Kalshi and Polymarket at the last snapshot before tip-off.",
        "",
        "## Slate",
        "",
        *_stale_callout(slate, ages),
        *_slate_section(slate, stale_games),
        "",
        "## Injuries",
        "",
        *(
            _injury_section(players, [*slate["AWAY"], *slate["HOME"]])
            if not players.empty
            else ["No injury report logged for this day."]
        ),
        "",
        "## Scorers with the injury report",
        "",
        "Projected points with the latest injury report applied: players out are dropped and "
        "their minutes go to teammates. (+/-) is the change from a night with league-average "
        "absences; **(Q)** marks a questionable player.",
        "",
        *_scorers_section(scorers),
        "",
        "## Model record",
        "",
        *_gap_callout(gaps, date),
        *_record_section(model_record, date),
        "",
        "## Model health",
        "",
        *_health_section(drift, updated),
        "",
        "## Parlay check",
        "",
        *_parlay_section(legs, earned, record, stale_games),
    ]
    return frontmatter, "\n".join(lines)


_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n?", re.DOTALL)


def merge_note(existing: str | None, frontmatter: str, block: str) -> str:
    """The note text with *frontmatter* and *block* replacing the generated parts.

    Text outside the markers (the owner's notes) is kept. A note without
    markers (new, or hand-written) gets the generated part on top and its
    old body, if any, below.
    """
    generated = f"{NOTE_START}\n{block}\n{NOTE_END}"
    if existing is None:
        return f"{frontmatter}\n{generated}\n\n## My notes\n\n"
    body = _FRONTMATTER.sub("", existing, count=1)
    start, end = body.find(NOTE_START), body.find(NOTE_END)
    if start != -1 and end > start:
        body = body[:start] + generated + body[end + len(NOTE_END) :]
    else:
        body = f"{generated}\n\n{body.lstrip()}"
    return f"{frontmatter}\n{body}"


def note_frontmatter(text: str) -> dict[str, str]:
    """Top-level ``key: value`` pairs of a note's frontmatter (lists skipped)."""
    match = _FRONTMATTER.match(text)
    if not match:
        return {}
    pairs = {}
    for line in match.group(0).splitlines():
        key, sep, value = line.partition(":")
        if sep and not line.startswith(" ") and value.strip():
            pairs[key.strip()] = value.strip().strip('"')
    return pairs
