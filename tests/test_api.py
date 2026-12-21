from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from nba_insights.api import app
from nba_insights.api.deps import (
    get_client,
    get_outcome_model,
    get_points_model,
    get_win_curve,
)
from nba_insights.api.routers import players as players_router
from nba_insights.api.routers import predictions as predictions_router
from nba_insights.config import current_season, prediction_seasons
from nba_insights.errors import UpstreamError
from nba_insights.ml import GameOutcomeModel
from nba_insights.ml.features import game_matchup_frame, team_form_features
from nba_insights.ml.outcome import _contribution_rank
from test_ml import synthetic_team_games

ALICE = {"id": 1, "full_name": "Alice Hooper", "is_active": True}
BOB = {"id": 2, "full_name": "Bob Rimson", "is_active": True}


class FakeNBAClient:
    def __init__(self):
        self.career = pd.DataFrame(
            {
                "SEASON_ID": ["2024-25", "2025-26"],
                "TEAM_ID": [100, 100],
                "GP": [80, 50],
                "PTS": [2000, 1500],
                "AST": [400, 250],
                "REB": [600, 400],
                "FGM": [720, 500],
                "FGA": [1500, 1000],
                "FG3M": [150, 0],
                "FG3A": [400, 0],
            }
        )
        self.league = pd.DataFrame(
            {
                "PLAYER_ID": [1, 2, 3, 4],
                "PLAYER_NAME": ["Alice Hooper", "Bob Rimson", "Carol", "Dan"],
                "TEAM_ABBREVIATION": ["T1", "T2", "T3", "T4"],
                "AGE": [25.0, 28.0, 22.0, 31.0],
                "GP": [60, 58, 61, 55],
                "MIN": [36.0, 34.0, 30.0, 28.0],
                "PLUS_MINUS": [7.0, 3.0, 1.0, -2.0],
                "PTS": [30.0, 25.0, 20.0, 15.0],
                "AST": [8.0, 6.0, 4.0, 2.0],
                "REB": [7.0, 9.0, 5.0, 11.0],
                "STL": [1.5, 1.2, 1.0, 0.8],
                "BLK": [0.5, 0.7, 1.0, 1.5],
                "TOV": [3.0, 2.5, 2.0, 1.5],
                "FG3M": [3.0, 2.5, 2.0, 1.5],
                "FG3A": [8.0, 7.0, 6.0, 5.0],
                "FTA": [7.0, 6.0, 5.0, 4.0],
                "FG_PCT": [0.52, 0.49, 0.47, 0.50],
                "FG3_PCT": [0.39, 0.37, 0.35, 0.33],
                "FT_PCT": [0.88, 0.84, 0.80, 0.76],
            }
        )

    def search_players(self, name):
        return [p for p in (ALICE, BOB) if name.lower() in p["full_name"].lower()]

    def find_player(self, player_id):
        return next((p for p in (ALICE, BOB) if p["id"] == player_id), None)

    def career_stats(self, player_id):
        return self.career if player_id == 1 else pd.DataFrame()

    def league_player_stats(self, season=None, per_mode="PerGame"):
        return self.league

    def team_games(self, season=None):
        return synthetic_team_games(40)

    def game_log(self, player_id, season=None, season_type="Regular Season"):
        if player_id != 1:
            return pd.DataFrame()
        return pd.DataFrame(
            {
                "GAME_DATE": ["2026-01-02", "2026-01-04"],
                "MATCHUP": ["T1 vs. T2", "T1 @ T3"],
                "WL": ["W", "L"],
                "MIN": [36, 34],
                "PTS": [32, 24],
                "REB": [8, 6],
                "AST": [9, 7],
                "FGM": [12, 9],
                "FGA": [20, 19],
                "FG3M": [4, 2],
                "PLUS_MINUS": [10, -4],
            }
        )

    def player_games(self, season=None):
        rows = []
        for game in range(12):
            rows.append(
                {
                    "PLAYER_ID": 1,
                    "PLAYER_NAME": "Alice Hooper",
                    "TEAM_ID": 1,
                    "TEAM_ABBREVIATION": "T1",
                    "GAME_ID": f"P{game:03d}",
                    "GAME_DATE": f"2026-01-{game + 1:02d}",
                    "MATCHUP": "T1 vs. T2",
                    "WL": "W",
                    "MIN": 35.0,
                    "PTS": 24.0 + game % 4,
                    "FGA": 18.0,
                    "PLUS_MINUS": 5.0,
                }
            )
        return pd.DataFrame(rows)

    def schedule(self, season=None):
        return pd.DataFrame(
            {
                "gameId": ["001", "002"],
                "gameDate": ["2026-01-02", "2026-01-06"],
                "gameStatus": [3, 1],
                "gameStatusText": ["Final", "7:30 pm ET"],
                "homeTeam_teamTricode": ["T1", "T3"],
                "homeTeam_score": [110, None],
                "awayTeam_teamTricode": ["T2", "T4"],
                "awayTeam_score": [101, None],
                "pointsLeaders_0_firstName": ["Alice", None],
                "pointsLeaders_0_lastName": ["Hooper", None],
                "pointsLeaders_0_points": [32, None],
            }
        )

    def shot_chart(self, player_id, season=None, season_type="Regular Season"):
        return pd.DataFrame(
            {
                "LOC_X": [-10, 12, 220, -215],
                "LOC_Y": [5, 10, 40, 38],
                "SHOT_MADE_FLAG": [1, 0, 1, 0],
                "SHOT_ZONE_BASIC": [
                    "Restricted Area",
                    "Restricted Area",
                    "Right Corner 3",
                    "Left Corner 3",
                ],
                "SHOT_ZONE_AREA": ["Center(C)", "Center(C)", "Right Side(R)", "Left Side(L)"],
                "SHOT_ZONE_RANGE": ["Less Than 8 ft.", "Less Than 8 ft.", "24+ ft.", "24+ ft."],
                "SHOT_TYPE": [
                    "2PT Field Goal",
                    "2PT Field Goal",
                    "3PT Field Goal",
                    "3PT Field Goal",
                ],
            }
        )

    def shot_league_averages(self, season=None, season_type="Regular Season"):
        return pd.DataFrame(
            {
                "SHOT_ZONE_BASIC": ["Restricted Area", "Right Corner 3", "Left Corner 3"],
                "SHOT_ZONE_AREA": ["Center(C)", "Right Side(R)", "Left Side(L)"],
                "SHOT_ZONE_RANGE": ["Less Than 8 ft.", "24+ ft.", "24+ ft."],
                "FG_PCT": [0.65, 0.38, 0.37],
                "FGA": [1000, 300, 300],
                "FGM": [650, 114, 111],
            }
        )

    def team_player_on_off(self, team_id, season=None):
        return pd.DataFrame(
            {
                "VS_PLAYER_ID": [1, 1],
                "VS_PLAYER_NAME": ["Hooper, Alice", "Hooper, Alice"],
                "COURT_STATUS": ["On", "Off"],
                "MIN": [1500, 900],
                "OFF_RATING": [120, 110],
                "DEF_RATING": [108, 112],
                "NET_RATING": [12, -2],
            }
        )

    def lineups(self, season=None):
        return pd.DataFrame(
            {
                "TEAM_ABBREVIATION": ["T1"],
                "GROUP_ID": ["-1-2-3-4-5-"],
                "GROUP_NAME": ["Alice - Bob - Carol - Dan - Eve"],
                "GP": [20],
                "MIN": [180],
                "NET_RATING": [8.5],
                "OFF_RATING": [119.0],
                "DEF_RATING": [110.5],
                "EFG_PCT": [0.57],
                "POSS": [390],
            }
        )

    def tracking_stats(self, measure, season=None, scope="Player"):
        if scope == "Team":
            return pd.DataFrame(
                {
                    "TEAM_ID": [1, 2],
                    "TEAM_NAME": ["Team One", "Team Two"],
                    "TEAM_ABBREVIATION": ["T1", "T2"],
                    "GP": [60, 60],
                    "DRIVES": [50.0, 44.0],
                    "DRIVE_PTS": [30.0, 24.0],
                    "DRIVE_FG_PCT": [0.54, 0.49],
                }
            )
        return pd.DataFrame(
            {
                "PLAYER_ID": [1, 2],
                "PLAYER_NAME": ["Alice Hooper", "Bob Rimson"],
                "TEAM_ABBREVIATION": ["T1", "T2"],
                "GP": [60, 58],
                "MIN": [36.0, 34.0],
                "DRIVES": [18.0, 14.0],
                "DRIVE_PTS": [11.0, 8.0],
                "DRIVE_FG_PCT": [0.56, 0.51],
                "DRIVE_PASSES": [7.0, 6.0],
                "DRIVE_AST": [2.0, 1.5],
                "DRIVE_TOV": [1.2, 1.0],
            }
        )

    def hustle_stats(self, season=None, scope="Player"):
        return pd.DataFrame(
            {
                "PLAYER_ID": [1],
                "PLAYER_NAME": ["Alice Hooper"],
                "TEAM_ABBREVIATION": ["T1"],
                "G": [60],
                "MIN": [36.0],
                "CONTESTED_SHOTS": [9.0],
                "DEFLECTIONS": [3.0],
                "CHARGES_DRAWN": [0.2],
                "SCREEN_ASSISTS": [1.0],
                "LOOSE_BALLS_RECOVERED": [1.4],
                "BOX_OUTS": [2.0],
            }
        )

    def standings(self, season=None):
        return pd.DataFrame(
            {
                "Conference": ["East", "East", "West", "West"],
                "PlayoffRank": [1, 2, 1, 2],
                "TeamCity": ["Team", "Team", "Team", "Team"],
                "TeamName": ["One", "Two", "Three", "Four"],
                "TeamID": [1, 2, 3, 4],
                "WINS": [50, 45, 52, 40],
                "LOSSES": [20, 25, 18, 30],
                "WinPCT": [0.714, 0.643, 0.743, 0.571],
                "L10": ["8-2", "6-4", "9-1", "5-5"],
                "strCurrentStreak": ["W 3", "L 1", "W 5", "W 1"],
            }
        )

    def player_contracts(self):
        return pd.DataFrame(
            {
                "PLAYER_NAME": ["Alice Hooper"],
                "TEAM_ABBREVIATION": ["T1"],
                "BREF_SLUG": ["h/hoopeal01.html"],
                "2025-26": [30_000_000],
                "2026-27": [32_000_000],
                "GUARANTEED": [62_000_000],
            }
        )

    def player_salary_history(self, slug):
        assert slug == "h/hoopeal01.html"
        return pd.DataFrame(
            {
                "SEASON": ["2023-24", "2024-25"],
                "TEAM": ["Team One", "Team One"],
                "SALARY": [24_000_000, 27_000_000],
            }
        )

    def box_score(self, game_id):
        return pd.DataFrame(
            {
                "teamId": [1, 2],
                "teamTricode": ["T1", "T2"],
                "personId": [1, 2],
                "firstName": ["Alice", "Bob"],
                "familyName": ["Hooper", "Rimson"],
                "minutes": ["PT36M00.00S", "PT35M00.00S"],
                "fieldGoalsMade": [12, 9],
                "fieldGoalsAttempted": [20, 19],
                "threePointersMade": [4, 2],
                "threePointersAttempted": [8, 7],
                "freeThrowsMade": [4, 5],
                "freeThrowsAttempted": [5, 6],
                "reboundsOffensive": [2, 3],
                "reboundsDefensive": [6, 6],
                "reboundsTotal": [8, 9],
                "assists": [9, 6],
                "steals": [2, 1],
                "blocks": [1, 1],
                "turnovers": [3, 2],
                "points": [32, 25],
                "plusMinusPoints": [9, -9],
                "comment": ["", ""],
            }
        )

    def cached_play_by_play(self, game_id):
        if game_id != "001":
            return None
        return pd.DataFrame(
            {
                "period": [1, 1, 4],
                "clock": ["PT11M00.00S", "PT10M00.00S", "PT00M00.00S"],
                "teamId": [1, 2, 1],
                "personId": [1, 2, 1],
                "actionType": ["Made Shot", "Made Shot", "period"],
                "subType": ["Layup", "3PT", "end"],
                "scoreHome": ["2", "2", "110"],
                "scoreAway": ["0", "3", "101"],
                "isFieldGoal": [1, 1, 0],
                "xLegacy": [5, 220, None],
                "yLegacy": [8, 40, None],
                "shotDistance": [2, 24, None],
            }
        )

    def cached_rotation(self, game_id):
        return None

    # Rating, DARKO, and draft sources are down in this fixture, so every
    # route exercises its documented plain-table / degraded fallback.
    def league_player_advanced(self, season=None):
        raise UpstreamError("advanced dashboard unavailable in fixture")

    def league_player_clutch(self, season=None):
        raise UpstreamError("clutch dashboard unavailable in fixture")

    def darko_dpm(self):
        raise UpstreamError("DARKO unavailable in fixture")

    def draft_history(self):
        raise UpstreamError("draft history unavailable in fixture")


