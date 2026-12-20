import pandas as pd
import pytest

from nba_insights.analysis.markets import SNAPSHOT_COLUMNS
from nba_insights.analysis.track_record import logged_predictions, track_record

TIPS = {
    "g1": "2026-12-17T00:00Z",  # Dec 16 ET, 7 pm
    "g2": "2026-12-18T00:30Z",  # Dec 17 ET
    "g3": "2026-12-18T03:00Z",  # Dec 17 ET, 10 pm
    "g4": "2026-12-19T00:00Z",  # Dec 18 ET: logged only six days early
    "g5": "2026-12-21T00:00Z",  # Dec 20 ET: not played yet
}


def _schedule():
    return pd.DataFrame(
        {
            "gameId": list(TIPS),
            "gameDateEst": ["2026-12-16", "2026-12-17", "2026-12-17", "2026-12-18", "2026-12-20"],
            "gameDateTimeUTC": list(TIPS.values()),
            "gameStatus": [3, 3, 3, 3, 1],
            "awayTeam_teamTricode": ["AAA", "BBB", "CCC", "DDD", "EEE"],
            "homeTeam_teamTricode": ["ZZZ", "YYY", "XXX", "WWW", "VVV"],
            "awayTeam_score": [100, 90, 120, 99, None],
            "homeTeam_score": [110, 101, 111, 98, None],
        }
    )


def _snap(game, at, prob, source="kalshi"):
    return {
        "SNAPSHOT_AT": pd.Timestamp(at),
        "SOURCE": source,
        "GAME_ID": game,
        "TIP_UTC": pd.Timestamp(TIPS[game]),
        "MODEL_HOME_PROB": prob,
        "MODEL_HOME_PROB_INJ": 0.01,  # never used
    }


def _snapshots():
    rows = [
        _snap("g1", "2026-12-16T14:00Z", 0.40),
        _snap("g1", "2026-12-16T23:45Z", 0.62),  # last pre-tip: home pick, home won
        _snap("g1", "2026-12-17T01:00Z", 0.10),  # in-game: ignored
        _snap("g2", "2026-12-17T23:45Z", 0.70),  # home pick, home won
        _snap("g2", "2026-12-17T23:45Z", 0.70, source="polymarket"),
        _snap("g3", "2026-12-17T23:45Z", 0.55),  # home pick, away won
        _snap("g3", "2026-12-18T02:45Z", None),  # missing model value: skipped
        _snap("g4", "2026-12-13T00:00Z", 0.30),  # six days before tip
        _snap("g5", "2026-12-20T15:00Z", 0.50),
    ]
    return pd.DataFrame(rows).reindex(columns=SNAPSHOT_COLUMNS)


def test_logged_predictions_take_the_last_pre_tip_value_within_the_lead():
    preds = logged_predictions(_snapshots()).set_index("GAME_ID")
    assert preds.loc["g1", "HOME_WIN_PROB"] == 0.62
    assert preds.loc["g3", "HOME_WIN_PROB"] == 0.55
    assert "g4" not in preds.index  # last logged six days before tip
    assert "g4" in logged_predictions(_snapshots(), None)["GAME_ID"].tolist()


def test_track_record_scores_the_last_game_day_recent_and_season():
    record = track_record(
        _snapshots(), _schedule(), recent_days=1, now=pd.Timestamp("2026-12-22T00:00Z")
    )
    day = record["last_day"]
    assert day["date"] == "2026-12-17"  # g4 (Dec 18) isn't scored, g5 isn't played
    assert (day["games"], day["correct"]) == (2, 1)
    assert [g["game_id"] for g in day["results"]] == ["g2", "g3"]
    g3 = day["results"][1]
    assert g3 == {
        **g3,
        "home_win_prob": 0.55,
        "away_score": 120,
        "home_score": 111,
        "home_win": False,
        "correct": False,
    }
    assert record["recent"]["games"] == 2 and record["recent"]["days"] == 1
    season = record["season_to_date"]
    assert (season["games"], season["correct"]) == (3, 2)
    assert season["accuracy"] == pytest.approx(2 / 3)
    assert season["brier"] == pytest.approx(((0.62 - 1) ** 2 + (0.70 - 1) ** 2 + 0.55**2) / 3)
    assert record["since"] == "2026-12-16"
    assert record["logged_too_early"] == 1
    assert record["last_logged_at"].startswith("2026-12-20T15:00")
    # g5 ended (tip + 3 h) by Dec 22 with no final score: the schedule is behind
    assert record["results_pending"] == 1
    later = track_record(_snapshots(), _schedule(), now=pd.Timestamp("2026-12-24T00:00Z"))
    assert later["results_pending"] == 0  # over two days: treated as postponed


def test_track_record_without_snapshots_is_empty():
    record = track_record(pd.DataFrame(columns=SNAPSHOT_COLUMNS), pd.DataFrame())
    assert record["last_day"] is None and record["season_to_date"]["games"] == 0
    assert record["last_logged_at"] is None
