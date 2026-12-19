"""Live calibration and the drift verdict."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from nba_insights.ml.drift import live_calibration


def _season(n: int, p_true: np.ndarray | float, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    p = np.broadcast_to(p_true, n)
    return pd.DataFrame(
        {
            "GAME_DATE": pd.date_range("2026-10-20", periods=n, freq="6h"),
            "home_win": (rng.random(n) < p).astype(int),
        }
    )


def test_calibrated_predictions_are_ok_and_summarized():
    rng = np.random.default_rng(1)
    p = rng.uniform(0.2, 0.8, 400)
    games = _season(400, p, seed=2)
    reference = {"log_loss": 0.65}
    report = live_calibration(games, pd.Series(p), reference, recent_days=60)
    assert report["season_to_date"]["n_games"] == 400
    assert report["drift"]["status"] == "ok"
    assert report["weekly"] and sum(w["n_games"] for w in report["weekly"]) == 400
    assert sum(b["count"] for b in report["calibration"]) == 400
    for row in report["calibration"]:  # calibrated: observed tracks forecast
        if row["count"] >= 60:
            assert row["observed_rate"] == pytest.approx(row["mean_probability"], abs=0.12)


def test_confidently_wrong_predictions_are_drift():
    games = _season(300, 0.5, seed=3)
    # always 85% on the home team when outcomes are coin flips
    report = live_calibration(games, pd.Series(np.full(300, 0.85)), {"log_loss": 0.59})
    verdict = report["drift"]
    assert verdict["status"] == "drift"
    assert verdict["recent_log_loss"] > verdict["threshold"] > 0.59


def test_small_samples_and_missing_reference_are_not_judged():
    few = _season(40, 0.6)
    report = live_calibration(few, pd.Series(np.full(40, 0.6)), {"log_loss": 0.6})
    assert report["drift"] == {
        "status": "insufficient_games",
        "rule": report["drift"]["rule"],
        "games": 40,
        "needed": 100,
    }
    assert live_calibration(few, pd.Series(np.full(40, 0.6)), None)["drift"]["status"] == (
        "no_reference"
    )


def test_recent_window_only_counts_the_last_days():
    games = _season(400, 0.6)  # 100 days of games at 4 per day
    report = live_calibration(
        games, pd.Series(np.full(400, 0.6)), {"log_loss": 0.67}, recent_days=10
    )
    assert report["recent"]["n_games"] == 40
    assert report["as_of"] == games["GAME_DATE"].max().date().isoformat()


def test_a_holdout_from_the_same_season_is_replaced_by_earlier_games():
    # Like 2026-27 in December: informative early on, no skill for the last
    # 28 days. Retraining makes this season the holdout, so the recorded
    # reference is the season-to-date log loss, recent window included, and
    # the old check stays "ok". Judged against the earlier games it is drift.
    rng = np.random.default_rng(21)
    n = 260  # 65 days at 4 per day; the last 112 games are the recent window
    truth = rng.uniform(0.2, 0.8, n)
    games = pd.DataFrame(
        {
            "GAME_DATE": pd.date_range("2026-10-20", periods=n, freq="6h"),
            "home_win": (rng.random(n) < truth).astype(int),
        }
    )
    p = truth.copy()
    p[-112:] = rng.permutation(truth[-112:])  # same spread, no information
    y = games["home_win"].to_numpy()
    season_log_loss = float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))
    overlapping = {"log_loss": season_log_loss}

    blind = live_calibration(games, pd.Series(p), overlapping)
    assert blind["drift"]["status"] == "ok"

    report = live_calibration(games, pd.Series(p), overlapping, reference_overlaps=True)
    assert report["reference"]["source"] == "season_before_recent_window"
    assert report["reference"]["n_games"] == n - report["recent"]["n_games"] == 148
    assert report["holdout_reference"] == overlapping
    assert report["drift"]["status"] == "drift"
    assert report["drift"]["holdout_log_loss"] == pytest.approx(report["reference"]["log_loss"])


def test_too_few_games_before_the_window_is_not_judged():
    games = _season(140, 0.6)  # 35 days: only 28 games precede a 28-day window
    report = live_calibration(
        games, pd.Series(np.full(140, 0.6)), {"log_loss": 0.6}, reference_overlaps=True
    )
    assert report["drift"]["status"] == "insufficient_reference"
    assert report["drift"]["games"] == 28


def test_a_same_season_reference_counts_its_own_uncertainty():
    # Codex's example: constant 0.6 predictions, 70/100 wins earlier and
    # 120/200 recently. The rise (0.0405) beats 2 SE of the recent window
    # alone (0.0282) but not 2 SE of the difference (0.0469).
    earlier = pd.DataFrame(
        {
            "GAME_DATE": pd.date_range("2026-10-01", periods=100, freq="6h"),
            "home_win": [1] * 70 + [0] * 30,
        }
    )
    recent = pd.DataFrame(
        {
            "GAME_DATE": pd.date_range("2026-11-20", periods=200, freq="3h"),
            "home_win": [1] * 120 + [0] * 80,
        }
    )
    games = pd.concat([earlier, recent], ignore_index=True)
    report = live_calibration(
        games, pd.Series(np.full(300, 0.6)), {"log_loss": 0.6}, reference_overlaps=True
    )
    assert report["recent"]["n_games"] == 200 and report["reference"]["n_games"] == 100
    rise = report["recent"]["log_loss"] - report["reference"]["log_loss"]
    assert rise == pytest.approx(0.0405, abs=1e-3)
    assert rise > 2 * report["recent"]["log_loss_se"]
    assert report["drift"]["status"] == "ok"
