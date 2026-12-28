"""Game outcome model: P(home team wins) from pre-game form differentials.

Logistic regression on home-minus-away rolling-form features; the intercept
absorbs home-court advantage. Evaluated against the "home team always wins"
baseline, which historically sits around 54-58%.
"""

from __future__ import annotations

from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, log_loss
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import StandardScaler

from nba_insights.ml.artifacts import replacing
from nba_insights.ml.features import OUTCOME_FEATURES


class GameOutcomeModel:
    def __init__(self, pipeline: Pipeline | None = None, C: float = 0.25):
        # Regularization matters: the form features are deliberately
        # collinear (net rating, ratings, four factors). C is tuned by
        # ml.train on a dev season carved from the training years — never
        # on the reported holdout.
        self.pipeline = pipeline or make_pipeline(StandardScaler(), LogisticRegression(C=C))

    def fit(self, matchups: pd.DataFrame) -> GameOutcomeModel:
        """*matchups* is the output of features.game_matchup_frame."""
        self.pipeline.fit(matchups[OUTCOME_FEATURES], matchups["home_win"])
        return self

    def predict_proba(self, features: pd.DataFrame) -> pd.Series:
        """P(home win) per row of outcome features."""
        proba = self.pipeline.predict_proba(features[OUTCOME_FEATURES])[:, 1]
        return pd.Series(proba, index=features.index, name="home_win_prob")

    def explain(self, features: pd.DataFrame) -> list[dict]:
        """Per-feature log-odds contributions for one matchup.

        Contributions are local to the fitted logistic pipeline: inputs are
        standardized by the pipeline and multiplied by the fitted coefficient.
        They explain this model's number, not a causal basketball effect.
        """
        if len(features) != 1:
            raise ValueError("explain expects exactly one matchup row")
        transformer = self.pipeline[:-1]
        estimator = self.pipeline.steps[-1][1]
        if not hasattr(estimator, "coef_") or not hasattr(estimator, "intercept_"):
            raise TypeError("outcome estimator does not expose linear coefficients")
        transformed = np.asarray(transformer.transform(features[OUTCOME_FEATURES]))[0]
        coefficients = np.asarray(estimator.coef_)[0]
        rows = []
        for feature, raw, standardized, coefficient in zip(
            OUTCOME_FEATURES,
            features.iloc[0][OUTCOME_FEATURES],
            transformed,
            coefficients,
            strict=True,
        ):
            contribution = float(standardized * coefficient)
            rows.append(
                {
                    "feature": feature,
                    "raw_difference": float(raw),
                    "standardized_value": float(standardized),
                    "log_odds_contribution": contribution,
                    "odds_multiplier": float(np.exp(contribution)),
                }
            )
        rows.append(
            {
                "feature": "model_intercept",
                "raw_difference": None,
                "standardized_value": None,
                "log_odds_contribution": float(estimator.intercept_[0]),
                "odds_multiplier": float(np.exp(estimator.intercept_[0])),
            }
        )
        # Largest first. Magnitudes equal to 12 significant digits count as
        # ties and keep OUTCOME_FEATURES order (sorted is stable), so the
        # order shown never hinges on floating-point noise between library
        # versions.
        return sorted(rows, key=_contribution_rank, reverse=True)

    def evaluate(self, matchups: pd.DataFrame) -> dict:
        y = matchups["home_win"]
        p = self.predict_proba(matchups)
        home_rate = y.mean()
        return {
            "n_games": len(matchups),
            "accuracy": accuracy_score(y, p >= 0.5),
            "log_loss": log_loss(y, p),
            "baseline_accuracy": max(home_rate, 1 - home_rate),
            "baseline_log_loss": log_loss(y, [home_rate] * len(y)),
        }

    def save(self, path: str | Path) -> None:
        with replacing(path) as partial:
            joblib.dump(self.pipeline, partial)

    @classmethod
    def load(cls, path: str | Path) -> GameOutcomeModel:
        return cls(pipeline=joblib.load(path))


def _contribution_rank(row: dict) -> float:
    return float(f"{abs(row['log_odds_contribution']):.12g}")


# Plain-language groups for the Tonight cards: correlated form features are
# summed (their separate coefficients offset each other), and the intercept
# (the log-odds of an average matchup) is the model's home-court edge.
WHY_GROUPS = {
    "model_intercept": ("home", "Home court"),
    "elo_diff": ("strength", "Strength"),
    "rest_diff": ("rest", "Rest"),
    "b2b_diff": ("rest", "Rest"),
    "three_in_four_diff": ("rest", "Rest"),
    "missing_min_diff": ("rest", "Rest"),
}
WHY_MIN_POINTS = 1.0  # chips smaller than this many percentage points are left out


def why_chips(contributions: list[dict], home: str, away: str) -> list[dict]:
    """Group :meth:`GameOutcomeModel.explain` rows into percentage-point chips.

    Each group's share of the win chance's distance from 50% is its share of
    the log-odds (integrated gradients from an even game), so the chips of a
    game, small ones included, add up exactly to ``p - 0.5``. ``points`` is
    positive when the group favors the home team; ``favors`` names that team.
    Largest first; groups under :data:`WHY_MIN_POINTS` are dropped.
    """
    totals: dict[str, float] = {}
    labels: dict[str, str] = {}
    for row in contributions:
        key, label = WHY_GROUPS.get(row["feature"], ("form", "Form"))
        totals[key] = totals.get(key, 0.0) + float(row["log_odds_contribution"])
        labels[key] = label
    logit = sum(totals.values())
    shift = 1 / (1 + np.exp(-logit)) - 0.5
    # an even game: the sigmoid's slope at 0 is the limit of shift / logit
    scale = shift / logit if abs(logit) > 1e-9 else 0.25
    points = {key: round(100 * value * scale, 1) for key, value in totals.items()}
    shown = sorted(
        (key for key in points if abs(points[key]) >= WHY_MIN_POINTS),
        key=lambda key: abs(points[key]),
        reverse=True,
    )
    return [
        {
            "key": key,
            "label": labels[key],
            "points": points[key],
            "favors": home if totals[key] > 0 else away,
        }
        for key in shown
    ]
