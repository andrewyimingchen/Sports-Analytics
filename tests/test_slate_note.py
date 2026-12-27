"""Offline tests for the Obsidian game-day slate note."""

from __future__ import annotations

import pandas as pd
import pytest

from nba_insights import markets as tracker
from nba_insights.analysis.slate_note import (
    NOTE_END,
    NOTE_START,
    merge_note,
    note_frontmatter,
    parlay_legs,
    render_note,
    slate_table,
    track_record,
)


def games_frame(home_win=(float("nan"), float("nan"))) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "GAME_ID": ["1", "2", "3"],
            "GAME_DATE": ["2026-11-20", "2026-11-20", "2026-11-21"],
            "TIP_UTC": pd.to_datetime(
                ["2026-11-21T00:30Z", "2026-11-21T00:00Z", "2026-11-22T00:00Z"], utc=True
            ),
            "AWAY": ["ORL", "CHA", "MIL"],
            "HOME": ["BKN", "ATL", "PHI"],
            "HOME_WIN": [*home_win, float("nan")],
        }
    )


def lines_frame() -> pd.DataFrame:
    # opening_closing output: two exchanges for game 1, one for game 2
    return pd.DataFrame(
        {
            "SOURCE": ["kalshi", "polymarket", "kalshi"],
            "GAME_ID": ["1", "1", "2"],
            "OPEN_PRICE": [0.35, 0.35, 0.65],
            "CLOSE_PRICE": [0.30, 0.31, 0.70],
            "CLOSE_AT": pd.to_datetime(["2026-11-20T22:00Z"] * 3, utc=True),
            "HOME_BID": [0.29, 0.30, 0.69],
            "HOME_ASK": [0.31, 0.32, 0.71],
            "CLOSE_MODEL": [0.35, 0.35, 0.66],
            "CLOSE_MODEL_INJ": [0.385, 0.385, float("nan")],
        }
    )


def test_slate_table_averages_exchanges_and_prefers_injury_model():
    slate = slate_table(lines_frame(), games_frame(), "2026-11-20")
    assert list(slate["HOME"]) == ["ATL", "BKN"]  # by tip time
    bkn = slate.iloc[1]
    assert bkn["PRICE"] == pytest.approx(0.305)
    assert (bkn["BID"], bkn["ASK"]) == (0.30, 0.31)
    assert bkn["PROB"] == pytest.approx(0.385)
    assert bkn["GAP"] == pytest.approx(0.08)
    atl = slate.iloc[0]
    assert atl["PROB"] == pytest.approx(0.66)  # no injury column: full strength
    assert atl["GAP"] == pytest.approx(-0.04)


def test_slate_table_keeps_unpriced_games():
    slate = slate_table(lines_frame().iloc[0:0], games_frame(), "2026-11-20")
    assert len(slate) == 2 and slate["PRICE"].isna().all()


def test_parlay_legs_take_the_model_side_and_skip_small_gaps():
    slate = slate_table(lines_frame(), games_frame((1.0, 1.0)), "2026-11-20")
    legs = parlay_legs(slate, min_gap=0.03)
    assert list(legs["TEAM"]) == ["BKN", "CHA"]
    cha = legs.iloc[1]  # model likes the away side: probabilities flip
    assert cha["PROB"] == pytest.approx(0.34) and cha["PRICE"] == pytest.approx(0.30)
    assert cha["WON"] == 0  # ATL (home) won
    assert legs.iloc[0]["WON"] == 1
    assert parlay_legs(slate, min_gap=0.05)["TEAM"].tolist() == ["BKN"]


def scorecard(games: int, model_loss: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "MODEL": ["MODEL", "MODEL"],
            "SOURCE": ["kalshi", "polymarket"],
            "GAMES": [games, games],
            "MODEL_LOG_LOSS": [model_loss, model_loss],
            "MARKET_LOG_LOSS": [0.60, 0.61],
        }
    )


def test_track_record_needs_volume_and_a_better_log_loss():
    assert track_record(pd.DataFrame())[0] is False
    assert track_record(scorecard(40, 0.55))[0] is False  # too few games
    assert track_record(scorecard(150, 0.65))[0] is False  # worse than market
    earned, summary = track_record(scorecard(150, 0.55))
    assert earned and "150 finished games with a closing price" in summary


