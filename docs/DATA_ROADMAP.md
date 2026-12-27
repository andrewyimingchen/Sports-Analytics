# Data roadmap: what to feed the models next

Status: proposal (feature/data). Builds on the models shipped in
`feature/analysis` — game outcome (65% holdout accuracy vs 55% baseline),
player points (MAE 4.69 vs 4.72 baseline), and the lineup win-probability
proxy. Every candidate below was probed from this environment on 2026-07-14;
"verified" means the fetch worked here, through the same cached client the
models already train from.

## Where the current models are weak

1. **Game outcome** knows only *form* (rolling win%, net rating, scoring,
   rest). It cannot see who is actually playing tonight, how efficient a
   team is per possession, or schedule fatigue beyond simple rest days.
2. **Player points** narrowly beats a rolling average. It knows nothing
   about *how* an opponent defends (rim protection, pace, positional
   matchups) or the player's role changes (usage spikes when a star sits).
3. **Starting five** is a per-36 plus-minus proxy: it has never seen an
   actual lineup play together.

## Proposed additions, in priority order

### Tier 1 — verified free via nba_api, high value per effort

| # | Data | Endpoint (probed OK) | Feeds | Why it should help |
|---|------|----------------------|-------|--------------------|
| 1 | **Four factors, per team** (eFG%, TOV%, OREB%, FT rate — offense & defense) | `LeagueDashTeamStats(measure_type='Four Factors')` (30×28) | Game outcome | The classic Dean Oliver result: the four factors explain most of winning. Rolling four-factor differentials are strictly more informative than raw points; typically worth 1–3 points of accuracy. |
| 2 | **Advanced team ratings** (pace-adjusted ORtg/DRtg, pace) | `LeagueDashTeamStats(measure_type='Advanced')` (30×46) | Game outcome, player points | Possession-adjusted strength beats raw plus-minus (blowout/pace noise). Opponent DRtg + pace directly improves the points model: pace sets the number of chances. |
| 3 | **Schedule** (all 1,400 games with dates, times, venues) | `ScheduleLeagueV2` — verified, 2025-26 | Game outcome | Enables real fatigue features: back-to-backs, 3-in-4s, road-trip length, time-zone shifts (arena coordinates are a small static table we can vendor). Known effects worth ~2–3% win probability; also unlocks predicting *upcoming* games instead of hypothetical matchups. |
| 4 | **Real 5-man lineup stats** (GP, minutes, net rating per lineup) | `LeagueDashLineups(group_quantity=5)` (2,000×50) | Starting five | Replaces the per-36 proxy with observed lineup net ratings where the lineup has actually played, shrunk toward the proxy when minutes are thin (empirical-Bayes blend). Turns the feature from "conversation starter" into an estimate with error bars. |

### Tier 2 — verified free, moderate effort, mainly for player points

| # | Data | Endpoint (probed OK) | Why |
|---|------|----------------------|-----|
| 5 | **Player tracking** (drives, touches, pull-up vs catch-and-shoot, defended FG%) | `LeagueDashPtStats` (569×25 for drives) | Role/usage signal the box score misses; opponent rim-protection quality is a direct input to a scorer's projection. |
| 6 | **Hustle stats** (contested shots, deflections, charges) | `LeagueHustleStatsPlayer` (567×28) | Defensive-intensity proxy for the opponent-adjustment term. |
| 7 | **Positional defense** (opponent points allowed by position) | Derivable: player-game rows joined with roster positions (`CommonTeamRoster`, already used) | "OKC concedes the fewest points to centers" is exactly the matchup context the points model lacks. |

### Tier 3 — external sources, gated or paid; decide before building

