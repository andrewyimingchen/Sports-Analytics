import pandas as pd
import pytest

from nba_insights.analysis.points_record import points_record
from nba_insights.ml.projections import PROJECTION_COLUMNS


def _row(game, date, pid, name, proj, lo=None, hi=None, r10=None):
    return {
        "LOGGED_AT": pd.Timestamp(f"{date}T23:00Z"),
        "GAME_ID": game,
        "GAME_DATE": date,
        "TIP_UTC": pd.Timestamp(f"{date}T23:30Z"),
        "TEAM": "T1",
        "OPPONENT": "T2",
        "HOME": True,
        "PLAYER_ID": pid,
        "PLAYER_NAME": name,
        "MIN_RECENT": 30.0,
        "PROJ_PTS": proj,
        "PI80_LO": lo,
        "PI80_HI": hi,
        "PTS_R10": r10,
    }


def _log():
    return pd.DataFrame(
        [
            _row("g1", "2026-12-18", 1, "Ann", 20.0, 14.0, 26.0, 18.0),  # scored 24: inside
            _row("g2", "2026-12-19", 1, "Ann", 22.0, 16.0, 28.0, 19.0),  # scored 30: outside
            _row("g2", "2026-12-19", 2, "Bo", 10.0, 5.0, 15.0, 12.0),  # scored 9: inside
            _row("g2", "2026-12-19", 3, "Cy", 12.0, 7.0, 17.0, 11.0),  # DNP: absent from log
            _row("g3", "2026-12-19", 4, "Di", 15.0, 9.0, 21.0, 14.0),  # final, log behind
            _row("g4", "2026-12-20", 5, "Ed", 18.0, 12.0, 24.0, 17.0),  # not played yet
        ]
    ).reindex(columns=PROJECTION_COLUMNS)


def _player_games():
    return pd.DataFrame(
        {
            "PLAYER_ID": [1, 1, 2, 9],
            "GAME_ID": ["g1", "g2", "g2", "g2"],
            "PTS": [24, 30, 9, 4],
            "MIN": [34, 36, 22, 10],
        }
    )


def _schedule():
    return pd.DataFrame(
        {
            "gameId": ["g1", "g2", "g3", "g4"],
            "gameDateEst": ["2026-12-18", "2026-12-19", "2026-12-19", "2026-12-20"],
            "gameDateTimeUTC": ["2026-12-18T23:30Z"] * 4,
            "gameStatus": [3, 3, 3, 1],
            "awayTeam_teamTricode": ["T2"] * 4,
            "homeTeam_teamTricode": ["T1"] * 4,
            "awayTeam_score": [100, 100, 100, None],
            "homeTeam_score": [110, 110, 110, None],
        }
    )


def test_points_record_scores_players_who_played():
    record = points_record(_log(), _player_games(), _schedule(), recent_days=1)
    day = record["last_day"]
    assert day["date"] == "2026-12-19" and day["players"] == 2
    assert [p["player"] for p in day["results"]] == ["Ann", "Bo"]  # worst miss first
    assert day["mae"] == pytest.approx((8 + 1) / 2)
    assert day["baseline_mae"] == pytest.approx((11 + 3) / 2)
    assert day["bias"] == pytest.approx((-8 + 1) / 2)
    assert day["within_80"] == 0.5
    assert day["results"][0] | {} == {
        **day["results"][0],
        "projected_points": 22.0,
        "interval_80": [16.0, 28.0],
        "points": 30,
        "last_10": 19.0,
    }
    season = record["season_to_date"]
    assert season["players"] == 3 and season["within_80"] == pytest.approx(2 / 3)
    assert record["recent"]["players"] == 2
    assert record["did_not_play"] == 1  # Cy
    assert record["results_pending"] == 1  # g3 is final but not in the player log
    assert record["since"] == "2026-12-18"


def test_points_record_before_any_finished_game_is_empty():
    log = _log()
    record = points_record(log[log["GAME_ID"] == "g4"], _player_games(), _schedule())
    assert record["last_day"] is None and record["season_to_date"]["players"] == 0
    assert points_record(pd.DataFrame(), pd.DataFrame(), pd.DataFrame())["last_day"] is None
