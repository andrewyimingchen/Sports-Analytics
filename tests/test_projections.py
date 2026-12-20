import pandas as pd

from nba_insights.ml.projections import PROJECTION_COLUMNS, merge_projection_log, projection_rows

GAME_A = {"GAME_ID": "a", "GAME_DATE": "2026-12-20", "TIP_UTC": pd.Timestamp("2026-12-20T20:00Z")}
GAME_B = {"GAME_ID": "b", "GAME_DATE": "2026-12-21", "TIP_UTC": pd.Timestamp("2026-12-21T20:00Z")}


def _player(pid, pts, interval=(10.0, 20.0)):
    return {
        "player_id": pid,
        "player": f"P{pid}",
        "minutes_recent": 30.0,
        "projected_points": pts,
        "interval_80": list(interval) if interval else None,
        "projected_line": {"PTS": pts, "REB": 5.0, "AST": 4.0, "STL": 1.0, "FG3M": 2.0},
        "last_10": pts - 1,
    }


def _fresh(game, pts, at):
    rows = projection_rows(game, "T1", "T2", True, [_player(1, pts), _player(2, pts / 2, None)])
    return pd.DataFrame(rows).assign(LOGGED_AT=pd.Timestamp(at))


def test_projection_rows_flatten_each_player():
    rows = projection_rows(GAME_A, "T1", "T2", False, [_player(7, 21.5), _player(8, 9.0, None)])
    assert set(rows[0]) == set(PROJECTION_COLUMNS) - {"LOGGED_AT"}
    assert rows[0] | {} == {
        **rows[0],
        "GAME_ID": "a",
        "TEAM": "T1",
        "OPPONENT": "T2",
        "HOME": False,
        "PLAYER_ID": 7,
        "PROJ_PTS": 21.5,
        "PI80_LO": 10.0,
        "PI80_HI": 20.0,
        "PROJ_FG3M": 2.0,
        "PTS_R10": 20.5,
    }
    assert rows[1]["PI80_LO"] is None and rows[1]["PI80_HI"] is None


def test_merge_rewrites_a_game_until_tip_then_freezes_it():
    first = pd.Timestamp("2026-12-20T14:00Z")
    log = merge_projection_log(
        None, pd.concat([_fresh(GAME_A, 20, first), _fresh(GAME_B, 30, first)]), first
    )
    assert len(log) == 4

    # 19:45: game A re-projected (replaces its rows); B not in this run: kept
    late = pd.Timestamp("2026-12-20T19:45Z")
    log = merge_projection_log(log, _fresh(GAME_A, 24, late), late)
    a = log[log["GAME_ID"] == "a"]
    assert len(log) == 4 and a["PROJ_PTS"].tolist() == [24, 12] and (a["LOGGED_AT"] == late).all()
    assert (log[log["GAME_ID"] == "b"]["PROJ_PTS"] == [30, 15]).all()

    # after tip-off, a stray fresh row for A is ignored: the pre-game rows stay
    after = pd.Timestamp("2026-12-20T21:00Z")
    log = merge_projection_log(log, _fresh(GAME_A, 99, after), after)
    assert log[log["GAME_ID"] == "a"]["PROJ_PTS"].tolist() == [24, 12]
    assert list(log.columns) == PROJECTION_COLUMNS


def test_merge_replaces_a_rescheduled_games_old_rows():
    first = pd.Timestamp("2026-12-20T14:00Z")
    log = merge_projection_log(None, _fresh(GAME_A, 20, first), first)
    # postponed two days, same GAME_ID: its Dec 20 rows (tip now "past") go
    moved = {**GAME_A, "GAME_DATE": "2026-12-22", "TIP_UTC": pd.Timestamp("2026-12-22T20:00Z")}
    later = pd.Timestamp("2026-12-21T14:00Z")
    log = merge_projection_log(log, _fresh(moved, 22, later), later)
    assert log["GAME_DATE"].tolist() == ["2026-12-22", "2026-12-22"]
    assert log["PROJ_PTS"].tolist() == [22, 11]