@pytest.fixture(autouse=True)
def _empty_projection_memo():
    """Every test starts with no memoized matchup projections."""
    from nba_insights.api.routers import predictions

    predictions._ROTATION_MEMO.clear()
    yield
    predictions._ROTATION_MEMO.clear()


@pytest.fixture
def api():
    app.dependency_overrides[get_client] = FakeNBAClient
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_search(api):
    r = api.get("/players/search", params={"q": "alice"})
    assert r.status_code == 200
    assert r.json() == [{"id": 1, "full_name": "Alice Hooper", "is_active": True}]


def test_player_lookup_for_deep_links(api):
    assert api.get("/players/1").json() == ALICE
    assert api.get("/players/999").status_code == 404
    # the literal search route still wins over the ID route
    assert api.get("/players/search", params={"q": "bob"}).json() == [BOB]


def test_search_query_too_short(api):
    assert api.get("/players/search", params={"q": "al"}).status_code == 422


def test_career_per_game(api):
    r = api.get("/players/1/career")
    assert r.status_code == 200
    seasons = r.json()
    assert seasons[0]["PTS"] == 25.0 and seasons[1]["PTS"] == 30.0
    # the profile's FG% / 3P% tiles read these; no attempts serializes as null
    assert seasons[1]["FG_PCT"] == 0.5 and seasons[1]["FG3_PCT"] is None


def test_career_unknown_player_404(api):
    assert api.get("/players/2/career").status_code == 404


def test_percentiles(api):
    r = api.get("/players/1/percentiles")
    assert r.status_code == 200
    body = r.json()
    assert body["player"] == "Alice Hooper"
    assert body["percentiles"]["PTS"] == 100.0


def test_percentiles_unknown_id_404(api):
    assert api.get("/players/99/percentiles").status_code == 404


def test_player_insights(api):
    response = api.get("/players/1/insights")
    assert response.status_code == 200
    body = response.json()
    assert body["player"] == "Alice Hooper"
    assert body["league_percentiles"]["PTS"] == 100.0
    assert body["position_group"] in {"Guard", "Wing", "Big"}
    assert body["scouting_take"]


def test_player_shots(api):
    response = api.get("/players/1/shots")
    assert response.status_code == 200
    body = response.json()
    assert len(body["attempts"]) == 4
    assert body["zones"]
    assert body["breakdown"]
    assert body["quality"]["FGA"] == 4


def test_player_splits_on_off_and_contract(api):
    splits = api.get("/players/1/splits")
    assert splits.status_code == 200
    assert set(splits.json()["splits"]) == {"home_away", "month", "rest", "opponent"}

    on_off = api.get("/players/1/on-off")
    assert on_off.status_code == 200
    assert on_off.json()["on_off"]["NET_DIFF"] == 14

    contract = api.get("/players/1/contract")
    assert contract.status_code == 200
    assert contract.json()["local_only"] is True
    assert contract.json()["access"] == "local"
    assert contract.json()["salaries"]["2025-26"] == 30_000_000
    assert contract.json()["history"][0]["SALARY"] == 24_000_000


def test_compare(api):
    r = api.get("/compare", params={"names": ["Alice Hooper", "Bob Rimson"]})
    assert r.status_code == 200
    body = r.json()
    stats = body["stats"]
    assert stats["Alice Hooper"]["PTS"] == 30.0
    assert stats["Bob Rimson"]["REB"] == 9.0
    assert body["career"]["Alice Hooper"]["PTS"] == 26.9
    assert {row["SEASON_ID"] for row in body["career_seasons"]["Alice Hooper"]} == {
        "2024-25",
        "2025-26",
    }
    assert body["poster_png"].endswith("format=png")


def test_compare_missing_player_404(api):
    r = api.get("/compare", params={"names": ["Alice Hooper", "Zelda"]})
    assert r.status_code == 404