def render(
    home_win=(float("nan"), float("nan")), drift=None, record=None, gaps=None, scorers=None
) -> tuple[str, str]:
    slate = slate_table(lines_frame(), games_frame(home_win), "2026-11-20")
    return render_note(
        "2026-11-20",
        slate,
        players=pd.DataFrame(),
        report_at=pd.Timestamp("2026-11-20 17:00"),
        scorecard=pd.DataFrame(),
        updated=pd.Timestamp("2026-11-20T22:06Z"),
        previous="2026-11-19",
        following="2026-11-21",
        drift=drift,
        model_record=record,
        gaps=gaps,
        scorers=scorers,
    )


def render_at(updated: str, close_at: list[str], home_win=(float("nan"), float("nan"))) -> str:
    lines = lines_frame().assign(CLOSE_AT=pd.to_datetime(close_at, utc=True))
    _, block = render_note(
        "2026-11-20",
        slate_table(lines, games_frame(home_win), "2026-11-20"),
        players=pd.DataFrame(),
        report_at=None,
        scorecard=pd.DataFrame(),
        updated=pd.Timestamp(updated),
    )
    return block


def test_final_note_flags_prices_taken_long_before_tip():
    # BKN tips 00:30Z and one exchange stopped a day early; ATL was priced to the end
    block = render_at(
        "2026-11-21T14:00Z",
        ["2026-11-21T00:15Z", "2026-11-20T00:30Z", "2026-11-20T23:45Z"],
        (1.0, 1.0),
    )
    assert "[!warning] Old prices" in block
    assert "1 of 2 games: the oldest price used is from 24 hours before tip-off" in block
    assert "Final: closing lines" not in block
    assert "| .350 | ⚠️ .305 |" in block  # slate row
    assert "| BKN vs ORL | .385 | ⚠️ .305 |" in block  # parlay leg
    assert "| .650 | .700 |" in block and "| CHA vs ATL | .340 | .300 |" in block


def test_final_note_with_prices_up_to_tip_has_no_flag():
    block = render_at("2026-11-21T14:00Z", ["2026-11-20T23:45Z"] * 3, (1.0, 1.0))
    assert "⚠️" not in block
    assert "Final: closing lines and results." in block


def test_pending_note_measures_price_age_from_the_update():
    # hours before tip-off, but only minutes old when the note was written
    assert "⚠️" not in render_at("2026-11-20T15:01Z", ["2026-11-20T15:00Z"] * 3)
    assert "2 of 2 games: the oldest price used is from 3 hours" in render_at(
        "2026-11-20T15:00Z", ["2026-11-20T12:00Z"] * 3
    )


def test_unpriced_games_are_not_flagged_as_old():
    slate = slate_table(lines_frame().iloc[0:0], games_frame((1.0, 1.0)), "2026-11-20")
    _, block = render_note(
        "2026-11-20",
        slate,
        players=pd.DataFrame(),
        report_at=None,
        scorecard=pd.DataFrame(),
        updated=pd.Timestamp("2026-11-21T14:00Z"),
    )
    assert "⚠️" not in block
    assert "Final: results only; no prices were logged." in block


WINS_DAY = {
    "date": "2026-11-19",
    "games": 3,
    "correct": 2,
    "log_loss": 0.6012,
    "results": [
        {"away": "AAA", "home": "BBB", "correct": True},
        {"away": "CCC", "home": "DDD", "correct": False},
        {"away": "EEE", "home": "FFF", "correct": True},
    ],
}
POINTS_DAY = {
    "date": "2026-11-19",
    "players": 40,
    "mae": 5.04,
    "baseline_mae": 5.31,
    "bias": 1.62,
    "within_80": 0.775,
}


def test_note_shows_the_last_game_days_record():
    _, block = render(record={"wins": WINS_DAY, "points": POINTS_DAY})
    section = block.split("## Model record")[1].split("## Model health")[0]
    assert "**Last game day (Thu Nov 19)**" in section
    assert "- Winners: picked 2 of 3 (log loss 0.601); missed CCC @ DDD." in section
    assert (
        "- Points: average miss 5.0 over 40 players (last-10 average: 5.3); "
        "78% inside the 80% range; projections ran 1.6 points high." in section
    )


def test_note_record_for_its_own_slate_and_never_a_later_day():
    today = {**WINS_DAY, "date": "2026-11-20"}
    _, block = render(record={"wins": today, "points": None})
    assert "**This slate**" in block and "Points:" not in block.split("## Model health")[0]
    later = {**WINS_DAY, "date": "2026-11-21"}  # rewriting an older note
    _, block = render(record={"wins": later, "points": {**POINTS_DAY, "date": "2026-11-21"}})
    assert "No scored game day yet" in block


def test_note_without_a_record():
    _, block = render()
    assert "## Model record\n\nNo scored game day yet" in block


