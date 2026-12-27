"""The running API picks up a retrain and a pipeline run without a restart."""

from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

from nba_insights.api import app, deps, shared
from nba_insights.errors import ArtifactUnavailableError
from nba_insights.ml import WinCurve
from nba_insights.ml.artifacts import replacing


def save_curve(path, slope):
    curve = WinCurve()
    curve.slope = slope
    curve.save(path)


def test_a_retrained_model_is_served_without_a_restart(tmp_path):
    path = tmp_path / "win_curve.joblib"
    curve = deps._trained(path, WinCurve.load)
    with pytest.raises(ArtifactUnavailableError):
        curve.get()
    save_curve(path, 0.02)  # the first training after startup counts too
    first = curve.get()
    assert first.slope == 0.02
    assert curve.get() is first  # unchanged file: same object, no reload
    save_curve(path, 0.03)
    assert curve.get().slope == 0.03


def test_a_bad_or_missing_file_keeps_the_previous_model(tmp_path, caplog):
    path = tmp_path / "win_curve.joblib"
    curve = deps._trained(path, WinCurve.load)
    save_curve(path, 0.02)
    good = curve.get()
    path.write_bytes(b"not a model")
    assert curve.get() is good and curve.get() is good
    assert caplog.text.count("reload failed") == 1  # tried once, not per request
    path.unlink()
    assert curve.get() is good
    save_curve(path, 0.04)
    assert curve.get().slope == 0.04


def test_metrics_reload_and_default_to_empty(tmp_path):
    path = tmp_path / "metrics.json"
    metrics = deps._json_file(path)
    assert deps._or_empty(metrics) == {}
    path.write_text(json.dumps({"n": 1}))
    assert deps._or_empty(metrics) == {"n": 1}
    with replacing(path) as partial:
        partial.write_text(json.dumps({"n": 2}))
    assert deps._or_empty(metrics) == {"n": 2}


def test_a_failed_write_leaves_the_old_file_and_no_leftovers(tmp_path):
    path = tmp_path / "metrics.json"
    path.write_text("old")
    with pytest.raises(RuntimeError), replacing(path) as partial:
        partial.write_text("half")
        raise RuntimeError("disk full")
    assert path.read_text() == "old"
    assert os.listdir(tmp_path) == ["metrics.json"]


def test_a_pipeline_run_starts_a_new_generation_of_day_results(tmp_path, monkeypatch):
    log = tmp_path / "pipeline.jsonl"
    log.write_text("{}\n")
    monkeypatch.setattr(shared, "_RUN_LOG_PATH", log)
    data, finish_run_during_compute = ["old"], [True]

    @shared.day_memo(maxsize=4)
    def forecast(day):
        value = data[0]
        if finish_run_during_compute:
            finish_run_during_compute.clear()
            data[0] = "new"
            with log.open("a") as handle:
                handle.write("{}\n")
        return value

    assert forecast("d") == "old"  # started before the run finished
    assert forecast("d") == "new"  # and is not kept for after it
    data[0] = "unread"
    assert forecast("d") == "new"  # no newer run: reused


def test_serving_an_older_model_is_disclosed(tmp_path, monkeypatch):
    path = tmp_path / "win_curve.joblib"
    curve = deps._trained(path, WinCurve.load)
    monkeypatch.setattr(deps, "_win_curve", curve)
    client = TestClient(app)
    save_curve(path, 0.02)
    curve.get()
    assert client.get("/readyz").json()["models_behind"] == []
    path.write_bytes(b"not a model")
    assert client.get("/readyz").json()["models_behind"] == ["lineup"]
    status = client.get("/methodology").json()["registry"]["lineup"]["status"]
    assert status.startswith("previous model in use")
    save_curve(path, 0.03)
    assert client.get("/readyz").json()["models_behind"] == []