| # | Data | Source | Status here | Notes |
|---|------|--------|-------------|-------|
| 8 | **Injury/availability reports** | Official NBA injury report PDFs (`ak-static.cms.nba.com/referee/injury/…`) | **Built (2026-11-19)**: reachable in season; scraping approved under the CLAUDE.md guardrails | The single biggest missing signal for game outcome — a star sitting swings win probability by 5–10%. `nba_insights.injuries` logs every report (index page + one PDF per report, cached) and derives each team's expected minutes out; the market tracker records an injury-adjusted model probability beside the full-strength one, so the scorecard measures whether it helps. Kept out of the public API predictions by design (scraped data). |
| 9 | **Betting market lines** (moneyline, spread, totals) | [The Odds API](https://the-odds-api.com) — free tier 500 req/mo | **Built another way (2026-12-19, #114)**: free Kalshi/Polymarket prices, so no API key | Closing lines are the strongest public predictor (~70% accuracy). Two honest uses: as a benchmark our model is measured against, or as a feature (then the model becomes "market + residual"). Built as the benchmark (`nba_insights.markets`), game-winner prices only. The Odds API would still need a key and attribution. |
| 10 | **Play-by-play / possessions** | `PlayByPlayV3` (nba_api) or pbpstats.com | Not probed (heavy: ~1 request per game) | Unlocks RAPM-style player impact and garbage-time filtering — the *right* foundation for the lineup model, but a multi-week project and ~1,230 requests per season. Do this last, only if Tier 1–2 plateaus. |

## What NOT to add

- **Basketball-Reference scraping** — ToS prohibits it; already removed from
  this repo once.
- **Social/news sentiment** — noisy, unlicensed, and dominated by the
  injury signal it proxies (get #8 instead).
- **More seasons of the same features** — tested during `feature/analysis`:
  form-based features drift with rule changes; three training seasons was
  not the bottleneck, feature poverty is.

## Suggested build order

1. **Four factors + advanced ratings into the outcome model** (#1, #2) —
   one new client method each, same rolling-feature pipeline, retrain,
   compare holdout. Expected: 65% → 66–68%.
2. **Schedule features** (#3) — back-to-back/travel flags; also lets the
   Predictions page list tonight's actual games instead of hypotheticals.
3. **Lineup blend** (#4) — observed lineup net ratings shrunk toward the
   proxy; show minutes-together as the confidence signal.
4. **Points-model matchup pack** (#2 pace/DRtg, #5, #7) — target MAE ≤ 4.5.
5. **Re-probe injuries in season** (#8) and add odds as a benchmark (#9)
   before deciding whether to buy data.

Each step is measured the same way the current models were: temporal holdout
on the current season, reported against the existing number. Anything that
doesn't move the holdout metric gets reverted — more data is not the goal,
better predictions are.

## Status update (2026-07-14, same day): Tier 1 + partial Tier 2 built

Measured on the same 1,071-game 2025-26 holdout:

- **#1–#3 (four factors, ratings, fatigue) — shipped.** With the original
  last-10 window the new features moved nothing (65.2% vs 65.1% — the
  roadmap's revert rule nearly fired). The window itself was the
  bottleneck: switching all form features to **season-to-date** lifted
  accuracy to **68.3%** (log loss 0.615 → 0.603). Lesson recorded: recency
  windows were adding noise, not signal.
- **#3 schedule — shipped.** Fatigue flags (B2B, 3-in-4) are model inputs;
  the Predictions page now lists the next slate of real games with win
  probabilities (offseason-aware). Travel/time-zone features deferred.
- **#4 lineups — shipped.** Observed 5-man net ratings blended with the
  proxy, weighted MIN/(MIN+200); minutes-together shown as the confidence
  signal in the UI.
- **#5–#7 partial:** opponent DRtg/pace added to the points model —
  **no holdout gain** (MAE 4.70 vs 4.69). Kept (harmless, better inference
  context), but the honest read is that next-game points is noise-bound
  near the rolling-average baseline. Tracking/hustle/positional defense
  remain unbuilt; revisit only with per-game (not season-aggregate) data,
  which is what avoids leakage.
- **#8 availability — shipped without scraping anything.** Historical
  absences are fully derivable from the player-game logs we already cache:
  no row for a team's game = didn't play. Each absentee is weighted by
  expected minutes (current-season cumulative, seeded with last season's
  rate so a star missing the opener still registers — LeBron's 22
  early-season absences were invisible without the prior). Result on the
  same holdout: **68.3% → 69.2%**, log loss 0.603 → **0.588**. At
  inference the outcome tab has a "who's out?" picker (Dončić out moves
  LAL from 58% to 53% at home).
  *Update (2026-12-19):* the live injury-report feed is built (#114, bead 1nn
  closed) and feeds the market tracker's injury-adjusted probability. Public
  predictions still use the picker, because scraped reports stay out of the
  public API/PWA.
- **#10 play-by-play — phase 1 built; garbage-time result negative.**
  Full PBP ingest + resumable season backfill shipped (4 seasons cached,
  ~4,900 games). The first hypothesis — garbage-time-filtered net rating —
  was tested on the 69.2% holdout and **did not move log loss** (0.5878 →
  0.5881; the +0.5pp accuracy bump is ~5 games, noise). Season-to-date
  form already averages blowouts out. Per the decision rule the feature
  was not shipped. The PBP corpus stays: it's the foundation for
  stint/lineup-level modeling (the phase where GT filtering should
  actually matter, since stints are short windows).
- **#9 betting lines — unchanged in this round.** *Update (2026-12-19):*
  benchmark built with free Kalshi/Polymarket prices instead of The Odds API
  (#114): `python -m nba_insights.markets report` scores the model against
  closing prices. They are a benchmark only, not a model feature.

## Status update (2026-07-15): feature-engineering round on existing data

Three candidates tested on the standard holdout (baseline 69.2% / 0.588):

- **Carried-over Elo — shipped: 70.0% / 0.585.** Margin-aware Elo (538-style
  MOV multiplier), 75% carried across seasons, two warm-up seasons before
  training data. Improved both metrics at identical coverage; first variant
  to reach the round number. Also opens a future door: Elo has an opinion
  from opening night, while form features drop each team's first 10 games.
- **Venue-split form — rejected** (log loss 0.594): home/road form splits
  add noise; the model's intercept already carries home court.
- **SOS-adjusted net — rejected** (log loss 0.593): opponent-strength
  adjustment double-counts what the four factors + net already encode.
- **Gradient boosting — rejected** (log loss 0.621): logistic regression
  wins comfortably on these smooth, collinear features at n≈3,500.
- **Neural networks (MLP) — rejected** (best config 69.8% / 0.598; a
  64×32 net overfit to 61.8% / 0.839): same reason as GBM — with ~3,200
  training rows of hand-engineered, near-linear features, the classifier
  is not the bottleneck. An NN would only earn its keep as a *feature
  learner* on raw play-by-play sequences (player/lineup embeddings), a
  multi-week project with the ~70% market ceiling capping the upside.

Remaining known lever at the time: real injury/availability *feeds* at
inference time (since built for the market tracker, #114; not used in public
predictions). Beyond that, the market ceiling (~70%) is close —
gains from here are fractions of a point.

## Status update (2026-07-15, round 3): points model + coverage

Redirected effort from the near-ceiling outcome model to where headroom
existed. Both shipped:

- **Two-stage points model — MAE 4.70 → 4.58** (baseline 4.72). Minutes
  predicted from rotation trend/rest/roster availability, per-minute rate
  from EWMA form + opponent context, projection = product. Single-feature
  contributions measured first: own-team absences alone 4.65, EWMA alone
  4.69. Most of a player's points variance is minutes variance — modeling
  it explicitly was worth more than any feature.
- **Prior-seeded form → full-season coverage.** Form features seeded with
  prior-season team means (10 pseudo-games) exist from game 1, so the
  outcome model no longer refuses each team's first ~10 games: 154
  previously-unpredictable early games now score 66.9% (their home
  baseline: 59.1%), full-season 70.2% / 0.589 over 1,225 games, and the
  standard 1,071-game subset actually improved to 70.7% accuracy (log
  loss 0.587, within noise of 0.585). The app falls back to last season's
  form snapshot before opening night.

## Status update (2026-07-15, round 4): Monte Carlo game simulator

Shipped `ml/simulate.py` — a pace/ratings Monte Carlo that plays a matchup
10,000 times: shared possession count drawn around the teams' average pace,
each side's points-per-100 drawn around its ORtg met by the opponent's DRtg
(league-relative, prior-seeded season-to-date form), plus home court and
expected minutes out; regulation ties resolve through overtime. Parameters
fitted on the three training seasons (3,685 games): **HCA 2.20 points**,
**per-team scoring noise σ = 0.096 ppp** (reproduces the observed 13.8-point
margin residual sd).

Measured on the same 1,225-game holdout: **log loss 0.601 / 68.6%** — worse
than the shipped logistic model (0.585 / 70.2%), as expected: the simulator
sees only ratings and pace, not Elo, four factors, rest, or availability.
Decision: the model keeps the headline win probability; the simulator is
shipped for what the model cannot produce — margin/total distributions,
overtime rates, and score-level what-ifs. Closed-form check: the Gaussian
margin implies p = Φ(μ/σ); MC at 200k sims agreed within 0.007.

## Status update (2026-07-16, round 5): projection intervals

The points projection now ships an **empirical 80% interval**: the 10th and
90th percentiles of training-set residuals (fitted in `PlayerPointsModel.fit`,
stored in the artifact) added to the point prediction, floored at zero. The
fitted quantiles are asymmetric (−6.7 / +8.1) — single-game scoring is
right-skewed, and the empirical approach keeps that rather than assuming a
symmetric band. Training-residual quantiles are a mild underestimate of
held-out spread in principle; with a 2-parameter-per-feature ridge on 21k
rows the optimism is negligible, and the method stays strictly train-only
per the evaluation protocol.

## Status update (2026-10-13): full stat line (recovered)

First built on 2026-07-15 (`feature/statline`, PR #11), but that PR merged
into a branch that had already landed, so it never reached `main`. Ported
onto the current points model, keeping the round-5 projection intervals for
points. The two-stage structure (shared minutes stage × per-stat per-minute
rate stage) covers the box line. Re-measured on the standard holdout
(2025-26, 21,204 player-games) against each player's own 10-game average;
points and the other models reproduced exactly:

| Stat | Model MAE | Baseline MAE | Verdict |
|------|-----------|--------------|---------|
| PTS  | 4.581     | 4.716        | shipped (unchanged; 80% interval coverage 80.4%) |
| REB  | 1.902     | 1.948        | shipped |
| AST  | 1.363     | 1.387        | shipped |
| STL  | 0.725     | 0.748        | shipped |
| FG3M | 0.917     | 0.918        | shipped (flat, not worse) |
| BLK  | 0.532     | 0.522        | **rejected** (July measurement) |

- **BLK — rejected.** Every variant lost to the 10-game average: the full
  rate-stage feature set (0.532), rate-only (0.532), rate + minutes context
  (0.531), rate + opponent pace (0.534), and single-stage ridge on the
  average itself (0.532–0.541). Blocks are too rare and concentrated among
  rim protectors for squared-error regression to beat the form average under
  MAE. The API and PWA show the 10-game average for blocks, labeled as such.
- Rate stages share one feature template (the stat's own per-minute EWMA,
  halflife 10, plus shot volume, venue, opponent form, and teammate
  absences); the minutes stage is fit once and shared. Legacy points-only
  artifacts still load. The model version is `player-points-v2-statline`,
  and per-stat holdout metrics are recorded in `models/manifest.json`.
