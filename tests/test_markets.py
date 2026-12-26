"""Offline tests for the Kalshi/Polymarket price tracker."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from nba_insights import markets as tracker
from nba_insights.analysis.markets import (
    game_lines,
    market_scorecard,
    match_prices,
    opening_closing,
    schedule_games,
)
from nba_insights.ingest.markets import decode_kalshi, decode_polymarket
from nba_insights.store import Cache


def kalshi_market(team: str, bid: str, ask: str, last: str = "0.5") -> dict:
    return {
        "event_ticker": "KXNBAGAME-26NOV19GSWMEM",
        "ticker": f"KXNBAGAME-26NOV19GSWMEM-{team}",
        "yes_bid_dollars": bid,
        "yes_ask_dollars": ask,
        "last_price_dollars": last,
        "volume_fp": "1000.00",
    }


def polymarket_event(outcomes: list[str], best_bid: float, best_ask: float) -> dict:
    return {
        "slug": "nba-gsw-mem-2026-11-19",
        "eventDate": "2026-11-19",
        "teams": [
            {"name": "Warriors", "abbreviation": "gsw", "ordering": "away"},
            {"name": "Grizzlies", "abbreviation": "mem", "ordering": "home"},
        ],
        "markets": [
            {"sportsMarketType": "spreads", "outcomes": '["Grizzlies", "Warriors"]'},
            {
                "sportsMarketType": "moneyline",
                "outcomes": str(outcomes).replace("'", '"'),
                "outcomePrices": '["0.335", "0.665"]',
                "bestBid": best_bid,
                "bestAsk": best_ask,
                "volumeNum": 1500.0,
            },
        ],
    }


def test_decode_kalshi_keeps_home_market_and_parses_ticker():
    df = decode_kalshi([kalshi_market("GSW", "0.33", "0.34"), kalshi_market("MEM", "0.66", "0.67")])
    assert len(df) == 1
    row = df.iloc[0]
    assert (row["GAME_DATE"], row["AWAY"], row["HOME"]) == ("2026-11-19", "GSW", "MEM")
    assert row["HOME_PRICE"] == pytest.approx(0.665)
    assert (row["HOME_BID"], row["HOME_ASK"]) == (0.66, 0.67)


def test_decode_kalshi_one_sided_book_falls_back_to_last_trade():
    df = decode_kalshi([kalshi_market("MEM", "0.0000", "1.0000", last="0.61")])
    assert df.iloc[0]["HOME_PRICE"] == pytest.approx(0.61)
    assert pd.isna(df.iloc[0]["HOME_BID"]) and pd.isna(df.iloc[0]["HOME_ASK"])


def test_decode_kalshi_rejects_payload_with_no_parseable_game():
    with pytest.raises(ValueError):
        decode_kalshi([{"event_ticker": "SOMETHING-ELSE", "ticker": "X"}])
    assert decode_kalshi([]).empty


def test_decode_polymarket_mirrors_quote_when_home_listed_second():
    # bestBid/bestAsk quote the first outcome (Warriors, away)
    df = decode_polymarket([polymarket_event(["Warriors", "Grizzlies"], 0.33, 0.34)])
    row = df.iloc[0]
    assert (row["AWAY"], row["HOME"]) == ("GSW", "MEM")
    assert row["HOME_BID"] == pytest.approx(0.66)
    assert row["HOME_ASK"] == pytest.approx(0.67)
    assert row["HOME_PRICE"] == pytest.approx(0.665)


def test_decode_polymarket_home_listed_first_uses_quote_directly():
    event = polymarket_event(["Grizzlies", "Warriors"], 0.66, 0.67)
    event["markets"][1]["outcomePrices"] = '["0.665", "0.335"]'
    row = decode_polymarket([event]).iloc[0]
    assert (row["HOME_BID"], row["HOME_ASK"]) == (0.66, 0.67)


def test_decode_polymarket_skips_events_without_moneyline_or_teams():
    event = polymarket_event(["Warriors", "Grizzlies"], 0.33, 0.34)
    no_teams = {**event, "teams": []}
    no_moneyline = {**event, "markets": event["markets"][:1]}
    assert decode_polymarket([no_teams, no_moneyline]).empty


def make_schedule() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "gameId": ["0022600270", "0022600271"],
            "gameDateEst": ["2026-11-19T00:00:00Z", "2026-11-19T00:00:00Z"],
            "gameDateTimeUTC": ["2026-11-20T01:00:00Z", "2026-11-20T01:00:00Z"],
            "awayTeam_teamTricode": ["GSW", "NYK"],
            "homeTeam_teamTricode": ["MEM", "MIN"],
            "gameStatus": [3, 1],
            "homeTeam_score": [120, 0],
            "awayTeam_score": [110, 0],
        }
    )


def test_schedule_games_marks_results_only_for_finished_games():
    games = schedule_games(make_schedule()).set_index("GAME_ID")
    assert games.loc["0022600270", "HOME_WIN"] == 1.0
    assert math.isnan(games.loc["0022600271", "HOME_WIN"])
    assert games.loc["0022600270", "GAME_DATE"] == "2026-11-19"


def test_match_prices_drops_games_already_under_way():
    games = schedule_games(make_schedule())
    prices = decode_kalshi([kalshi_market("MEM", "0.66", "0.67")])
    before = match_prices(games, prices, pd.Timestamp("2026-11-20T00:30Z"))
    after = match_prices(games, prices, pd.Timestamp("2026-11-20T01:30Z"))
    assert list(before["GAME_ID"]) == ["0022600270"]
    assert after.empty


def snapshot_row(
    at: str, price: float, model: float, bid: float, ask: float, injured: float | None = None
) -> dict:
    return {
        "SNAPSHOT_AT": pd.Timestamp(at),
        "SOURCE": "kalshi",
        "MARKET_ID": "KXNBAGAME-26NOV19GSWMEM",
        "GAME_ID": "0022600270",
        "GAME_DATE": "2026-11-19",
        "TIP_UTC": pd.Timestamp("2026-11-20T01:00Z"),
        "AWAY": "GSW",
        "HOME": "MEM",
        "HOME_PRICE": price,
        "HOME_BID": bid,
        "HOME_ASK": ask,
        "VOLUME": 1.0,
        "MODEL_HOME_PROB": model,
        "MODEL_HOME_PROB_INJ": injured,
    }


def test_opening_closing_ignores_snapshots_after_tip():
    snaps = pd.DataFrame(
        [
            snapshot_row("2026-11-19T12:00Z", 0.60, 0.70, 0.59, 0.61),
            snapshot_row("2026-11-20T00:50Z", 0.64, 0.70, 0.63, 0.65),
            snapshot_row("2026-11-20T02:00Z", 0.90, 0.70, 0.89, 0.91),  # in-game
        ]
    )
    line = opening_closing(snaps).iloc[0]
    assert line["OPEN_PRICE"] == 0.60
    assert line["CLOSE_PRICE"] == 0.64
    assert line["HOME_ASK"] == 0.65


def test_market_scorecard_clv_and_roi_on_model_side():
    snaps = pd.DataFrame(
        [
            snapshot_row("2026-11-19T12:00Z", 0.60, 0.70, 0.59, 0.61),
            snapshot_row("2026-11-20T00:50Z", 0.64, 0.70, 0.63, 0.65),
        ]
    )
    card = market_scorecard(opening_closing(snaps), schedule_games(make_schedule())).iloc[0]
    assert card["GAMES"] == 1
    # model liked home at open (0.70 vs 0.60); the line moved 4 points its way
    assert card["CLV_MEAN"] == pytest.approx(0.04)
    # home bet at the 0.65 ask won: profit 1/0.65 - 1
    assert card["BETS"] == 1
    assert card["ROI"] == pytest.approx(1 / 0.65 - 1)
    assert card["MODEL_LOG_LOSS"] == pytest.approx(-math.log(0.70))
    assert card["MARKET_LOG_LOSS"] == pytest.approx(-math.log(0.64))


def test_market_scorecard_skips_games_last_priced_long_before_tip():
    # tip-off is 01:00Z: an outage after 12:00Z leaves no closing price
    games = schedule_games(make_schedule())
    old = pd.DataFrame([snapshot_row("2026-11-19T12:00Z", 0.60, 0.70, 0.59, 0.61)])
    assert market_scorecard(opening_closing(old), games).empty
    edge_of_limit = pd.DataFrame([snapshot_row("2026-11-20T00:00Z", 0.60, 0.70, 0.59, 0.61)])
    assert market_scorecard(opening_closing(edge_of_limit), games).iloc[0]["GAMES"] == 1


def test_market_scorecard_skips_prices_after_a_tip_moved_earlier():
    # logged against a 02:00Z tip; the schedule now says 01:00Z
    row = snapshot_row("2026-11-20T01:30Z", 0.90, 0.70, 0.89, 0.91)
    lines = opening_closing(pd.DataFrame([{**row, "TIP_UTC": pd.Timestamp("2026-11-20T02:00Z")}]))
    assert len(lines) == 1
    assert market_scorecard(lines, schedule_games(make_schedule())).empty


def test_game_lines_put_open_and_close_beside_the_model():
    snaps = pd.DataFrame(
        [
            snapshot_row("2026-11-19T12:00Z", 0.60, 0.70, 0.59, 0.61),
            snapshot_row("2026-11-20T00:50Z", 0.64, 0.70, 0.63, 0.65),
        ]
    )
    rows = game_lines(opening_closing(snaps), schedule_games(make_schedule()))
    assert len(rows) == 1
    row = rows.iloc[0]
    assert (row["AWAY"], row["HOME"]) == ("GSW", "MEM")
    assert row["OPEN_PRICE"] == 0.60 and row["CLOSE_PRICE"] == 0.64
    assert row["MODEL_EDGE"] == pytest.approx(0.70 - 0.64)
    assert row["HOME_WIN"] == 1 and row["STATUS"] == "final"


def test_game_lines_mark_unplayed_games_as_upcoming():
    snaps = pd.DataFrame([snapshot_row("2026-11-19T12:00Z", 0.60, 0.70, 0.59, 0.61)])
    games = schedule_games(make_schedule()).assign(HOME_WIN=np.nan)
    row = game_lines(opening_closing(snaps), games).iloc[0]
    assert row["STATUS"] == "upcoming" and pd.isna(row["HOME_WIN"])


def test_game_lines_of_an_empty_log_is_an_empty_table():
    rows = game_lines(pd.DataFrame(), pd.DataFrame())
    assert rows.empty and "MODEL_EDGE" in rows.columns


class FakeClient:
    """Serves fixed prices stamped as fetched at *fetched_at* (None: now)."""

    def __init__(
        self,
        cache: Cache,
        kalshi_fails: bool = False,
        fetched_at: pd.Timestamp | None = None,
        kalshi_fetched_at: pd.Timestamp | None = None,
    ) -> None:
        self.cache = cache
        self.kalshi_fails = kalshi_fails
        self.fetched_at = fetched_at
        self.kalshi_fetched_at = kalshi_fetched_at
        self.seasons: list[str | None] = []

    def _stamp(self, prices: pd.DataFrame, at: pd.Timestamp | None) -> pd.DataFrame:
        return prices.assign(FETCHED_AT=at or self.fetched_at or pd.Timestamp.now("UTC"))

    def kalshi_nba_games(self) -> pd.DataFrame:
        if self.kalshi_fails:
            from nba_insights.errors import UpstreamError

            raise UpstreamError("kalshi down")
        prices = decode_kalshi([kalshi_market("MEM", "0.66", "0.67")])
        return self._stamp(prices, self.kalshi_fetched_at)

    def polymarket_nba_games(self, season: str | None = None) -> pd.DataFrame:
        self.seasons.append(season)
        prices = decode_polymarket([polymarket_event(["Warriors", "Grizzlies"], 0.33, 0.34)])
        return self._stamp(prices, None)

    def schedule(self, season: str | None = None) -> pd.DataFrame:
        self.seasons.append(season)
        return make_schedule()


@pytest.fixture
def fake_model(monkeypatch):
    seen_missing = []

    def fake_probabilities(client, rows, missing=None):
        seen_missing.append(missing)
        return pd.DataFrame({"MODEL_HOME_PROB": 0.6, "MODEL_HOME_PROB_INJ": 0.55}, index=rows.index)

    monkeypatch.setattr(tracker, "model_probabilities", fake_probabilities)
    injuries = {("2026-11-19", "GSW", "MEM"): (10.0, 40.0)}
    monkeypatch.setattr(tracker, "injury_minutes", lambda client, now, first_tip: injuries)
    return seen_missing, injuries


def test_take_snapshot_appends_and_survives_one_exchange_failing(tmp_path, fake_model):
    seen_missing, injuries = fake_model
    cache = Cache(tmp_path / "cache.sqlite3")
    now = pd.Timestamp("2026-11-20T00:30Z")

    recorded, failures = tracker.take_snapshot(FakeClient(cache, fetched_at=now), now=now)
    assert (recorded, failures) == (2, 0)

    later = pd.Timestamp("2026-11-20T00:45Z")
    client = FakeClient(cache, kalshi_fails=True, fetched_at=later)
    recorded, failures = tracker.take_snapshot(client, now=later)
    assert (recorded, failures) == (1, 1)

    log = tracker.load_snapshots(FakeClient(cache))
    assert len(log) == 3
    assert sorted(log["SOURCE"]) == ["kalshi", "polymarket", "polymarket"]
    assert (log["MODEL_HOME_PROB"] == 0.6).all()
    assert (log["MODEL_HOME_PROB_INJ"] == 0.55).all()
    assert seen_missing == [injuries, injuries]


def test_take_snapshot_skips_stale_fallback_prices(tmp_path, fake_model):
    # Kalshi's refresh failed and the cache served its 18:00 copy at 19:45:
    # recording it would pass an old quote off as the closing line
    cache = Cache(tmp_path / "cache.sqlite3")
    now = pd.Timestamp("2026-11-20T00:45Z")
    client = FakeClient(cache, fetched_at=now, kalshi_fetched_at=pd.Timestamp("2026-11-19T23:00Z"))
    recorded, failures = tracker.take_snapshot(client, now=now)
    assert (recorded, failures) == (1, 1)
    assert tracker.load_snapshots(client)["SOURCE"].tolist() == ["polymarket"]


def test_log_projections_rewrites_upcoming_games_until_tip(tmp_path, monkeypatch):
    from nba_insights.api import shared
    from nba_insights.ml import performance, projections

    form = pd.DataFrame(
        {"form_net": [1.0, -1.0], "form_drtg": [110.0, 112.0], "form_pace": [99.0, 100.0]},
        index=["NYK", "MIN"],
    )
    monkeypatch.setattr(shared, "snapshot_for_day", lambda day, client: form)
    monkeypatch.setattr(performance.PlayerPointsModel, "load", classmethod(lambda cls, path: "m"))
    calls = []

    def fake_rotation(season_games, team, opponent_form, home, model, *, top):
        calls.append((team, home, float(opponent_form["form_net"]), model, top))
        return [
            {
                "player_id": 1 if home else 2,
                "player": "Home Star" if home else "Away Star",
                "minutes_recent": 34.0,
                "projected_points": 25.0 if home else 18.0,
                "interval_80": [17.0, 33.0],
                "projected_line": {"PTS": 25.0, "REB": 6.0, "AST": 5.0, "STL": 1.0, "FG3M": 2.0},
                "last_10": 24.0,
            }
        ]

    monkeypatch.setattr(projections, "project_rotation", fake_rotation)

    class Client(FakeClient):
        def player_games(self, season=None):
            return pd.DataFrame()

    cache = Cache(tmp_path / "cache.sqlite3")
    client = Client(cache)
    # 00:30Z: both games tip at 01:00Z; GSW/MEM aren't in the team snapshot, so skipped
    now = pd.Timestamp("2026-11-20T00:30Z")
    assert tracker.log_projections(client, now=now) == 2
    # each side is projected against the *opponent's* form, top five
    assert calls == [("MIN", True, 1.0, "m", 5), ("NYK", False, -1.0, "m", 5)]
    log = cache.get(projections.projection_key(tracker.calendar_season()))
    assert log[["TEAM", "OPPONENT", "HOME", "PROJ_PTS"]].values.tolist() == [
        ["MIN", "NYK", True, 25.0],
        ["NYK", "MIN", False, 18.0],
    ]
    assert (log["LOGGED_AT"] == now).all() and (log["GAME_ID"] == "0022600271").all()

    # after tip-off nothing is upcoming: the pre-game rows stay as they were
    assert tracker.log_projections(client, now=pd.Timestamp("2026-11-20T01:30Z")) == 0
    assert cache.get(projections.projection_key(tracker.calendar_season())).equals(log)


def test_log_projections_rechecks_the_clock_before_writing(tmp_path, monkeypatch):
    # the run starts before the 01:00Z tip but finishes after it: nothing is
    # written as pre-game
    from nba_insights.api import shared
    from nba_insights.ml import performance, projections

    form = pd.DataFrame(
        {"form_net": [0.0, 0.0], "form_drtg": [110.0, 110.0], "form_pace": [99.0, 99.0]},
        index=["NYK", "MIN"],
    )
    monkeypatch.setattr(shared, "snapshot_for_day", lambda day, client: form)
    monkeypatch.setattr(performance.PlayerPointsModel, "load", classmethod(lambda cls, path: "m"))
    player = {
        "player_id": 1,
        "player": "P",
        "minutes_recent": 30.0,
        "projected_points": 20.0,
        "interval_80": None,
        "projected_line": {"PTS": 20.0},
        "last_10": 19.0,
    }
    monkeypatch.setattr(projections, "project_rotation", lambda *args, **kwargs: [player])
    clock = iter([pd.Timestamp("2026-11-20T00:59:58Z"), pd.Timestamp("2026-11-20T01:00:15Z")])
    real_now = pd.Timestamp.now
    monkeypatch.setattr(
        pd.Timestamp, "now", staticmethod(lambda tz=None: next(clock, real_now(tz)))
    )

    class Client(FakeClient):
        def player_games(self, season=None):
            return pd.DataFrame()

    cache = Cache(tmp_path / "cache.sqlite3")
    tracker.log_projections(Client(cache))
    stored = cache.get(projections.projection_key(tracker.calendar_season()))
    assert stored is None or stored.empty


def test_log_projections_without_a_points_model_logs_nothing(tmp_path, monkeypatch):
    from nba_insights.ml import performance

    def missing(cls, path):
        raise FileNotFoundError(path)

    monkeypatch.setattr(performance.PlayerPointsModel, "load", classmethod(missing))
    cache = Cache(tmp_path / "cache.sqlite3")
    assert tracker.log_projections(FakeClient(cache), now=pd.Timestamp("2026-11-20T00:30Z")) == 0


def test_is_fresh_requires_a_fetch_stamp():
    now = pd.Timestamp("2026-11-20T00:45Z")
    prices = decode_kalshi([kalshi_market("MEM", "0.66", "0.67")])
    assert not tracker.is_fresh(prices, now)
    assert tracker.is_fresh(prices.assign(FETCHED_AT=now - pd.Timedelta(minutes=9)), now)
    assert not tracker.is_fresh(prices.assign(FETCHED_AT=now - pd.Timedelta(minutes=11)), now)


def test_take_snapshot_uses_calendar_season_before_opening_night(tmp_path, fake_model, monkeypatch):
    # Oct 20: the new season hasn't tipped off, so current_season() is still
    # 2025-26 -- but opening-night prices belong to 2026-27
    from datetime import date

    from nba_insights import config

    monkeypatch.setattr(config, "_today", lambda: date(2026, 10, 20))
    config.set_season_started_check(lambda season: False)
    assert config.current_season() == "2025-26"

    cache = Cache(tmp_path / "cache.sqlite3")
    now = pd.Timestamp("2026-11-20T00:30Z")
    client = FakeClient(cache, fetched_at=now)
    tracker.take_snapshot(client, now=now)
    assert set(client.seasons) == {"2026-27"}
    assert len(tracker.load_snapshots(client, "2026-27")) == 2


def test_opening_closing_takes_whole_rows_not_last_non_null_values():
    # the closing snapshot has no bid (one-sided book): must stay NaN, not
    # borrow the earlier snapshot's bid
    snaps = pd.DataFrame(
        [
            snapshot_row("2026-11-19T12:00Z", 0.60, 0.70, 0.59, 0.61),
            snapshot_row("2026-11-20T00:50Z", 0.64, 0.70, float("nan"), 0.65),
        ]
    )
    line = opening_closing(snaps).iloc[0]
    assert math.isnan(line["HOME_BID"])


def test_opening_closing_reads_old_snapshots_without_injury_column():
    snaps = pd.DataFrame([snapshot_row("2026-11-19T12:00Z", 0.60, 0.70, 0.59, 0.61)])
    line = opening_closing(snaps.drop(columns="MODEL_HOME_PROB_INJ")).iloc[0]
    assert math.isnan(line["CLOSE_MODEL_INJ"])


def test_market_scorecard_injury_model_scores_only_covered_games():
    snaps = pd.DataFrame(
        [
            snapshot_row("2026-11-19T12:00Z", 0.60, 0.70, 0.59, 0.61),
            snapshot_row("2026-11-20T00:50Z", 0.64, 0.70, 0.63, 0.65, injured=0.80),
        ]
    )
    lines = opening_closing(snaps)
    games = schedule_games(make_schedule())
    card = market_scorecard(lines, games, model="MODEL_INJ").iloc[0]
    assert card["MODEL"] == "MODEL_INJ"
    assert card["MODEL_LOG_LOSS"] == pytest.approx(-math.log(0.80))
    # no injury-adjusted probability at the open: no CLV sample
    assert card["CLV_GAMES"] == 0

    uncovered = lines.assign(CLOSE_MODEL_INJ=float("nan"))
    assert market_scorecard(uncovered, games, model="MODEL_INJ").empty


def test_first_tip_today_uses_the_eastern_slate():
    games = schedule_games(make_schedule())
    # 19:30 ET on Nov 19 is 00:30Z on Nov 20: still the Nov 19 slate
    assert tracker.first_tip_today(games, pd.Timestamp("2026-11-20T00:30Z")) == pd.Timestamp(
        "2026-11-20T01:00Z"
    )
    assert tracker.first_tip_today(games, pd.Timestamp("2026-11-21T18:00Z")) is None


def test_load_drift_reads_the_report_and_tolerates_missing_or_bad_files(tmp_path):
    path = tmp_path / "drift.json"
    assert tracker.load_drift(path) is None  # missing
    path.write_text("{not json")
    assert tracker.load_drift(path) is None
    path.write_text("[1, 2]")
    assert tracker.load_drift(path) is None  # not a report
    path.write_text('{"drift": {"status": "ok"}}')
    assert tracker.load_drift(path) == {"drift": {"status": "ok"}}


def test_last_day_record_never_stops_the_note():
    from nba_insights.errors import UpstreamError

    class Offline:
        cache = None

        def schedule(self, season):
            raise UpstreamError("stats.nba.com timed out")

    snapshots = pd.DataFrame({"GAME_ID": ["g1"]})
    assert tracker.last_day_record(Offline(), snapshots) is None


def test_last_day_record_keeps_winners_when_the_points_feed_fails(monkeypatch):
    from nba_insights.errors import UpstreamError

    class Cache:
        def get(self, key):
            return pd.DataFrame({"GAME_ID": ["g1"]})  # a non-empty projection log

    class PlayersDown:
        cache = Cache()

        def schedule(self, season):
            return pd.DataFrame()

        def player_games(self, season):
            raise UpstreamError("player log timed out")

    day = {"date": "2026-12-20", "games": 1, "correct": 1}
    monkeypatch.setattr(tracker, "model_track_record", lambda snaps, sched: {"last_day": day})
    record = tracker.last_day_record(PlayersDown(), pd.DataFrame({"GAME_ID": ["g1"]}))
    assert record == {"wins": day, "points": None}


def test_report_gaps_warns_once_the_host_is_back(monkeypatch, caplog):
    run = {"start": "2026-12-10", "end": "2026-12-15", "game_days": 6, "games": 41}
    old = {"start": "2026-11-01", "end": "2026-11-02", "game_days": 2, "games": 14}
    monkeypatch.setattr(tracker, "load_snapshots", lambda client: pd.DataFrame())
    monkeypatch.setattr(tracker, "missed_days", lambda client, snaps: [old, run])
    with caplog.at_level("WARNING", logger="nba_insights.markets"):
        recent = tracker.report_gaps(object(), now=pd.Timestamp("2026-12-17T15:00Z"))
    assert recent == [run]  # the November gap is old news
    assert "Dec 10–15 (6 game days, 41 games)" in caplog.text
    assert "Nov" not in caplog.text


def test_note_scorers_only_before_tip_and_with_a_report():
    games = pd.DataFrame(
        {
            "GAME_DATE": ["2026-12-21"],
            "TIP_UTC": [pd.Timestamp("2026-12-22T00:00Z")],
            "AWAY": ["AAA"],
            "HOME": ["BBB"],
        }
    )
    after_tip = pd.Timestamp("2026-12-22T01:00Z")
    report_at = pd.Timestamp("2026-12-21 14:45")
    assert (
        tracker.note_scorers(object(), "2026-12-21", games, pd.DataFrame(), report_at, after_tip)
        == []
    )
    before = pd.Timestamp("2026-12-21T20:00Z")
    assert tracker.note_scorers(object(), "2026-12-21", games, pd.DataFrame(), None, before) == []


def test_note_scorers_skip_uncovered_games_and_failed_processing(monkeypatch):
    import nba_insights.injuries as injuries_module
    from nba_insights.ml import projections

    games = pd.DataFrame(
        {
            "GAME_DATE": ["2026-12-21", "2026-12-21"],
            "TIP_UTC": [pd.Timestamp("2026-12-22T00:00Z")] * 2,
            "AWAY": ["AAA", "CCC"],
            "HOME": ["BBB", "DDD"],
        }
    )
    report_at = pd.Timestamp("2026-12-21 14:45")
    report = pd.DataFrame(
        {
            "GAME_DATE": ["2026-12-21"] * 2,
            "REPORT_AT": [report_at] * 2,
            "AWAY": ["AAA"] * 2,
            "HOME": ["BBB"] * 2,
            "TEAM": ["AAA", "BBB"],
            "PLAYER": ["Star, A", ""],
            "STATUS": ["Out", "Available"],
        }
    )
    monkeypatch.setattr(injuries_module, "load_injury_log", lambda client: report)
    monkeypatch.setattr("nba_insights.ml.performance.PlayerPointsModel.load", lambda path: None)
    snapshot = pd.DataFrame(index=["AAA", "BBB", "CCC", "DDD"], data={"form_net": 0.0})
    monkeypatch.setattr("nba_insights.api.shared.snapshot_for_day", lambda day, client: snapshot)

    class Client:
        def player_games(self, season):
            return pd.DataFrame()

    monkeypatch.setattr(
        projections, "injury_adjusted_scorers", lambda *args, **kwargs: {"team": args[1]}
    )
    now = pd.Timestamp("2026-12-21T20:00Z")
    # the report names a player but processing failed (empty players): no projections
    assert tracker.note_scorers(Client(), "2026-12-21", games, pd.DataFrame(), report_at, now) == []
    players = pd.DataFrame({"TEAM": ["AAA"], "PLAYER_ID": [1], "WEIGHT": [1.0]})
    entries = tracker.note_scorers(Client(), "2026-12-21", games, players, report_at, now)
    assert [e.get("not_in_report", False) for e in entries] == [False, True]  # CCC @ DDD
    assert [side["team"] for side in entries[0]["sides"]] == ["AAA", "BBB"]