def test_compare_keeps_career_view_when_player_is_not_active(api):
    client = FakeNBAClient()
    client.league = client.league.loc[client.league["PLAYER_NAME"] != "Bob Rimson"]
    app.dependency_overrides[get_client] = lambda: client

    response = api.get("/compare", params={"names": ["Alice Hooper", "Bob Rimson"]})

    assert response.status_code == 200
    assert response.json()["stats"] == {}
    assert response.json()["career"]["Alice Hooper"]["PTS"] == 26.9
    assert response.json()["poster_png"] is None


@pytest.fixture
def api_with_model(api):
    matchups = game_matchup_frame(team_form_features(synthetic_team_games(60), window=5))
    model = GameOutcomeModel().fit(matchups)
    app.dependency_overrides[get_outcome_model] = lambda: model
    return api


class FakePointsModel:
    def predict_line(self, features):
        return pd.DataFrame(
            {"PTS": [26.4], "REB": [7.1], "AST": [5.2], "STL": [1.1], "FG3M": [2.4]},
            index=features.index,
        )

    def predict(self, features):
        return self.predict_line(features)["PTS"]

    def interval(self, prediction):
        return (19.0, 35.0)


class FakeCurve:
    def win_probability(self, net):
        return 0.5 + net * 0.02


@pytest.fixture
def api_with_models(api_with_model):
    app.dependency_overrides[get_points_model] = FakePointsModel
    app.dependency_overrides[get_win_curve] = FakeCurve
    return api_with_model


def test_teams(api):
    r = api.get("/teams")
    assert r.status_code == 200
    assert r.json() == ["T1", "T2", "T3", "T4"]


def test_league_pulse(api):
    r = api.get("/league/pulse")
    assert r.status_code == 200
    body = r.json()
    assert body["leaders"]["points"][0]["PLAYER_NAME"] == "Alice Hooper"
    assert body["leaders"]["rebounds"][0]["PLAYER_NAME"] == "Dan"
    assert {row["team"] for row in body["team_form"]} == {"T1", "T2", "T3", "T4"}


