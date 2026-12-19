"""Nightly pipeline orchestration: steps, cadence, alerts, and the run log."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pandas as pd
import pytest

from nba_insights import pipeline
from nba_insights.errors import UpstreamError
from nba_insights.pbp.backfill import backfill_season

NOW = datetime(2026, 11, 2, 6, 0, tzinfo=UTC)


@pytest.fixture
def stubbed(monkeypatch, tmp_path):
    calls: list[str] = []
    monkeypatch.setattr(pipeline, "warm", lambda client, top: calls.append("warm") or 0)
    monkeypatch.setattr(
        pipeline,
        "backfill_season",
        lambda client, season, *, since=None: calls.append("pbp") or 0,
    )
    monkeypatch.setattr(
        pipeline,
        "run_training",
        lambda client: calls.append("retrain") or {"outcome": {"log_loss": 0.59, "accuracy": 0.70}},
    )
    monkeypatch.setattr(
        pipeline,
        "load_manifest",
        lambda: {"runs": {"train": {"recorded_at": "2026-10-30T00:00:00+00:00"}}},
    )
    outcome = tmp_path / "outcome.joblib"
    outcome.write_text("model")
    metrics = tmp_path / "metrics.json"
    metrics.write_text(json.dumps({"outcome": {"log_loss": 0.59}}))
    monkeypatch.setattr(pipeline, "OUTCOME_PATH", outcome)
    monkeypatch.setattr(pipeline, "METRICS_PATH", metrics)
    monkeypatch.setattr(pipeline.GameOutcomeModel, "load", classmethod(lambda cls, path: "model"))
    verdict = {"status": "ok"}
    monkeypatch.setattr(
        pipeline,
        "drift_report",
        lambda client, model, reference, holdout_season=None: (
            calls.append("drift") or {"season": "2026-27", "drift": dict(verdict)}
        ),
    )
    return calls, verdict, tmp_path


def _run(tmp_path, **kwargs):
    return pipeline.run_pipeline(object(), now=NOW, drift_path=tmp_path / "drift.json", **kwargs)


def test_nightly_run_warms_skips_recent_retrain_and_writes_drift(stubbed):
    calls, _, tmp_path = stubbed
    run = _run(tmp_path)
    assert calls == ["warm", "drift"]  # trained 3 days ago: retrain skipped, no pbp
    assert [(s.name, s.status) for s in run.steps] == [
        ("warm", "ok"),
        ("retrain", "skipped"),
        ("drift", "ok"),
    ]
    assert run.alerts == []
    report = json.loads((tmp_path / "drift.json").read_text())
    assert report["generated_at"] == NOW.isoformat(timespec="seconds")


def test_drift_step_passes_the_recorded_holdout_season(stubbed, monkeypatch):
    _, _, tmp_path = stubbed
    (tmp_path / "metrics.json").write_text(
        json.dumps({"holdout_season": "2026-27", "outcome": {"log_loss": 0.63}})
    )
    seen: dict = {}

    def report(client, model, reference, holdout_season=None):
        seen.update(reference=reference, holdout_season=holdout_season)
        return {"season": "2026-27", "drift": {"status": "ok"}}

    monkeypatch.setattr(pipeline, "drift_report", report)
    _run(tmp_path)
    assert seen == {"reference": {"log_loss": 0.63}, "holdout_season": "2026-27"}


def test_retrain_runs_when_due_and_pbp_when_asked(stubbed):
    calls, _, tmp_path = stubbed
    run = _run(tmp_path, pbp=True, retrain_days=2)
    assert calls == ["warm", "pbp", "retrain", "drift"]
    retrain = next(s for s in run.steps if s.name == "retrain")
    assert retrain.status == "ok" and "0.590" in retrain.detail
    pbp = next(s for s in run.steps if s.name == "pbp")
    assert pbp.detail == "0 failed games (last 14 days)"


@pytest.mark.parametrize(
    ("game_date", "expected_status", "expected_calls"),
    [
        ("2026-10-18", "ok", []),
        ("2026-10-20", "degraded", ["001", "001"]),
    ],
)
def test_pbp_window_skips_old_failures_but_reports_recent_ones(
    stubbed, monkeypatch, game_date, expected_status, expected_calls
):
    _, _, tmp_path = stubbed

    class Client:
        def __init__(self):
            self.calls = []

        def team_games(self, season):
            return pd.DataFrame({"GAME_ID": ["001"], "GAME_DATE": [game_date]})

        def play_by_play(self, game_id):
            self.calls.append(game_id)
            raise UpstreamError("unavailable")

        def game_rotation(self, game_id):
            self.calls.append(game_id)
            raise UpstreamError("unavailable")

    client = Client()
    monkeypatch.setattr(pipeline, "backfill_season", backfill_season)
    run = _run(tmp_path, pbp=True, pbp_client=client)

    pbp = next(step for step in run.steps if step.name == "pbp")
    assert pbp.status == expected_status
    assert pbp.detail.endswith("failed games (last 14 days)")
    assert client.calls == expected_calls


def test_failed_steps_and_drift_raise_alerts_without_stopping_the_run(stubbed, monkeypatch):
    calls, verdict, tmp_path = stubbed

    def down(client, top):
        raise UpstreamError("stats.nba.com down")

    monkeypatch.setattr(pipeline, "warm", down)
    verdict.update(status="drift", recent_log_loss=0.71, threshold=0.65)
    run = _run(tmp_path)
    assert [(s.name, s.status) for s in run.steps][0] == ("warm", "failed")
    assert "drift" in calls  # later steps still ran
    assert len(run.alerts) == 2
    assert "warm failed (upstream_unavailable" in run.alerts[0]
    assert "recent log loss 0.710 > threshold 0.650" in run.alerts[1]


def test_defects_propagate_instead_of_being_recorded(stubbed, monkeypatch):
    _, _, tmp_path = stubbed
    monkeypatch.setattr(pipeline, "warm", lambda client, top: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        _run(tmp_path)


def test_retrain_due_rules():
    assert pipeline.retrain_due(None, NOW, 7)
    recent = {"runs": {"train": {"recorded_at": "2026-10-30T00:00:00+00:00"}}}
    assert not pipeline.retrain_due(recent, NOW, 7)
    assert pipeline.retrain_due(recent, NOW, 0)


def test_run_log_appends_and_webhook_posts(stubbed, monkeypatch):
    _, _, tmp_path = stubbed
    run = _run(tmp_path)
    log = tmp_path / "pipeline.jsonl"
    pipeline.append_run_log(run, log)
    pipeline.append_run_log(run, log)
    lines = log.read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["steps"][0]["name"] == "warm"

    posted = []

    class Response:
        def raise_for_status(self):
            pass

    import requests

    monkeypatch.setattr(
        requests, "post", lambda url, json, timeout: posted.append(json) or Response()
    )
    assert not pipeline.send_alert(run, webhook="https://hooks.example/x")  # no alerts
    run.alerts.append("drift")
    assert pipeline.send_alert(run, webhook="https://hooks.example/x")
    assert posted == [{"text": "POSSESSION LAB pipeline: drift"}]
    monkeypatch.delenv(pipeline.WEBHOOK_ENV, raising=False)
    assert not pipeline.send_alert(run)  # no webhook configured


def test_a_degraded_streak_alerts_but_one_bad_night_does_not():
    def run_with(status):
        run = pipeline.Run(started_at="x")
        run.steps.append(pipeline.Step("warm", status, "5 failed fetches"))
        return run

    degraded = {"steps": [{"name": "warm", "status": "degraded"}]}
    healthy = {"steps": [{"name": "warm", "status": "ok"}]}

    one_night = run_with("degraded")
    pipeline.add_persistence_alerts(one_night, [healthy, healthy])
    assert one_night.alerts == []

    streak = run_with("degraded")
    pipeline.add_persistence_alerts(streak, [degraded, degraded])
    assert streak.alerts == ["warm degraded or failed 3 runs in a row (5 failed fetches)"]

    new_install = run_with("degraded")
    pipeline.add_persistence_alerts(new_install, [degraded])  # not enough history yet
    assert new_install.alerts == []


def test_recent_runs_skips_unreadable_lines(tmp_path):
    log = tmp_path / "pipeline.jsonl"
    log.write_text('{"steps": []}\nnot json\n{"steps": [1]}\n')
    assert pipeline.recent_runs(log, n=3) == [{"steps": []}, {"steps": [1]}]
    assert pipeline.recent_runs(tmp_path / "missing.jsonl") == []


def test_backup_step_runs_when_a_destination_is_given(stubbed, monkeypatch):
    calls, _, tmp_path = stubbed
    monkeypatch.setattr(
        pipeline, "backup", lambda dest: calls.append("backup") or {"path": str(dest), "files": {}}
    )
    run = _run(tmp_path, backup_dest=tmp_path / "backups")
    assert calls[-1] == "backup"
    assert run.steps[-1].name == "backup" and run.steps[-1].status == "ok"


def test_a_catch_up_run_after_missed_nights_alerts_the_gap():
    previous = {"started_at": "2026-12-08T11:04:00+00:00", "steps": []}

    on_time = pipeline.Run(started_at="2026-12-09T11:02:00+00:00")
    pipeline.add_gap_alert(on_time, [previous])
    assert on_time.alerts == []

    catch_up = pipeline.Run(started_at="2026-12-16T23:38:00+00:00")
    pipeline.add_gap_alert(catch_up, [previous])
    assert catch_up.alerts == [
        "no pipeline run for 8.5 days (previous run 2026-12-08); was the host off?"
    ]

    first_ever = pipeline.Run(started_at="2026-12-16T23:38:00+00:00")
    pipeline.add_gap_alert(first_ever, [])
    pipeline.add_gap_alert(first_ever, [{"steps": []}])  # old log line without a timestamp
    assert first_ever.alerts == []


def test_a_naive_timestamp_in_the_log_is_read_as_utc():
    naive = {"started_at": "2026-12-08T11:04:00", "steps": []}
    run = pipeline.Run(started_at="2026-12-16T23:38:00+00:00")
    pipeline.add_gap_alert(run, [naive])  # must not raise on aware - naive
    assert run.alerts and run.alerts[0].startswith("no pipeline run for 8.5 days")