def test_render_note_marks_parlays_unearned_and_links_neighbours():
    frontmatter, block = render()
    meta = note_frontmatter(frontmatter + "\n")
    assert meta["final"] == "false" and meta["games"] == "2"
    assert meta["injury_report"] == "2026-11-20 17:00 ET"
    assert "[[2026-11-19 NBA Slate]]" in block and "[[2026-11-21 NBA Slate]]" in block
    assert "Skip parlays" in block
    assert "| 7:30 PM | ORL @ **BKN** | .350 | .305 |" in block
    assert "Result" not in block


def test_render_note_adds_results_once_final():
    frontmatter, block = render((1.0, 0.0))
    assert note_frontmatter(frontmatter + "\n")["final"] == "true"
    assert "BKN won ✅" in block  # model liked BKN
    assert "CHA won ✅" in block  # model liked CHA over ATL


RECENT = {"days": 28, "n_games": 172, "accuracy": 0.622, "log_loss": 0.6686}


def health(block: str) -> str:
    return block.split("## Model health", 1)[1].split("## Parlay check", 1)[0]


def test_note_reports_no_drift_against_earlier_games_this_season():
    drift = {
        "generated_at": "2026-11-20T11:06:35+00:00",
        "recent": RECENT,
        "reference": {"source": "season_before_recent_window", "log_loss": 0.599},
        "drift": {"status": "ok", "reference_log_loss": 0.599, "threshold": 0.687},
    }
    section = health(render(drift=drift)[1])
    assert "[!success] No calibration drift" in section
    assert "log loss 0.669 over 172 games (62.2% right) vs 0.599 earlier this season" in section
    assert "Drift fires above 0.687." in section
    assert "Checked 2026-11-20 06:06 AM ET." in section and "days old" not in section


def test_note_reads_an_older_report_shape_and_flags_drift():
    drift = {  # before same-season references: holdout_log_loss, no source
        "generated_at": "2026-11-20T11:00:00+00:00",
        "recent": RECENT,
        "reference": {"log_loss": 0.631},
        "drift": {"status": "drift", "holdout_log_loss": 0.631, "threshold": 0.660},
    }
    section = health(render(drift=drift)[1])
    assert "[!warning] The model is drifting" in section
    assert "vs 0.631 the holdout" in section


def test_note_says_when_drift_is_not_judged_or_the_report_is_old():
    drift = {
        "generated_at": "2026-11-17T11:00:00+00:00",  # 3.5 days before the note
        "recent": {"days": 28, "n_games": 40},
        "reference": {},
        "drift": {"status": "insufficient_games", "games": 40, "needed": 100},
    }
    section = health(render(drift=drift)[1])
    assert "[!info] Drift not judged yet" in section
    assert "Needs 100 recent games to judge; has 40." in section
    assert "3.5 days old: check the nightly pipeline" in section
    assert "No drift report yet" in health(render()[1])


def test_note_survives_odd_report_timestamps_and_names_a_thin_reference():
    base = {
        "recent": RECENT,
        "reference": {"source": "season_before_recent_window"},
        "drift": {"status": "insufficient_reference", "games": 40, "needed": 100},
    }
    section = health(render(drift={**base, "generated_at": "2026-11-20T11:00:00"})[1])
    assert "Checked 2026-11-20 06:00 AM ET." in section  # naive read as UTC
    assert "Needs 100 games earlier this season to compare against; has 40." in section
    for bad in ("not a date", None, 12345678901234567890):
        assert "Check time unknown." in health(render(drift={**base, "generated_at": bad})[1])


def test_merge_note_keeps_owner_text_and_replaces_generated_block():
    first = merge_note(None, "---\nupdated: a\n---", "old block")
    edited = first + "Bet CHI singles only.\n"
    merged = merge_note(edited, "---\nupdated: b\n---", "new block")
    assert "new block" in merged and "old block" not in merged
    assert merged.count(NOTE_START) == 1 and merged.count(NOTE_END) == 1
    assert merged.endswith("Bet CHI singles only.\n")
    assert note_frontmatter(merged)["updated"] == "b"


def test_merge_note_puts_generated_block_above_a_hand_written_note():
    merged = merge_note("# My own slate notes\n", "---\nupdated: b\n---", "block")
    assert merged.index(NOTE_END) < merged.index("# My own slate notes")


def write(vault, date: str, **meta: str) -> None:
    path = tracker.note_path(vault, date)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = "".join(f"{key}: {value}\n" for key, value in meta.items())
    path.write_text(f"---\n{lines}---\nbody\n", encoding="utf-8")