def test_tracking_surface_definitions_filters_and_failure_state(api):
    response = api.get(
        "/tracking",
        params={"category": "drives", "scope": "player", "team": "T1", "min_games": 10},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["source"]["status"] == "available"
    assert body["records"][0]["PLAYER_NAME"] == "Alice Hooper"
    assert body["definitions"]["DRIVES"] == "Drives per game"
    assert "DRIVE_FG_PCT" in body["percentage_metrics"]
    assert "DRIVE_AST" in body["source"]["schema_audit"]["available"]
    assert "tracking_category=drives" in body["share_url"]

    client = FakeNBAClient()
    client.tracking_stats = lambda *args, **kwargs: (_ for _ in ()).throw(
        UpstreamError("upstream blocked")
    )
    app.dependency_overrides[get_client] = lambda: client
    unavailable = api.get("/tracking", params={"category": "defense"})
    assert unavailable.status_code == 200
    assert unavailable.json()["source"]["status"] == "unavailable"
    assert unavailable.json()["source"]["reason"] == "upstream_unavailable"
    # a fixed, user-facing message instead of the raw exception text
    assert "upstream blocked" not in unavailable.text
    assert unavailable.json()["records"] == []


def test_team_profile(api):
    r = api.get("/teams/T1/profile")
    assert r.status_code == 200
    body = r.json()
    assert body["team"] == "T1"
    assert body["roster"][0]["PLAYER_NAME"] == "Alice Hooper"
    assert "form_net" in body["form"]
    assert body["scouting_take"]
    assert body["four_factors"]["off_efg_rank"] >= 1
    league_teams = {row["team"] for row in body["league_form"]}
    assert "T1" in league_teams and len(league_teams) > 1
    assert all({"form_ortg", "form_drtg"} <= row.keys() for row in body["league_form"])
    assert body["recent_games"]
    assert body["lineups"][0]["MIN"] == 180
    assert body["on_off"][0]["NET_DIFF"] == 14
    assert body["standings"]
    assert body["finances"]["payroll"] == 30_000_000
    assert body["finances"]["access"] == "local"
    assert api.get("/teams/ZZZ/profile").status_code == 404


def test_team_comparison_and_model_drivers(api_with_model):
    response = api_with_model.get(
        "/teams/compare", params={"away": "T4", "home": "T1", "season": "2026-27"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["away"] == "T4" and body["home"] == "T1"
    assert body["basis_season"] == "2025-26"
    assert 0 < body["home_win_prob"] < 1
    assert body["sample"]["definition"].startswith("Same season")
    assert {row["category"] for row in body["metrics"]} >= {
        "Results",
        "Efficiency",
        "Four factors",
    }
    assert body["teams"]["T1"]["rotation"]
    assert body["drivers"] == sorted(body["drivers"], key=_contribution_rank, reverse=True)
    assert all(row["favors"] in {"T1", "T4", "neutral"} for row in body["drivers"])
    assert "home=T1" in body["share_url"]
    assert body["export_filename"].endswith(".json")
    assert len(body["limitations"]) >= 3

    assert (
        api_with_model.get("/teams/compare", params={"away": "T1", "home": "T1"}).status_code == 422
    )


def test_player_recent_games(api):
    r = api.get("/players/1/games", params={"limit": 1})
    assert r.status_code == 200
    assert r.json()["games"][0]["PTS"] == 24
    assert len(r.json()["games"]) == 1
    assert api.get("/players/99/games").status_code == 404


def test_similar_players(api):
    r = api.get("/players/1/similar", params={"limit": 2})
    assert r.status_code == 200
    assert len(r.json()["similar"]) == 2
    assert all(row["PLAYER_NAME"] != "Alice Hooper" for row in r.json()["similar"])


def test_explore_league(api):
    r = api.get(
        "/league/explore",
        params={"teams": "T2", "rate": "per_36", "sort": "AST"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 1
    assert body["players"][0]["PLAYER_NAME"] == "Bob Rimson"
    assert body["players"][0]["PTS"] > 25  # rescaled from 34 to 36 minutes


def test_games_center(api):
    r = api.get("/games")
    assert r.status_code == 200
    games = r.json()["games"]
    assert games[0]["STATUS"] == "Final"
    assert games[0]["WINNER"] == "T1"
    assert games[0]["TOP_SCORER"] == "Alice Hooper · 32"
    assert games[1]["STATUS"] == "Scheduled"


def test_game_box_score(api):
    response = api.get("/games/001/box-score")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "traditional_box_score"
    assert body["teams"]["T1"][0]["PLAYER"] == "Alice Hooper"
    assert body["teams"]["T1"][-1]["PLAYER"] == "TEAM TOTAL"


def test_game_story_has_timeline_shots_and_explicit_lineup_availability(api):
    response = api.get("/games/001/story", params={"season": "2025-26"})
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["availability"] == {
        "timeline": True,
        "shot_locations": True,
        "lineups": False,
        "play_by_play": True,
    }
    assert body["timeline"][-1]["HOME_WIN_PROB"] == 1
    assert len(body["advanced"]) == 2
    assert body["shots"]


def test_game_story_for_scheduled_game_is_explicitly_unavailable(api):
    response = api.get("/games/002/story", params={"season": "2025-26"})
    assert response.status_code == 200
    assert response.json() == {
        "game_id": "002",
        "available": False,
        "reason": "Game story becomes available after the game is final.",
    }


def test_ask_requires_optional_credential(api, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    response = api.post("/ask", json={"question": "Who leads in assists?"})
    assert response.status_code == 503
    assert "ANTHROPIC_API_KEY" in response.json()["detail"]


def test_predict_game(api_with_model):
    r = api_with_model.get("/predict/game", params={"home": "T1", "away": "T4"})
    assert r.status_code == 200
    body = r.json()
    assert 0 < body["home_win_prob"] < 1
    assert body["home_win_prob"] > 0.5  # strongest synthetic team at home


def test_predict_game_supports_upcoming_season(api_with_model):
    current, upcoming = prediction_seasons()
    response = api_with_model.get(
        "/predict/game",
        params={"home": "T1", "away": "T4", "season": upcoming},
    )
    assert response.status_code == 200
    assert response.json()["season"] == upcoming
    assert response.json()["basis_season"] == current
    assert response.json()["projection_mode"] == "preseason_carry_forward"


def test_predict_game_rejects_unsupported_season(api_with_model):
    response = api_with_model.get(
        "/predict/game",
        params={"home": "T1", "away": "T4", "season": "2035-36"},
    )
    assert response.status_code == 422


def test_predict_unknown_team_404(api_with_model):
    r = api_with_model.get("/predict/game", params={"home": "T1", "away": "ZZZ"})
    assert r.status_code == 404


def test_predict_same_team_422(api_with_model):
    r = api_with_model.get("/predict/game", params={"home": "T1", "away": "T1"})
    assert r.status_code == 422


def test_simulation_and_player_points(api_with_models):
    simulation = api_with_models.get(
        "/predict/simulate", params={"home": "T1", "away": "T4", "n_sims": 1000}
    )
    assert simulation.status_code == 200
    body = simulation.json()
    assert body["n_sims"] == 1000
    # Regression: the team check once shadowed the season with the away tricode.
    assert body["season"] == prediction_seasons()[0]
    assert body["margin_histogram"] and body["total_histogram"]
    assert 0 < body["summary"]["home_win_prob"] < 1

    points = api_with_models.get("/predict/player/1", params={"opponent": "T4", "home": True})
    assert points.status_code == 200
    assert points.json()["projected_points"] == 26.4
    assert points.json()["interval_80"] == [19.0, 35.0]
    assert points.json()["projected_line"] == {
        "PTS": 26.4,
        "REB": 7.1,
        "AST": 5.2,
        "STL": 1.1,
        "FG3M": 2.4,
    }
    # the fixture log carries PTS only, so only its average is reported
    assert set(points.json()["recent_averages"]) <= {"PTS", "REB", "AST", "STL", "FG3M", "BLK"}
    assert "PTS" in points.json()["recent_averages"]


def test_matchup_players_projects_each_sides_rotation(api_with_models, monkeypatch):
    rows = []
    for game in range(6):
        date = f"2026-01-{game + 1:02d}"
        for player_id, name, team, minutes in [
            (1, "Alice Hooper", "T1", 35),
            (2, "Bea Guard", "T1", 28),
            (3, "Cy Bench", "T1", 8),
            (4, "Dan Center", "T4", 33),
        ]:
            rows.append(
                {
                    "PLAYER_ID": player_id,
                    "PLAYER_NAME": name,
                    "TEAM_ABBREVIATION": team,
                    "GAME_ID": f"G{game}{team}",
                    "GAME_DATE": date,
                    "MIN": minutes,
                    "PTS": 10.0 + player_id,
                    "FGA": 10.0,
                }
            )
    monkeypatch.setattr(FakeNBAClient, "player_games", lambda self, season=None: pd.DataFrame(rows))
    seen = []

    class SpyPointsModel(FakePointsModel):
        def predict_line(self, features):
            seen.append((int(features["home"].iloc[0]), float(features["own_missing_min"].iloc[0])))
            line = super().predict_line(features)
            line["PTS"] = 20.0 + float(features["min_r5"].iloc[0]) / 10
            return line

    app.dependency_overrides[get_points_model] = SpyPointsModel
    r = api_with_models.get(
        "/predict/matchup-players",
        params={"home": "T1", "away": "T4", "top": 2, "home_missing_min": 30},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["home"]["team"] == "T1" and body["home"]["opponent"] == "T4"
    assert [p["player"] for p in body["home"]["players"]] == ["Alice Hooper", "Bea Guard"]
    assert body["home"]["players"][0]["projected_points"] == pytest.approx(23.5)
    assert body["home"]["players"][0]["interval_80"] == [19.0, 35.0]
    assert body["away"]["home"] is False
    assert [p["player_id"] for p in body["away"]["players"]] == [4]
    assert "usual rotation" in body["note"]
    assert body["stale"] is False and body["data_as_of"] is None  # fake client: no cache
    # each side's minutes-out input reaches its own players, and venue is per side
    assert sorted(seen) == [(0, 0.0), (1, 30.0), (1, 30.0)]

    assert (
        api_with_models.get(
            "/predict/matchup-players", params={"home": "T1", "away": "T1"}
        ).status_code
        == 422
    )
    assert (
        api_with_models.get(
            "/predict/matchup-players", params={"home": "T1", "away": "ZZZ"}
        ).status_code
        == 404
    )


def test_matchup_players_reports_a_stale_player_log(api_with_models, monkeypatch):
    seen = []

    class StaleCache:  # the team log is stale and older; the player log is fresh
        def entry_info(self, key, ttl=None):
            seen.append(key)
            if "/T/" in key:
                return {"fetched_at": "2026-12-10T08:00:00+00:00", "stale": True}
            return {"fetched_at": "2026-12-19T08:00:00+00:00", "stale": False}

    monkeypatch.setattr(FakeNBAClient, "cache", StaleCache(), raising=False)
    monkeypatch.setattr(FakeNBAClient, "_season_ttl", lambda self, season: None, raising=False)
    body = api_with_models.get(
        "/predict/matchup-players", params={"home": "T1", "away": "T4"}
    ).json()
    assert body["stale"] is True and body["data_as_of"].startswith("2026-12-10")
    assert seen == [f"game_finder/P/{current_season()}", f"game_finder/T/{current_season()}"]


def test_track_record_without_a_snapshot_log(api, monkeypatch):
    class NoLog:
        def get(self, key):
            return None

    monkeypatch.setattr(FakeNBAClient, "cache", NoLog(), raising=False)
    body = api.get("/league/track-record").json()
    assert body["last_day"] is None and body["season_to_date"]["games"] == 0
    assert body["max_lead_hours"] == 36 and "no injury adjustment" in body["note"]


def test_track_record_scores_logged_picks(api, monkeypatch):
    from test_track_record import _schedule, _snapshots

    keys = []

    class Log:
        def get(self, key):
            keys.append(key)
            return _snapshots()

    monkeypatch.setattr(FakeNBAClient, "cache", Log(), raising=False)
    monkeypatch.setattr(FakeNBAClient, "schedule", lambda self, season=None: _schedule())
    body = api.get("/league/track-record", params={"season": "2026-27"}).json()
    assert keys == ["markets/snapshots/2026-27"]
    assert body["last_day"]["date"] == "2026-12-17"
    assert [g["correct"] for g in body["last_day"]["results"]] == [True, False]
    assert body["season_to_date"]["correct"] == 2 and body["logged_too_early"] == 1
    assert body["games"] is None  # only with include_games
    assert isinstance(body["missed_days"], list)
    picks = api.get(
        "/league/track-record", params={"season": "2026-27", "include_games": "true"}
    ).json()["games"]
    assert {pick["game_id"]: pick["correct"] for pick in picks} == {
        "g1": True,
        "g2": True,
        "g3": False,
    }
    assert "MODEL_HOME_PROB_INJ" not in str(body) and "0.01" not in str(body)
    assert body["schedule_as_of"] is None and body["current_season"] in (True, False)


def test_points_record_scores_the_projection_log(api, monkeypatch):
    from test_points_record import _log, _player_games, _schedule

    keys = []

    class Log:
        def get(self, key):
            keys.append(key)
            return _log()

        def entry_info(self, key, ttl=None):
            return {"fetched_at": "2026-12-20T11:00:00+00:00", "stale": True}

    monkeypatch.setattr(FakeNBAClient, "cache", Log(), raising=False)
    monkeypatch.setattr(FakeNBAClient, "_season_ttl", lambda self, season: None, raising=False)
    monkeypatch.setattr(FakeNBAClient, "schedule", lambda self, season=None: _schedule())
    monkeypatch.setattr(FakeNBAClient, "player_games", lambda self, season=None: _player_games())
    body = api.get("/league/points-record", params={"season": "2026-27"}).json()
    assert keys == ["predictions/points/2026-27"]
    assert body["last_day"]["players"] == 2 and body["did_not_play"] == 1
    assert body["stale"] is True and body["data_as_of"].startswith("2026-12-20")
    assert body["last_logged_at"].startswith("2026-12-20T23:00")


def test_points_record_without_a_log(api, monkeypatch):
    class NoLog:
        def get(self, key):
            return None

    monkeypatch.setattr(FakeNBAClient, "cache", NoLog(), raising=False)
    body = api.get("/league/points-record").json()
    assert body["last_day"] is None and body["stale"] is False


def test_meta_defaults_predictions_to_the_current_season_until_it_is_over(api, monkeypatch):
    from nba_insights.config import prediction_seasons

    current, upcoming = prediction_seasons()
    stored = {}

    class Cache:
        def get(self, key):
            return stored.get(key)

    monkeypatch.setattr(FakeNBAClient, "cache", Cache(), raising=False)
    # no cached schedule: stay on the current season
    assert api.get("/meta").json()["default_prediction_season"] == current
    stored[f"schedule/{current}"] = pd.DataFrame({"gameStatus": [3, 3, 1]})
    assert api.get("/meta").json()["default_prediction_season"] == current
    stored[f"schedule/{current}"] = pd.DataFrame({"gameStatus": [3, 3, 3]})
    assert api.get("/meta").json()["default_prediction_season"] == upcoming


def test_tonight_serves_the_slate_with_rest_flags(api_with_models, monkeypatch):
    from nba_insights.api.routers import league

    slate = pd.DataFrame(
        {"home": ["T1"], "away": ["T2"], "tipoff": [pd.Timestamp("2026-12-21T00:30Z")]}
    )
    monkeypatch.setattr(league, "upcoming_games", lambda schedule: slate)
    # slate_predictions calls get_outcome_model directly, as pulse does: hand it the fixture's
    monkeypatch.setattr(league, "get_outcome_model", app.dependency_overrides[get_outcome_model])
    body = api_with_models.get("/league/tonight").json()
    assert body["game_day"] == "2026-12-20", body  # 7:30 pm ET on Dec 20
    game = body["games"][0]
    assert (game["home"], game["away"]) == ("T1", "T2")
    assert 0 < game["home_win_prob"] < 1
    assert isinstance(game["home_b2b"], bool) and game["home_rest_days"] is not None
    assert isinstance(game["why"], list)
    for chip in game["why"]:
        assert chip["key"] in {"home", "form", "strength", "rest"}
        assert chip["favors"] in {game["home"], game["away"]} and abs(chip["points"]) >= 1
    assert body["degraded"] == []


def test_pulse_serves_a_non_empty_slate(api_with_models, monkeypatch):
    # Regression: slate_predictions' rest flags broke Pulse's strict SlateGame schema
    from nba_insights.api.routers import league

    slate = pd.DataFrame(
        {"home": ["T1"], "away": ["T2"], "tipoff": [pd.Timestamp("2026-12-21T00:30Z")]}
    )
    monkeypatch.setattr(league, "upcoming_games", lambda schedule: slate)
    monkeypatch.setattr(league, "get_outcome_model", app.dependency_overrides[get_outcome_model])
    response = api_with_models.get("/league/pulse")
    assert response.status_code == 200, response.text
    game = response.json()["next_slate"][0]
    assert set(game) == {"home", "away", "tipoff", "home_win_prob"}


def test_tonight_with_no_upcoming_games(api_with_models):
    body = api_with_models.get("/league/tonight").json()
    assert body["games"] == [] and body["game_day"] is None


def test_season_prediction_tables(api, monkeypatch):
    table = pd.DataFrame(
        {
            "TEAM": ["T1", "T2", "T3", "T4"],
            "CONFERENCE": ["East", "East", "West", "West"],
            "PROJECTED_SEED": [1.2, 2.1, 1.1, 2.4],
            "PROJECTED_WINS": [55.0, 48.0, 58.0, 45.0],
            "PROJECTED_LOSSES": [27.0, 34.0, 24.0, 37.0],
            "PLAYOFF_PROB": [0.95, 0.8, 0.97, 0.7],
            "CHAMP_PROB": [0.25, 0.1, 0.4, 0.05],
            "CUP_PROB": [0.2, 0.1, 0.3, 0.1],
            "CUP_GROUP": ["East A", "East A", "West A", "West A"],
            "CUP_PROJECTED_GROUP_RANK": [1.2, 2.0, 1.1, 2.4],
            "CUP_GROUP_WIN_PROB": [0.7, 0.3, 0.8, 0.2],
            "CUP_WILD_CARD_PROB": [0.1, 0.2, 0.1, 0.1],
            "CUP_KNOCKOUT_PROB": [0.8, 0.5, 0.9, 0.3],
            "CUP_FINAL_PROB": [0.4, 0.2, 0.5, 0.1],
        }
    )
    monkeypatch.setattr(predictions_router, "_season_forecast_table", lambda *args: table)
    upcoming = prediction_seasons()[1]

    response = api.get(
        "/predict/season",
        params={"season": upcoming, "n_sims": 1_000},
    )

    assert response.status_code == 200
    assert response.json()["season"] == upcoming
    assert len(response.json()["conferences"]["East"]) == 2
    assert response.json()["favorites"]["championship"]["team"] == "T3"
    assert response.json()["favorites"]["nba_cup"]["team"] == "T3"
    assert response.json()["nba_cup"]["source_date"] == "2026-07-01"
    assert response.json()["nba_cup"]["schedule_complete"] is False


def test_roster_forecast_inputs_are_auditable(api):
    upcoming = prediction_seasons()[1]
    response = api.get(
        "/predict/season/roster-inputs",
        params={"season": upcoming, "team": "T1"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["metadata"]["version"] == "roster-minutes-v1"
    assert body["teams"][0]["TEAM"] == "T1"
    assert body["players"][0]["PLAYER_NAME"] == "Alice Hooper"
    assert body["players"][0]["PROJECTED_MIN"] == pytest.approx(240)


def test_roster_scenario_is_ephemeral_and_returns_before_after(api, monkeypatch):
    from nba_insights.analysis.roster_forecast import RosterForecastInputs

    players = pd.DataFrame(
        {
            "PLAYER_NAME": [f"A{i}" for i in range(6)] + [f"B{i}" for i in range(6)],
            "TEAM": ["T1"] * 6 + ["T2"] * 6,
            "PROJECTED_MIN": [40.0] * 12,
            "PROJECTED_IMPACT": [5, 3, 2, 1, 0, -1] + [4, 2, 1, 0, -1, -2],
            "SALARY": [30_000_000, 20_000_000, 15_000_000, 10_000_000, 5_000_000, 2_000_000] * 2,
        }
    )
    teams = pd.DataFrame(
        {
            "CURRENT_IMPACT": [1.0, 0.5],
            "ROSTER_IMPACT": [1.7, 0.7],
            "NET_ADJUSTMENT": [0.7, 0.2],
            "STRENGTH_ADJUSTMENT": [0.05, 0.014],
            "UNCERTAINTY": [0.2, 0.2],
            "PLAYER_COUNT": [6, 6],
            "KEY_DRIVERS": [["A0"], ["B0"]],
        },
        index=pd.Index(["T1", "T2"], name="TEAM"),
    )
    inputs = RosterForecastInputs(players=players, teams=teams, metadata={})
    baseline = pd.DataFrame(
        {
            "TEAM": ["T1", "T2"],
            "PROJECTED_WINS": [50.0, 42.0],
            "PROJECTED_SEED": [3.0, 8.0],
            "PLAYOFF_PROB": [0.8, 0.5],
            "CHAMP_PROB": [0.15, 0.04],
            "CUP_PROB": [0.12, 0.05],
        }
    )

    monkeypatch.setattr(predictions_router, "_roster_forecast_inputs", lambda *args: inputs)
    monkeypatch.setattr(predictions_router, "_season_forecast_table", lambda *args: baseline)
    monkeypatch.setattr(predictions_router, "snapshot_for_day", lambda *args: pd.DataFrame())
    monkeypatch.setattr(predictions_router, "_forecast_conferences", lambda *args: {})

    def fake_scenario_forecast(*args, **kwargs):
        result = baseline.copy()
        result.loc[result["TEAM"] == "T1", ["PROJECTED_WINS", "PLAYOFF_PROB", "CHAMP_PROB"]] = [
            46.0,
            0.68,
            0.09,
        ]
        return result

    monkeypatch.setattr(predictions_router, "season_forecast", fake_scenario_forecast)
    upcoming = prediction_seasons()[1]
    response = api.post(
        "/predict/season/scenario",
        json={
            "season": upcoming,
            "n_sims": 1_000,
            "changes": [{"player": "A0", "games_missed": 30, "projected_minutes": 34}],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["baseline_immutable"] is True
    assert body["outcomes"][0]["before"]["projected_wins"] == 50
    assert body["outcomes"][0]["after"]["projected_wins"] == 46
    assert body["outcomes"][0]["change"]["championship_probability"] == pytest.approx(-0.06)
    assert body["changes"][0]["games_missed"] == 30
    assert body["salary_validation"][0]["status"] == "pass"
    assert inputs.players.set_index("PLAYER_NAME").at["A0", "PROJECTED_MIN"] == 40

    duplicate = api.post(
        "/predict/season/scenario",
        json={
            "season": upcoming,
            "changes": [{"player": "A0"}, {"player": "A0"}],
        },
    )
    assert duplicate.status_code == 422


def test_player_season_projection_exposes_ranges_and_award_method(api, monkeypatch):
    monkeypatch.setattr(
        predictions_router,
        "get_player_season_metrics",
        lambda: {"metrics": {"players": 241}},
    )
    upcoming = prediction_seasons()[1]
    response = api.get("/predict/players", params={"season": upcoming, "limit": 10})
    assert response.status_code == 200
    body = response.json()
    assert body["version"] == "player-season-v1"
    assert body["players"][0]["PTS_LOW"] <= body["players"][0]["PROJECTED_PTS"]
    assert "field-calibrated" in body["awards_method"]
    assert body["holdout"]["metrics"]["players"] == 241


def test_lineup_prediction(api_with_models, monkeypatch):
    roster = pd.DataFrame(
        {
            "PLAYER_ID": [1, 2, 3, 4, 5],
            "PLAYER_NAME": ["Alice", "Bob", "Carol", "Dan", "Eve"],
            "TEAM_ABBREVIATION": ["T1"] * 5,
            "MIN": [35.0, 34.0, 33.0, 32.0, 31.0],
            "PLUS_MINUS": [5.0, 4.0, 3.0, 2.0, 1.0],
        }
    )
    monkeypatch.setattr(predictions_router, "league_with_ratings", lambda client: roster)
    response = api_with_models.get(
        "/predict/lineup",
        params=[("team", "T1"), *[("player_ids", player_id) for player_id in range(1, 6)]],
    )
    assert response.status_code == 200
    assert response.json()["minutes_together"] == 180
    assert response.json()["source"] == "observed_blend"


def test_methodology(api):
    response = api.get("/methodology")
    assert response.status_code == 200
    body = response.json()
    assert body["journey"][-1]["accuracy"] == 70.2
    assert set(body["models"]) == {"outcome", "simulator", "points", "lineup", "season"}
    assert set(body["registry"]) == {
        "outcome",
        "player_points",
        "player_season",
        "lineup",
        "score_simulator",
        "season_forecast",
    }
    assert "status" in body["registry"]["season_forecast"]
    registry = api.get("/methodology/registry")
    assert registry.status_code == 200
    assert registry.json()["models"]["lineup"]["kind"] == "observed/proxy blend"
    assert registry.json()["manifest"]["status"] == "available"


def test_manifest_endpoint_reports_verification(api, monkeypatch):
    from nba_insights.api import deps

    response = api.get("/methodology/manifest")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "available"
    assert set(body["manifest"]["runs"]) == {"train", "season_backtest", "player_backtest"}
    # artifacts are local-only, so CI sees them missing; either way it is explicit
    assert body["verification"]["status"] in {"verified", "drift"}
    assert set(body["verification"]["artifacts"].values()) <= {"match", "mismatch", "missing"}

    monkeypatch.setattr(deps, "load_manifest", lambda: None)
    missing = api.get("/methodology/manifest").json()
    assert missing["status"] == "missing"
    assert missing["manifest"] is None
    assert missing["verification"]["status"] == "manifest_missing"
    assert api.get("/methodology/registry").json()["manifest"] == {
        "status": "missing",
        "updated_at": None,
        "verification": "manifest_missing",
    }


def test_headshot_proxy(api, monkeypatch):
    monkeypatch.setattr(
        players_router, "_fetch_headshot", lambda pid: b"fakepng" if pid == 1 else None
    )
    ok = api.get("/players/1/headshot")
    assert ok.status_code == 200
    assert ok.headers["content-type"] == "image/png"
    assert ok.content == b"fakepng"
    assert api.get("/players/2/headshot").status_code == 404


STATIC_DIR = Path(__file__).parents[1] / "src" / "nba_insights" / "api" / "static"
# Every first-party module, discovered from disk so new pages are covered.
PWA_MODULES = tuple(
    sorted(
        path.relative_to(STATIC_DIR).as_posix()
        for path in STATIC_DIR.rglob("*.js")
        if "vendor" not in path.parts and path.name != "sw.js"
    )
)
PWA_STYLES = tuple(
    sorted(path.relative_to(STATIC_DIR).as_posix() for path in STATIC_DIR.rglob("*.css"))
)


def test_service_worker_precaches_every_module(api):
    worker = api.get("/app/sw.js").text
    missing = [name for name in (*PWA_MODULES, *PWA_STYLES) if f'"/app/{name}"' not in worker]
    assert not missing, f"not precached for offline use: {missing}"


def test_mobile_app_shell_served(api):
    r = api.get("/app/")
    assert r.status_code == 200
    asset_responses = {name: api.get(f"/app/{name}") for name in (*PWA_STYLES, *PWA_MODULES)}
    assert all(response.status_code == 200 for response in asset_responses.values())
    source = "\n".join([r.text, *(response.text for response in asset_responses.values())])
    assert "POSSESSION LAB" in source
    assert 'data-page="overview"' not in r.text
    assert '<button class="nav-link active" data-page="tonight">' in r.text
    assert '<section id="page-tonight" class="page active">' in r.text
    linked = [line for line in r.text.splitlines() if 'rel="stylesheet"' in line]
    # cascade order matters: breakpoints override page rules, viz comes last
    assert [line.split('href="')[1].split('"')[0] for line in linked] == [
        "styles/base.css",
        "styles/pages.css",
        "styles/responsive.css",
        "styles/viz.css",
    ]
    assert '<script type="module" src="app.js"></script>' in r.text
    assert (
        r.text.index('src="vendor/d3.min.js"')
        < r.text.index('src="vendor/plot.umd.min.js"')
        < r.text.index('src="app.js"')
    )
    assert 'from "./core.js"' in source
    assert 'from "../visualizations.js"' in source
    # unknown hashes falling back to Tonight is a browser behaviour test:
    # test_pwa_browser.py::test_unknown_hash_falls_back_to_tonight
    desktop_nav = r.text.split('<nav class="desktop-nav"', 1)[1].split("</nav>", 1)[0]
    mobile_nav = r.text.split('<nav class="mobile-nav"', 1)[1].split("</nav>", 1)[0]
    assert desktop_nav.count("data-page=") == 6
    assert mobile_nav.count("data-page=") == 5  # Matchup lab lives in More on the phone
    assert 'data-page="matchup"' not in mobile_nav
    assert 'data-page="more"' in desktop_nav
    assert 'id="page-more"' in source
    assert 'id="page-outlook"' in source
    matchup = r.text.split('id="page-matchup"', 1)[1].split('id="page-more"', 1)[0]
    assert 'id="season-forecast"' not in matchup
    assert 'id="scenario-lab"' not in matchup
    assert 'id="pulse-context"' in source
    assert "pulseData.minimum_games" in source
    assert 'data-player-id="' in source
    assert "openTeamRoom" in source
    assert "openMatchup" in source
    assert 'id="more-ask"' in source
    assert "Ask AI is not configured" in source
    assert 'data-retry="pulse"' in source
    assert 'data-search-example="Nikola Jokic"' in source
    assert "fonts.googleapis.com" not in source
    assert 'window.addEventListener("offline"' in source
    assert 'aria-current", "page"' in source
    assert "heading.focus({preventScroll:true})" in source
    assert 'role="table"' in source
    assert "Shot intelligence" in source
    assert "Ask the league" in source
    assert "Methodology" in source
    assert 'id="prediction-season"' in source
    assert 'id="season-forecast"' in source
    assert 'id="team-comparison-output"' in source
    assert 'id="scenario-lab"' in source
    assert 'id="page-tracking"' in source
    assert "nba-insights-favorites-v1" in source
    assert "Notification.requestPermission" in source
    assert "BASELINE IS NEVER OVERWRITTEN" in source
    assert "Export JSON" in source
    assert "At-a-glance skill profile" in source
    assert "LEAGUE PERCENTILE · HIGHER IS BETTER" in source
    assert "mountCompareVisuals(names,result)" in source
    assert "compareDumbbellPlot" in source
    assert 'class="explore-player-link"' in source
    assert 'showPage("players")' in source
    assert "loadProfile(playerId, playerName)" in source
    # Radar/octagon shapes were replaced by common-scale percentile dot plots.
    assert "octagon" not in source.lower()
    assert "percentileDotPlot(positionPercentiles" in source
    for builder in (
        "careerTrendPlot",
        "splitSmallMultiples",
        "teamQuadrantPlot",
        "fourFactorBulletPlot",
        "onOffSwingPlot",
        "leaderboardPlot",
        "metricScatterPlot",
        "advancedBoxDumbbellPlot",
        "gameFlowPlot",
        "calibrationPlot",
        "journeyPlot",
    ):
        assert f"{builder}(" in source
    assert '<table class="viz-table">' in source
    assert "grid-template-columns: repeat(3,minmax(0,1fr))" in source
    assert "<h3>Exact percentiles</h3>" not in source
    assert "East, West, playoffs and trophies" in source
    assert 'class="wrap matchup-wrap"' in source
    assert "grid-template-columns: repeat(2,minmax(0,1fr))" in source
    assert ".forecast-conferences > section { min-width: 0; }" in source
    assert "Model registry" in source
    assert "Season forecast backtest" in source
    assert 'id="lineup-slots"' in source
    assert "The player box score becomes available after the game is final" in source
    assert "exploreScatterPlot" in source
    assert "winIntervalPlot" in source
    assert "matchupRankPlot" in source
    assert "driverWaterfallPlot" in source
    assert "View exact matchup values and ranks" in source
    manifest = api.get("/app/manifest.json")
    assert manifest.status_code == 200
    manifest_body = manifest.json()
    assert manifest_body["name"] == "POSSESSION LAB"
    assert manifest_body["scope"] == "/app/"
    assert {icon["sizes"] for icon in manifest_body["icons"]} == {
        "192x192",
        "512x512",
    }
    for asset in (
        "icon-192.png",
        "icon-512.png",
        "maskable-512.png",
        "apple-touch-icon.png",
        "fonts/oswald-600.ttf",
        *PWA_STYLES,
        "core.js",
        *PWA_MODULES,
        "vendor/d3.min.js",
        "vendor/plot.umd.min.js",
    ):
        assert api.get(f"/app/{asset}").status_code == 200
    service_worker = api.get("/app/sw.js")
    assert service_worker.status_code == 200
    assert "fetch(e.request)" in service_worker.text
    assert "nba-insights-shell-v49" in service_worker.text
    assert "nba-insights-public-data-v1" in service_worker.text
    assert '!e.request.headers.has("Authorization")' in service_worker.text
    assert '!e.request.headers.has("X-API-Key")' in service_worker.text
    assert api.get("/", follow_redirects=False).status_code in (302, 307)


def test_app_metadata(api):
    response = api.get("/meta")
    assert response.status_code == 200
    body = response.json()
    assert body["current_season"] in body["seasons"]
    assert body["prediction_seasons"] == prediction_seasons()
    assert isinstance(body["capabilities"]["ask_ai"], bool)
    assert body["capabilities"]["private_salary"] == "local_requests_only"
    assert set(body["capabilities"]["models"]) == {"outcome", "points", "lineup"}


def test_health_and_readiness_do_not_require_data_or_models(api):
    assert api.get("/healthz").json() == {"status": "ok"}
    readiness = api.get("/readyz")
    assert readiness.status_code == 200
    assert readiness.json()["status"] == "ready"
    assert readiness.json()["pwa_shell"] is True


def test_compare_poster_endpoint(api):
    params = {"names": ["Alice Hooper", "Bob Rimson"]}
    html = api.get("/posters/compare", params=params)
    assert html.status_code == 200
    assert html.headers["content-type"].startswith("text/html")
    assert "Alice Hooper" in html.text

    png = api.get("/posters/compare", params={**params, "format": "png"})
    assert png.status_code == 200
    assert png.headers["content-type"] == "image/png"
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n"

    missing = api.get("/posters/compare", params={"names": ["Alice Hooper", "Zelda"]})
    assert missing.status_code == 404
    assert api.get("/posters/compare", params={**params, "format": "gif"}).status_code == 422


def test_game_poster_endpoint(api_with_model):
    html = api_with_model.get("/posters/game", params={"home": "T1", "away": "T4"})
    assert html.status_code == 200
    assert "T1" in html.text and "T4" in html.text

    png = api_with_model.get("/posters/game", params={"home": "T1", "away": "T4", "format": "png"})
    assert png.status_code == 200
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n"

    bad = api_with_model.get("/posters/game", params={"home": "T1", "away": "ZZZ"})
    assert bad.status_code == 404


def test_card_html(api):
    r = api.get("/players/1/card")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "Alice Hooper" in r.text
    assert "PTS / game" in r.text
    assert "League percentile" in r.text


def test_degraded_sections_carry_reason_codes(api):
    # The fixture's draft history, ratings, and DARKO sources are down.
    insights = api.get("/players/1/insights").json()
    assert insights["draft"] is None
    assert insights["degraded"] == [{"section": "draft", "reason": "upstream_unavailable"}]

    profile = api.get("/teams/T1/profile").json()
    assert {"section": "draft", "reason": "upstream_unavailable"} not in profile["degraded"]
    assert all(set(item) == {"section", "reason"} for item in profile["degraded"])


def test_box_score_of_an_unfinished_game_never_fetches_the_permanent_copy(api):
    client = FakeNBAClient()
    client.player_games = lambda *args, **kwargs: pd.DataFrame()
    fetched = []
    client.box_score = lambda game_id: fetched.append(game_id) or pd.DataFrame()
    app.dependency_overrides[get_client] = lambda: client
    response = api.get("/games/002/box-score")  # scheduled, not final
    assert response.status_code == 404
    assert "once the game is final" in response.json()["detail"]
    assert fetched == []


def test_box_score_with_an_unknown_schedule_status_is_404_not_500(api):
    client = FakeNBAClient()
    client.player_games = lambda *args, **kwargs: pd.DataFrame()
    schedule = client.schedule()
    client.schedule = lambda *args, **kwargs: schedule.assign(gameStatus=[None, None])
    app.dependency_overrides[get_client] = lambda: client
    assert api.get("/games/001/box-score").status_code == 404


def test_box_score_upstream_outage_is_503_not_404(api):
    client = FakeNBAClient()
    client.player_games = lambda *args, **kwargs: pd.DataFrame()

    def down(game_id):
        raise UpstreamError("box score endpoint down")

    client.box_score = down
    app.dependency_overrides[get_client] = lambda: client
    response = api.get("/games/001/box-score")
    assert response.status_code == 503
    assert response.json()["reason"] == "upstream_unavailable"


def _fake_anthropic(monkeypatch, messages=None, error=None):
    """Install a minimal stand-in for the optional anthropic SDK."""
    import sys
    import types

    module = types.ModuleType("anthropic")

    class APIError(Exception):
        pass

    class AuthenticationError(APIError):
        pass

    class Runner:
        def __iter__(self):
            if error is not None:
                raise error(module)
            return iter(messages or [])

    class Anthropic:
        def __init__(self):
            self.beta = types.SimpleNamespace(
                messages=types.SimpleNamespace(tool_runner=lambda **kwargs: Runner())
            )

    module.APIError = APIError
    module.AuthenticationError = AuthenticationError
    module.Anthropic = Anthropic
    module.beta_tool = lambda function: function
    monkeypatch.setitem(sys.modules, "anthropic", module)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    return module


def test_ask_answers_and_falls_back_on_an_empty_stream(api, monkeypatch):
    import types

    text = types.SimpleNamespace(type="text", text="Alice leads with 9.1 assists.")
    tool = types.SimpleNamespace(type="tool_use")
    _fake_anthropic(monkeypatch, messages=[types.SimpleNamespace(content=[tool, text])])
    answered = api.post("/ask", json={"question": "Who leads in assists?"})
    assert answered.status_code == 200
    assert answered.json()["answer"] == "Alice leads with 9.1 assists."

    _fake_anthropic(monkeypatch, messages=[])
    empty = api.post("/ask", json={"question": "Who leads in assists?"})
    assert empty.status_code == 200
    assert empty.json()["answer"] == "No answer was produced."


def test_ask_provider_failures_are_categorized(api, monkeypatch):
    _fake_anthropic(monkeypatch, error=lambda module: module.APIError("overloaded"))
    failed = api.post("/ask", json={"question": "Who leads in assists?"})
    assert failed.status_code == 502
    assert failed.json()["reason"] == "provider_failed"

    _fake_anthropic(monkeypatch, error=lambda module: module.AuthenticationError("bad key"))
    rejected = api.post("/ask", json={"question": "Who leads in assists?"})
    assert rejected.status_code == 503


def test_opening_week_team_comparison_uses_last_season_sample(api_with_model):
    from nba_insights.config import previous_season

    current = prediction_seasons()[0]
    client = FakeNBAClient()

    def team_games(season=None):
        games = synthetic_team_games(40)
        if season in (None, current):  # T4 has not played this season yet
            return games[games["TEAM_ABBREVIATION"] != "T4"]
        return games

    client.team_games = team_games
    app.dependency_overrides[get_client] = lambda: client
    assert "T4" in api_with_model.get("/teams").json()  # listed before its first game
    response = api_with_model.get("/teams/compare", params={"home": "T1", "away": "T4"})
    assert response.status_code == 200
    body = response.json()
    assert body["sample"]["season"] == previous_season(current)
    assert any("has not played" in note for note in body["limitations"])
    assert (
        api_with_model.get("/predict/game", params={"home": "T1", "away": "T4"}).status_code == 200
    )


def test_player_without_games_this_season_falls_back_to_last_season(api, monkeypatch):
    from nba_insights.config import previous_season

    current = prediction_seasons()[0]
    full = FakeNBAClient().league_player_stats()

    def league(client, season=None):
        return full.iloc[0:0] if season in (None, current) else full

    monkeypatch.setattr(players_router, "league_with_ratings", league)
    for path in ("/players/1/percentiles", "/players/1/insights", "/players/1/similar"):
        response = api.get(path)
        assert response.status_code == 200, path
        assert response.json()["season"] == previous_season(current), path
    explicit = api.get("/players/1/insights", params={"season": current})
    assert explicit.status_code == 404  # an explicit season is honored, no fallback


def test_team_tricodes_merges_last_season_with_current():
    from nba_insights.api.shared import team_tricodes

    class Client:
        def team_games(self, season):
            if season == "2025-26":
                return pd.DataFrame({"TEAM_ID": [1, 2], "TEAM_ABBREVIATION": ["AAA", "BBB"]})
            return pd.DataFrame({"TEAM_ID": [2, 3], "TEAM_ABBREVIATION": ["BBX", "CCC"]})

    assert team_tricodes(Client(), "2026-27") == {1: "AAA", 2: "BBX", 3: "CCC"}


def test_drift_endpoint_reports_missing_then_the_latest_report(api, monkeypatch):
    from nba_insights.api.routers import methodology as methodology_router

    monkeypatch.setattr(methodology_router, "get_drift_report", lambda: None)
    assert api.get("/methodology/drift").json() == {"status": "missing"}
    report = {
        "season": "2026-27",
        "as_of": "2026-11-01",
        "generated_at": "2026-11-02T06:00:00+00:00",
        "recent": {"days": 28, "n_games": 120, "log_loss": 0.6},
        "drift": {"status": "ok", "rule": "r"},
    }
    monkeypatch.setattr(methodology_router, "get_drift_report", lambda: report)
    body = api.get("/methodology/drift").json()
    assert body["status"] == "available"
    assert body["drift"]["status"] == "ok" and body["recent"]["n_games"] == 120


def test_drift_endpoint_serves_a_generated_report_with_a_replaced_holdout(api, monkeypatch):
    # A report as the pipeline writes it (live_calibration + season and
    # generated_at), so the strict response schema sees every real field.
    import numpy as np

    from nba_insights.api.routers import methodology as methodology_router
    from nba_insights.ml.drift import live_calibration

    games = pd.DataFrame(
        {
            "GAME_DATE": pd.date_range("2026-10-20", periods=240, freq="6h"),
            "home_win": np.tile([1, 0, 1], 80),
        }
    )
    report = live_calibration(
        games, pd.Series(np.full(240, 0.6)), {"log_loss": 0.63}, reference_overlaps=True
    )
    report |= {"season": "2026-27", "generated_at": "2026-12-19T11:06:35+00:00"}
    monkeypatch.setattr(methodology_router, "get_drift_report", lambda: report)
    response = api.get("/methodology/drift")
    assert response.status_code == 200
    body = response.json()
    assert body["reference"]["source"] == "season_before_recent_window"
    assert body["holdout_reference"] == {"log_loss": 0.63}
    assert body["drift"]["reference_log_loss"] == body["reference"]["log_loss"]


def test_matchup_players_reuse_projections_until_the_data_changes(api_with_models, monkeypatch):
    from nba_insights.api.routers import predictions

    fetched = {"game_finder/P/2026-27": "2026-12-21T06:00:00+00:00"}

    def freshness(client, key, season):
        stamp = fetched.get(key.replace(season, "2026-27"), "2026-12-21T06:00:00+00:00")
        stale = key.startswith("game_finder/T/") and fetched.get("team_stale", False)
        return {"fetched_at": stamp, "age_seconds": 0.0, "stale": stale}

    monkeypatch.setattr(predictions, "cache_freshness", freshness)
    monkeypatch.setattr(
        predictions,
        "_log_version",
        lambda client, key: freshness(client, key, key.rsplit("/", 1)[1])["fetched_at"],
    )
    monkeypatch.setattr(predictions, "_ROTATION_MEMO", {})
    model = FakePointsModel()  # one loaded model per process, as get_points_model serves
    app.dependency_overrides[get_points_model] = lambda: model
    calls = []
    real = predictions._project_sides
    monkeypatch.setattr(
        predictions, "_project_sides", lambda *args: calls.append(args[3:5]) or real(*args)
    )
    params = {"home": "T1", "away": "T4", "top": 2}
    first = api_with_models.get("/predict/matchup-players", params=params).json()
    again = api_with_models.get("/predict/matchup-players", params=params).json()
    assert calls == [("T1", "T4")] and again == first
    # a different request is its own entry
    api_with_models.get("/predict/matchup-players", params={**params, "home_missing_min": 20})
    assert len(calls) == 2
    # staleness is read every call, never from the memo
    fetched["team_stale"] = True
    assert api_with_models.get("/predict/matchup-players", params=params).json()["stale"] is True
    assert len(calls) == 2
    # a refreshed player log recomputes
    fetched["game_finder/P/2026-27"] = "2026-12-21T18:00:00+00:00"
    api_with_models.get("/predict/matchup-players", params=params)
    assert len(calls) == 3

    # a log refreshed while this request read it: computed, but not memoized
    def moving(client, key):
        if key.startswith("game_finder/P/") and not fetched.get("moved"):
            fetched["moved"] = True  # the version read before the data is the old one
            old = fetched["game_finder/P/2026-27"]
            fetched["game_finder/P/2026-27"] = "2026-12-21T19:05:00+00:00"
            return old
        return freshness(client, key, key.rsplit("/", 1)[1])["fetched_at"]

    monkeypatch.setattr(predictions, "_log_version", moving)
    api_with_models.get("/predict/matchup-players", params=params)
    api_with_models.get("/predict/matchup-players", params=params)
    assert len(calls) == 5  # the first read moved: both computed, the second memoized
    api_with_models.get("/predict/matchup-players", params=params)
    assert len(calls) == 5
    # a different model object (a reload) never reuses another model's projections
    app.dependency_overrides[get_points_model] = FakePointsModel
    api_with_models.get("/predict/matchup-players", params=params)
    assert len(calls) == 6


def test_log_version_reads_only_the_timestamp(tmp_path):
    from nba_insights.api.routers.predictions import _log_version
    from nba_insights.store.cache import Cache

    class Client:
        cache = Cache(tmp_path / "cache.db")

    Client.cache.put("game_finder/P/2026-27", pd.DataFrame({"A": [1]}))
    stamp = _log_version(Client(), "game_finder/P/2026-27")
    assert stamp == Client.cache.entry_info("game_finder/P/2026-27")["fetched_at"]
    assert _log_version(Client(), "missing") is None
    assert _log_version(object(), "game_finder/P/2026-27") is None


def test_app_files_are_revalidated_on_every_load(api):
    for path in ("/app/", "/app/render.js", "/app/pages/tonight.js", "/app/sw.js"):
        response = api.get(path)
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "no-cache", path
    # an unchanged file is a cheap 304
    first = api.get("/app/render.js")
    again = api.get("/app/render.js", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert 'cache: "no-cache"' in api.get("/app/sw.js").text
