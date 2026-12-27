"""Public response contracts for the POSSESSION LAB API.

Every model forbids undeclared fields, so a route that starts returning a new
key fails its tests instead of silently drifting from the documented schema.
Tabular payloads built from pandas frames stay as ``Records``: their columns
follow stats.nba.com names and vary with upstream availability, so the schema
documents them as row objects rather than pinning every column.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

Record = dict[str, Any]
Records = list[Record]


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorResponse(Schema):
    reason: str | None = Field(
        default=None,
        description=(
            "Stable failure category: upstream_unavailable, data_unavailable, "
            "artifact_unavailable, provider_failed, or internal_error."
        ),
    )
    detail: str | Records = Field(
        description=(
            "Human-readable reason the request failed; request validation errors "
            "carry FastAPI's list of field errors instead."
        )
    )


def errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    """OpenAPI ``responses`` entries for the HTTPException codes a route raises."""
    descriptions = {
        401: "A valid API key is required for remote access",
        403: "Remote access to this endpoint is disabled",
        500: "Unexpected server error (reason internal_error); details are logged, not returned",
        404: "The requested player, team, game, or record does not exist",
        422: "The request parameters are invalid for this route",
        429: "The request budget for this client is exhausted",
        502: "An upstream provider failed while answering",
        503: "A required model artifact or upstream dataset is unavailable",
    }
    return {code: {"model": ErrorResponse, "description": descriptions[code]} for code in codes}


# --- system -----------------------------------------------------------------


class ModelAvailability(Schema):
    outcome: bool
    points: bool
    lineup: bool


class Health(Schema):
    status: str


class Readiness(Schema):
    status: str
    pwa_shell: bool
    optional_models: ModelAvailability
    models_behind: list[str] = Field(
        description="Models serving an older copy because the latest file is missing or unreadable."
    )
    failures: dict[str, int] = Field(
        description="Failures by reason code since this process started."
    )
    data_freshness: Record = Field(
        description=(
            "When the nightly pipeline last finished (hours_since_pipeline) and whether "
            "that is stale (over 36 hours); readiness itself does not fail on staleness."
        )
    )


class Degradation(Schema):
    section: str = Field(description="The part of the response served without data.")
    reason: str = Field(
        description="upstream_unavailable, data_unavailable, or artifact_unavailable"
    )


Degraded = Annotated[
    list[Degradation],
    Field(description="Optional sections this response had to omit, with reason codes."),
]


class Capabilities(Schema):
    ask_ai: bool
    private_salary: str
    models: ModelAvailability


class Meta(Schema):
    current_season: str
    seasons: list[str]
    prediction_seasons: list[str]
    default_prediction_season: str = Field(
        description="Where game predictions open: current season, or next once it's over."
    )
    capabilities: Capabilities


# --- league -----------------------------------------------------------------


class SlateGame(Schema):
    home: str
    away: str
    tipoff: str
    home_win_prob: float


class TrackRecordSummary(Schema):
    games: int
    correct: int
    accuracy: float | None
    log_loss: float | None
    brier: float | None


class TrackRecordGame(Schema):
    game_id: str
    away: str
    home: str
    tipoff: str
    home_win_prob: float = Field(description="Last full-strength prediction logged before tip-off.")
    away_score: int | None
    home_score: int | None
    home_win: bool
    correct: bool
    logged_at: str


class TrackRecordPick(Schema):
    game_id: str
    home_win_prob: float
    correct: bool


class TrackRecordDay(TrackRecordSummary):
    date: str
    results: list[TrackRecordGame]


class TrackRecordRecent(TrackRecordSummary):
    days: int


class MissedGameDays(Schema):
    start: str
    end: str
    game_days: int
    games: int
    label: str = Field(description="e.g. 'Dec 10–15 (6 game days, 41 games)'.")


class TrackRecord(Schema):
    season: str
    since: str | None = Field(description="Date of the first scored game.")
    last_day: TrackRecordDay | None
    recent: TrackRecordRecent
    season_to_date: TrackRecordSummary
    logged_too_early: int = Field(
        description="Finished games left out: last prediction logged too long before tip-off."
    )
    last_logged_at: str | None = Field(description="Newest logged prediction for any game.")
    missed_days: list[MissedGameDays] = Field(
        default_factory=list,
        description="Runs of game days with no logged picks (the tracker wasn't running).",
    )
    games: list[TrackRecordPick] | None = Field(
        default=None, description="Every scored game's pick, with include_games=true."
    )
    results_pending: int = Field(
        description="Recent games past their expected end with no final score in the schedule."
    )
    schedule_as_of: str | None = Field(description="When the schedule (results) was fetched.")
    current_season: bool
    max_lead_hours: float
    note: str


class PointsRecordSummary(Schema):
    players: int
    mae: float | None = Field(description="Mean absolute error of the projection, points.")
    baseline_mae: float | None = Field(description="The same for the 10-game average.")
    bias: float | None = Field(description="Mean projection minus actual (positive: too high).")
    within_80: float | None = Field(description="Share of results inside the 80% range.")


class PointsRecordPlayer(Schema):
    player_id: int
    player: str
    team: str
    opponent: str
    projected_points: float
    interval_80: list[float] | None
    points: int
    last_10: float | None


class PointsRecordDay(PointsRecordSummary):
    date: str
    results: list[PointsRecordPlayer] = Field(description="Worst miss first.")


class PointsRecordRecent(PointsRecordSummary):
    days: int


class PointsRecord(Schema):
    season: str
    since: str | None
    last_day: PointsRecordDay | None
    recent: PointsRecordRecent
    season_to_date: PointsRecordSummary
    did_not_play: int = Field(description="Projected rotation players who didn't play.")
    results_pending: int = Field(description="Final games not yet in the player game log.")
    last_logged_at: str | None = Field(description="Newest logged projection for any game.")
    current_season: bool
    data_as_of: str | None = Field(description="When the player game log was fetched.")
    stale: bool
    note: str


class WhyChip(Schema):
    key: str = Field(description="home, form, strength or rest.")
    label: str
    points: float = Field(
        description="Percentage points of the home win chance from this group "
        "(positive favors home); a game's chips, small ones included, sum to p - 50."
    )
    favors: str


class TonightGame(SlateGame):
    home_rest_days: float | None
    away_rest_days: float | None
    home_b2b: bool
    away_b2b: bool
    why: list[WhyChip] = Field(
        default_factory=list,
        description="Why the model leans the way it does, largest first; chips under 1 point "
        "left out.",
    )


class Tonight(Schema):
    season: str
    game_day: str | None = Field(description="US Eastern date of the slate's first game.")
    games: list[TonightGame]
    data_as_of: str | None = Field(description="Oldest fetch among the team log and schedule.")
    stale: bool
    degraded: Degraded


class LeaguePulse(Schema):
    season: str
    minimum_games: int
    leaders: dict[str, Records] = Field(description="Top five per stat label.")
    team_form: Records
    next_slate: list[SlateGame]
    degraded: Degraded


class SchemaAudit(Schema):
    available: list[str]
    missing: list[str]


class TrackingSource(Schema):
    status: str = Field(description="available, empty, or unavailable")
    endpoint: str
    provider: str
    fetched_at: str | None = None
    age_seconds: float | None = None
    stale: bool | None = None
    upstream_rows: int | None = None
    schema_audit: SchemaAudit | None = None
    reason: str | None = Field(default=None, description="Failure category when unavailable.")
    detail: str | None = Field(default=None, description="Human-readable note when unavailable.")


class Tracking(Schema):
    season: str
    category: str
    label: str
    scope: str
    definitions: dict[str, str]
    percentage_metrics: list[str]
    available_metrics: list[str] | None = None
    missing_metrics: list[str] | None = None
    games_column: str | None = None
    minimum_games: int
    source: TrackingSource
    count: int
    records: Records
    share_url: str | None = None


class LeagueExplore(Schema):
    season: str
    rate: str
    count: int
    players: Records


# --- teams ------------------------------------------------------------------


class WinLoss(Schema):
    wins: int
    losses: int


class TeamFinances(Schema):
    local_only: bool
    access: str
    seasons: list[str]
    payroll: float
    contracts: Records


class TeamProfile(Schema):
    team: str
    season: str
    record: WinLoss
    scouting_take: str
    form: Record
    roster: Records
    four_factors: Record
    factor_labels: dict[str, str]
    league_form: Records
    recent_games: Records
    standings: Records
    lineups: Records
    on_off: Records
    finances: TeamFinances | None = Field(
        description="Contract book; present only for local or API-key requests."
    )
    degraded: Degraded


class Driver(Schema):
    feature: str
    raw_difference: float | None
    standardized_value: float | None
    log_odds_contribution: float
    odds_multiplier: float
    label: str
    favors: str = Field(description="Team tricode the feature favors, or neutral.")


class TeamComparison(Schema):
    home: str
    away: str
    season: str
    basis_season: str
    projection_mode: str
    home_win_prob: float
    sample: Record
    metrics: Records
    teams: dict[str, Record]
    head_to_head: Record
    drivers: list[Driver]
    limitations: list[str]
    share_url: str
    export_filename: str
    degraded: Degraded


# --- predictions --------------------------------------------------------------


class GamePrediction(Schema):
    home: str
    away: str
    season: str
    basis_season: str
    projection_mode: str
    home_win_prob: float


class ScoreLine(Schema):
    home: int
    away: int


class SimulationSummary(Schema):
    home_win_prob: float
    median_margin: float
    margin_p10: float
    margin_p90: float
    median_total: float
    overtime_prob: float


class HistogramBin(Schema):
    mid: float
    count: int


class Simulation(Schema):
    home: str
    away: str
    season: str
    basis_season: str
    projection_mode: str
    n_sims: int
    median_score: ScoreLine
    summary: SimulationSummary
    outcome_model_home_win_prob: float
    margin_histogram: list[HistogramBin]
    total_histogram: list[HistogramBin]


class RosterInputs(Schema):
    metadata: Record
    teams: Records
    players: Records


class ScenarioStrength(Schema):
    before_net_adjustment: float
    after_net_adjustment: float
    causal_players: list[str]


class ScenarioOutcome(Schema):
    team: str
    before: dict[str, float]
    after: dict[str, float]
    change: dict[str, float]
    strength: ScenarioStrength


class RosterScenario(Schema):
    scenario_id: str
    version: str
    season: str
    basis_season: str
    n_sims: int
    baseline_immutable: bool
    paired_simulation_seed: int
    changes: Records
    salary_validation: Records
    outcomes: list[ScenarioOutcome]
    rosters: Records
    methodology: str
    salary_method: str


class PlayerSeasonProjections(Schema):
    season: str
    basis_season: str
    version: str
    assumptions: str
    intervals: str
    awards_method: str
    holdout: Record
    award_probability_totals: dict[str, float]
    count: int
    players: Records


class Favorite(Schema):
    team: str
    probability: float


class Favorites(Schema):
    championship: Favorite
    nba_cup: Favorite


class NbaCup(Schema):
    source_url: str
    rules_url: str
    source_date: str
    schedule_complete: bool
    groups: dict[str, Records]
    assumption: str


class SeasonForecast(Schema):
    season: str
    basis_season: str
    projection_mode: str
    roster_inputs: Record | None
    n_sims: int
    conferences: dict[str, Records]
    favorites: Favorites
    nba_cup: NbaCup
    methodology: str


class ProjectedScorer(Schema):
    player_id: int
    player: str
    minutes_recent: float = Field(description="Minutes per game over the team's last 5 games.")
    projected_points: float
    interval_80: list[float] | None = Field(description="Empirical 80% interval for points.")
    projected_line: dict[str, float]
    last_10: float


class TeamScorers(Schema):
    team: str
    opponent: str
    home: bool
    players: list[ProjectedScorer]


class MatchupScorers(Schema):
    home: TeamScorers
    away: TeamScorers
    note: str
    data_as_of: str | None = Field(
        description="When the older of the player-game and team-game logs was fetched."
    )
    stale: bool = Field(
        description="True when either log is past its refresh age (a failed refresh "
        "served the cached copy), so rotations or opponent form may be out of date."
    )


class PlayerPointsProjection(Schema):
    player: str
    opponent: str
    home: bool
    projected_points: float
    interval_80: list[float] | None = Field(description="Empirical 80% interval for points.")
    projected_line: dict[str, float] = Field(
        description="Projected PTS, REB, AST, STL, and FG3M (stats the model was fitted for)."
    )
    recent_averages: dict[str, float] = Field(
        description="10-game averages per stat, including BLK, which has no model."
    )
    last_5: float
    last_10: float
    games_in_sample: int


class LineupPrediction(Schema):
    team: str
    players: list[str]
    estimated_net_rating: float
    minutes_together: float
    win_probability_vs_average: float
    source: str = Field(description="observed_blend or per_36_proxy")


# --- methodology --------------------------------------------------------------


class RegistryEntry(Schema):
    kind: str
    status: str
    version: str
    data_cutoff: Any
    metrics: Record
    awards_status: Any = None
    roster_overlay: dict[str, str] | None = None
    beats_baseline: bool | None = None


class Evaluation(Schema):
    protocol: str
    leakage: str
    decision_metrics: list[str]


class JourneyStage(Schema):
    stage: str
    accuracy: float


class Methodology(Schema):
    evaluation: Evaluation
    metrics: Record
    registry: dict[str, RegistryEntry]
    season_backtest: Record
    journey: list[JourneyStage]
    models: dict[str, str]
    rejected: list[str]


class ManifestVerification(Schema):
    status: str = Field(
        description=(
            "verified (every recorded artifact matches), drift (one is missing, "
            "changed, or unrecorded), empty, or manifest_missing"
        )
    )
    artifacts: dict[str, str] = Field(
        description="Per artifact: match, mismatch, missing, or not_recorded."
    )


class ManifestSummary(Schema):
    status: str = Field(description="available or missing")
    updated_at: str | None
    verification: str


class ManifestReport(Schema):
    status: str = Field(description="available or missing")
    path: str
    verification: ManifestVerification
    manifest: Record | None = Field(
        description=(
            "models/manifest.json: per producing run, the command, configuration, code "
            "revision, data cutoffs, feature schema, source snapshot fingerprints, "
            "artifact hashes, and metrics with baselines."
        )
    )


class DriftReport(Schema):
    status: str = Field(description="available, or missing until the pipeline has run")
    season: str | None = None
    as_of: str | None = None
    generated_at: str | None = None
    season_to_date: Record | None = None
    recent: Record | None = None
    weekly: Records | None = None
    calibration: Records | None = None
    reference: Record | None = Field(
        default=None,
        description=(
            "Metrics the recent window is judged against: the recorded holdout, or, when"
            " that holdout is this same season (source season_before_recent_window), this"
            " season's games before the window."
        ),
    )
    holdout_reference: Record | None = Field(
        default=None,
        description="The recorded holdout metrics when they were replaced as the reference.",
    )
    drift: Record | None = Field(
        default=None,
        description=(
            "ok, drift, insufficient_games, insufficient_reference, no_reference, or"
            " no_games, with the rule."
        ),
    )


class Registry(Schema):
    models: dict[str, RegistryEntry]
    season_backtest: Record
    manifest: ManifestSummary


# --- players ----------------------------------------------------------------


class PlayerSummary(Schema):
    id: int
    full_name: str
    is_active: bool


class Percentiles(Schema):
    player: str
    season: str
    percentiles: dict[str, float]


class PlayerInsights(Schema):
    player: str
    season: str
    ratings: Record
    league_percentiles: dict[str, float]
    position_group: str | None
    position_percentiles: dict[str, float]
    scouting_take: str
    draft: str | None = Field(description='Draft line such as "#41 overall, 2014 (DEN)".')
    degraded: Degraded


class PlayerShots(Schema):
    player: str
    season: str
    season_type: str
    attempts: Records
    zones: Records
    hexes: Records
    breakdown: Records
    quality: Record


class PlayerSplits(Schema):
    player: str
    season: str
    splits: dict[str, Records]


class PlayerOnOff(Schema):
    player: str
    season: str
    on_off: Record


class PlayerContract(Schema):
    player: str
    local_only: bool
    access: str
    salaries: dict[str, float]
    history: Records
    guaranteed: float | None
    degraded: Degraded


class PlayerGames(Schema):
    player: str
    season: str
    games: Records


class SimilarPlayers(Schema):
    player: str
    season: str
    similar: Records


class PlayerComparison(Schema):
    season: str
    stats: dict[str, Record]
    career: dict[str, Record]
    career_seasons: dict[str, Records]
    percentiles: dict[str, dict[str, float]]
    shot_quality: dict[str, Record]
    poster_png: str | None
    degraded: Degraded


# --- games ------------------------------------------------------------------


class Schedule(Schema):
    season: str
    games: Records


class BoxScore(Schema):
    game_id: str
    source: str
    teams: dict[str, Records]
    degraded: Degraded


class StoryAvailability(Schema):
    timeline: bool
    shot_locations: bool
    lineups: bool
    play_by_play: bool


class GameStory(Schema):
    """Either an availability notice (``available: false`` + ``reason``) or the story."""

    game_id: str
    available: bool
    reason: str | None = None
    degraded: Degraded | None = None
    availability: StoryAvailability | None = None
    home: str | None = None
    away: str | None = None
    timeline: Records | None = None
    turning_points: Records | None = None
    biggest_runs: Record | None = None
    lead_changes: int | None = None
    clutch_points: Record | None = None
    shots: Records | None = None
    shot_summary: Records | None = None
    shot_locations_available: bool | None = None
    advanced: Any = None
    lineups: Any = None
    feed: Records | None = None
    win_probability_method: str | None = None


# --- AI -----------------------------------------------------------------------


class Answer(Schema):
    answer: str
    model: str
    season: str