def test_notes_due_follows_checkpoints_and_finalizes_previous_day(tmp_path):
    games = games_frame()
    # 2026-11-21 09:00 ET: yesterday's games have no results yet, today has none
    morning = pd.Timestamp("2026-11-21T14:00Z")
    assert tracker.notes_due(tmp_path, games, morning) == ["2026-11-21"]  # missing
    write(tmp_path, "2026-11-21", updated="2026-11-21T14:00:00+00:00")
    assert tracker.notes_due(tmp_path, games, morning) == []
    # 10:00 ET checkpoint passed since the last write
    assert tracker.notes_due(tmp_path, games, pd.Timestamp("2026-11-21T15:05Z")) == ["2026-11-21"]

    # a report logged after the last checkpoint
    evening, report = pd.Timestamp("2026-11-22T00:20Z"), pd.Timestamp("2026-11-21 19:15")
    shown = {"updated": "2026-11-22T00:00:00+00:00", "injury_report": '"2026-11-21 14:45 ET"'}
    write(tmp_path, "2026-11-21", **shown)
    assert tracker.notes_due(tmp_path, games, evening, report) == ["2026-11-21"]
    write(tmp_path, "2026-11-21", **{**shown, "injury_report": '"2026-11-21 19:15 ET"'})
    assert tracker.notes_due(tmp_path, games, evening, report) == []
    write(tmp_path, "2026-11-21", updated="2026-11-21T14:00:00+00:00")

    final = games_frame((1.0, 0.0))
    assert tracker.notes_due(tmp_path, final, morning) == ["2026-11-20"]
    write(tmp_path, "2026-11-20", final="true")
    assert tracker.notes_due(tmp_path, final, morning) == []


def test_note_record_skips_missing_optional_point_metrics():
    thin = {**POINTS_DAY, "baseline_mae": None, "within_80": None, "bias": None}
    _, block = render(record={"wins": None, "points": thin})
    assert "- Points: average miss 5.0 over 40 players." in block


def test_note_warns_about_a_recent_tracker_gap_only():
    gap = {"start": "2026-11-14", "end": "2026-11-17", "game_days": 4, "games": 30}
    _, block = render(gaps=[gap])  # note for Nov 20: the gap ended 3 days earlier
    assert "> [!warning] Tracker gap" in block
    assert "No snapshots were logged for Nov 14–17 (4 game days, 30 games)" in block
    old = {**gap, "start": "2026-10-30", "end": "2026-11-02"}
    later = {**gap, "start": "2026-11-22", "end": "2026-11-23"}  # after this note's day
    _, block = render(gaps=[old, later])
    assert "Tracker gap" not in block


def test_note_lists_injury_adjusted_scorers():
    side_out = {
        "team": "TOR",
        "missing_min": 66.4,
        "out": ["Scottie Barnes", "Kawhi Leonard"],
        "players": [
            {
                "player": "RJ Barrett",
                "projected_points": 19.3,
                "usual_points": 17.8,
                "questionable": False,
            },
            {
                "player": "Immanuel Quickley",
                "projected_points": 16.1,
                "usual_points": 15.9,
                "questionable": True,
            },
        ],
    }
    healthy = {
        "team": "HOU",
        "missing_min": 0.0,
        "out": [],
        "players": [
            {
                "player": "Kevin Durant",
                "projected_points": 18.6,
                "usual_points": None,
                "questionable": False,
            },
        ],
    }
    _, block = render(scorers=[{"away": "HOU", "home": "TOR", "sides": [healthy, side_out]}])
    section = block.split("## Scorers with the injury report")[1].split("## Model record")[0]
    assert "**HOU @ TOR**" in section
    assert "- HOU: Kevin Durant 18.6" in section
    assert "- TOR (66 min out: Scottie Barnes, Kawhi Leonard): RJ Barrett 19.3 (+1.5), " in section
    assert "**Immanuel Quickley 16.1 (Q)**" in section  # change under 0.5 not shown


def test_note_scorers_when_reports_are_pending():
    pending = [{"away": "AAA", "home": "BBB", "sides": [], "pending": ["AAA", "BBB"]}]
    _, block = render(scorers=pending)
    assert "No team has submitted tonight's injury report yet" in block
    half = [
        {
            "away": "AAA",
            "home": "BBB",
            "pending": ["AAA"],
            "sides": [{"team": "BBB", "missing_min": 0.0, "out": [], "players": []}],
        }
    ]
    _, block = render(scorers=half)
    assert "- Report not submitted yet for AAA." in block and "- BBB: no projections" in block
    _, block = render()
    assert "Shown before tip-off once an injury report covers the game." in block
