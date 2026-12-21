"""Rate-limited, cached client for the endpoints the product needs.

Wraps `nba_api` (stats.nba.com). Player/team lookup uses the static tables
bundled with nba_api, so it works offline. Everything else is fetched through
the cache: finished seasons never expire, current-season data refreshes daily.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import requests
from nba_api.stats.endpoints import (
    boxscoretraditionalv3,
    draftcombinestats,
    drafthistory,
    gamerotation,
    leaguedashlineups,
    leaguedashplayerclutch,
    leaguedashplayerstats,
    leaguedashptstats,
    leaguegamefinder,
    leaguehustlestatsplayer,
    leaguehustlestatsteam,
    leaguestandings,
    playbyplayv3,
    playercareerstats,
    playergamelog,
    playergamelogs,
    playerprofilev2,
    scheduleleaguev2,
    shotchartdetail,
    teamplayeronoffsummary,
)
from nba_api.stats.static import players

from nba_insights.config import (
    CACHE_DB,
    calendar_season,
    current_season,
    set_season_started_check,
)
from nba_insights.errors import UpstreamError
from nba_insights.ingest.darko import fetch_darko
from nba_insights.ingest.injuries import fetch_injury_report, fetch_report_index
from nba_insights.ingest.markets import fetch_kalshi_nba, fetch_polymarket_nba
from nba_insights.ingest.salaries import fetch_career_salaries, fetch_contracts
from nba_insights.store import Cache

logger = logging.getLogger(__name__)

# What a remote fetch raises when the source is down or answers with an
# unexpected payload: requests/socket errors (OSError), JSON decoding and
# parser ValueErrors, and KeyError/IndexError from nba_api reading a
# malformed response. Retried, then surfaced as UpstreamError.
_FETCH_ERRORS = (requests.RequestException, OSError, ValueError, KeyError, IndexError)

CURRENT_SEASON_TTL = timedelta(hours=24)
# tip-off to final whistle, with room for overtime and delays
GAME_LENGTH = timedelta(hours=3)
# a game log refetch also happens here, for games that ran past GAME_LENGTH
GAME_LOG_LATE_END = timedelta(hours=4)


def schedule_results_due(
    schedule: pd.DataFrame, fetched_at: datetime, now: datetime
) -> datetime | None:
    """When a cached schedule stopped being good enough, or None if it still is.

    A schedule fetched while games were unfinished is missing their
    results; under the plain 24-hour TTL a fetch during the evening's games
    still looked fresh to the next morning's pipeline, so results arrived a
    day late. This returns the latest expected end (tip-off plus
    :data:`GAME_LENGTH`) among games that weren't final when fetched and
    have ended since, so the entry is refetched once. Only ends after
    *fetched_at* count, so a postponed game can't force a refetch forever.
    """
    if schedule.empty or not {"gameStatus", "gameDateTimeUTC"} <= set(schedule.columns):
        return None
    ends = pd.to_datetime(schedule["gameDateTimeUTC"], utc=True, errors="coerce") + GAME_LENGTH
    due = ends[
        (schedule["gameStatus"] != 3)
        & (ends > pd.Timestamp(fetched_at))
        & (ends <= pd.Timestamp(now))
    ]
    return None if due.empty else due.max().to_pydatetime()


def game_log_results_due(
    schedule: pd.DataFrame, fetched_at: datetime, now: datetime
) -> datetime | None:
    """When a cached game log stopped being good enough, or None if it still is.

    A league game log fetched during the evening holds partial rows for the
    games then in progress and none for later ones; under the plain 24-hour
    TTL that copy still looked fresh to the next morning's pipeline. This is
    the latest expected end (tip-off plus :data:`GAME_LENGTH`) of any game
    that ended after *fetched_at*, so the log is refetched once after each
    batch of games ends; a second, late end (:data:`GAME_LOG_LATE_END`)
    catches a game that ran long (overtime, delays) and was still live at
    the first refetch. *schedule* is the cached schedule (its status may be
    newer or older than the log; only tip-off times matter here).
    """
    if schedule.empty or "gameDateTimeUTC" not in schedule.columns:
        return None
    tips = pd.to_datetime(schedule["gameDateTimeUTC"], utc=True, errors="coerce")
    ends = pd.concat([tips + GAME_LENGTH, tips + GAME_LOG_LATE_END])
    due = ends[(ends > pd.Timestamp(fetched_at)) & (ends <= pd.Timestamp(now))]
    return None if due.empty else due.max().to_pydatetime()


def finished_games_only(log: pd.DataFrame) -> pd.DataFrame:
    """Drop rows of games still in progress when the log was fetched.

    stats.nba.com's game finder lists a game as soon as it tips, with
    partial points and minutes and no ``WL`` until it is final. Kept, those
    rows read as a loss for both teams and a 9-minute night for every player.
    """
    if "WL" not in log.columns:
        return log
    return log[log["WL"].notna()].reset_index(drop=True)


# contracts change rarely outside July; a weekly refresh keeps scrape
# volume at the guardrailed minimum (one page/week — see ingest.salaries)
CONTRACTS_TTL = timedelta(days=7)
CAREER_SALARY_TTL = timedelta(days=30)
# exchange prices move by the minute; the cache only dedupes back-to-back runs
MARKET_PRICES_TTL = timedelta(minutes=5)
# the league posts an injury report every 15 minutes on game days; checking
# the index at most every 30 keeps scrape volume at the guardrailed minimum
INJURY_INDEX_TTL = timedelta(minutes=30)


def _type_suffix(season_type: str) -> str:
    """Cache-key suffix for non-default season types ('' for Regular Season)."""
    return "" if season_type == "Regular Season" else f"/{season_type.lower().replace(' ', '-')}"


class NBAClient:
    def __init__(
        self,
        cache: Cache | None = None,
        delay: float = 0.6,
        retries: int = 3,
    ):
        self.cache = cache or Cache(CACHE_DB)
        self.delay = delay
        self.retries = retries
        self._last_call = 0.0
        # one client is shared across Streamlit sessions / API worker
        # threads; the lock keeps the rate limiter honest under concurrency
        self._rate_lock = threading.Lock()

    # -- static lookups (offline) --------------------------------------------

    def search_players(self, name: str) -> list[dict]:
        """Match players by full-name fragment using nba_api's bundled table.

        nba_api compiles the query as a regex, so user input is escaped —
        a stray "(" or "*" in a search box must not raise re.error.
        """
        return players.find_players_by_full_name(re.escape(name))

    def find_player(self, player_id: int) -> dict | None:
        """Look up one player by ID in nba_api's bundled table (offline)."""
        return players.find_player_by_id(player_id)

    # -- remote endpoints (cached) ---------------------------------------------

    def career_stats(self, player_id: int) -> pd.DataFrame:
        """Season-by-season regular-season totals for a player's whole career."""
        return self._cached(
            f"career_stats/{player_id}",
            lambda: self._fetch_career_stats(player_id),
            ttl=CURRENT_SEASON_TTL,  # active players gain rows during the season
        )

    @staticmethod
    def _fetch_career_stats(player_id: int) -> pd.DataFrame:
        df = playercareerstats.PlayerCareerStats(
            player_id=player_id
        ).season_totals_regular_season.get_data_frame()
        if df.empty:
            # stats.nba.com intermittently serves an empty (G-League-tagged)
            # response for some player IDs; PlayerProfileV2 has the same table.
            df = playerprofilev2.PlayerProfileV2(
                player_id=player_id, per_mode36="Totals"
            ).season_totals_regular_season.get_data_frame()
        return df

    def game_log(
        self,
        player_id: int,
        season: str | None = None,
        season_type: str = "Regular Season",
    ) -> pd.DataFrame:
        season = season or current_season()
        return self._cached(
            # v2: key bumped when fetcher changed; regular-season keys keep
            # their historical shape so the existing cache stays valid
            f"game_log/v2/{player_id}/{season}{_type_suffix(season_type)}",
            lambda: self._fetch_game_log(player_id, season, season_type),
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    @staticmethod
    def _fetch_game_log(
        player_id: int, season: str, season_type: str = "Regular Season"
    ) -> pd.DataFrame:
        # PlayerGameLogs (plural) is primary: the singular endpoint serves
        # truncated logs for some player IDs (same upstream per-ID corruption
        # as career stats — see _fetch_career_stats).
        df = playergamelogs.PlayerGameLogs(
            player_id_nullable=player_id,
            season_nullable=season,
            season_type_nullable=season_type,
        ).get_data_frames()[0]
        if df.empty:
            df = playergamelog.PlayerGameLog(
                player_id=player_id, season=season, season_type_all_star=season_type
            ).get_data_frames()[0]
        return df

    def league_player_stats(
        self, season: str | None = None, per_mode: str = "PerGame"
    ) -> pd.DataFrame:
        """One row per player: league-wide per-game stats for a season."""
        season = season or current_season()
        return self._cached(
            f"league_player_stats/{season}/{per_mode}",
            lambda: leaguedashplayerstats.LeagueDashPlayerStats(
                season=season, per_mode_detailed=per_mode
            ).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    def league_player_advanced(self, season: str | None = None) -> pd.DataFrame:
        """One row per player: advanced metrics (net/off/def rating, usage)."""
        season = season or current_season()
        return self._cached(
            f"league_player_advanced/{season}",
            lambda: leaguedashplayerstats.LeagueDashPlayerStats(
                season=season, measure_type_detailed_defense="Advanced"
            ).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    def league_player_clutch(self, season: str | None = None) -> pd.DataFrame:
        """Per-player advanced stats in the clutch (last 5 min, margin <= 5).

        GP and MIN in this table are clutch games and clutch minutes per
        game, not season-wide values.
        """
        season = season or current_season()
        return self._cached(
            f"league_player_clutch/{season}",
            lambda: leaguedashplayerclutch.LeagueDashPlayerClutch(
                season=season,
                measure_type_detailed_defense="Advanced",
                clutch_time="Last 5 Minutes",
                ahead_behind="Ahead or Behind",
                point_diff=5,
            ).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    def league_player_clutch_base(
        self, season: str | None = None, season_type: str = "Regular Season"
    ) -> pd.DataFrame:
        """Per-player traditional box stats in the clutch (last 5 min, margin <= 5).

        The Base counterpart to league_player_clutch (which is Advanced): this
        carries shooting — FGM/FGA/FG_PCT, FG3M/FG3A/FG3_PCT, FTM/FTA/FT_PCT,
        PTS — in clutch minutes. GP and MIN are clutch games and clutch minutes,
        not season-wide.
        """
        season = season or current_season()
        return self._cached(
            f"league_player_clutch_base/{season}{_type_suffix(season_type)}",
            lambda: leaguedashplayerclutch.LeagueDashPlayerClutch(
                season=season,
                season_type_all_star=season_type,
                measure_type_detailed_defense="Base",
                per_mode_detailed="PerGame",  # PTS/MIN per clutch game, not season totals
                clutch_time="Last 5 Minutes",
                ahead_behind="Ahead or Behind",
                point_diff=5,
            ).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    def shot_chart(
        self,
        player_id: int,
        season: str | None = None,
        season_type: str = "Regular Season",
    ) -> pd.DataFrame:
        season = season or current_season()
        return self._cached(
            f"shot_chart/{player_id}/{season}{_type_suffix(season_type)}",
            lambda: shotchartdetail.ShotChartDetail(
                team_id=0,
                player_id=player_id,
                season_nullable=season,
                season_type_all_star=season_type,
                context_measure_simple="FGA",
            ).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    def shot_league_averages(
        self, season: str | None = None, season_type: str = "Regular Season"
    ) -> pd.DataFrame:
        """League FG% by shot zone (~20 rows) for a season.

        Same endpoint as shot_chart with player_id=0; only the small
        LeagueAverages frame is kept — the league-wide shot rows are not.
        """
        season = season or current_season()
        return self._cached(
            f"shot_league_avg/{season}{_type_suffix(season_type)}",
            lambda: shotchartdetail.ShotChartDetail(
                team_id=0,
                player_id=0,
                season_nullable=season,
                season_type_all_star=season_type,
                context_measure_simple="FGA",
            ).get_data_frames()[1],
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    def team_games(self, season: str | None = None) -> pd.DataFrame:
        """League-wide team-game rows for a season (two rows per game)."""
        return self._game_finder("T", season or current_season())

    def season_has_started(self, season: str) -> bool:
        """Whether *season* has any regular-season games yet (preseason excluded)."""
        return not self.team_games(season).empty

    def player_games(self, season: str | None = None) -> pd.DataFrame:
        """League-wide player-game rows for a season (~26k rows)."""
        return self._game_finder("P", season or current_season())

    def _game_finder(self, mode: str, season: str) -> pd.DataFrame:
        key = f"game_finder/{mode}/{season}"
        fetched_after = self._season_fetched_after(season)
        if fetched_after is None:
            fetched_after = self._game_log_results_due(key, season)
        log = self._cached(
            key,
            lambda: leaguegamefinder.LeagueGameFinder(
                season_nullable=season,
                season_type_nullable="Regular Season",
                league_id_nullable="00",
                player_or_team_abbreviation=mode,
            ).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=fetched_after,
        )
        return finished_games_only(log)

    def _game_log_results_due(self, key: str, season: str) -> datetime | None:
        """Refetch cutoff for a live season's game log: the cached schedule
        only (never a fetch), so a missing schedule just keeps the TTL rule."""
        fetched_at = self.cache.fetched_at(key)  # timestamp only: the log is ~26k rows
        if fetched_at is None:
            return None
        schedule = self.cache.get(f"schedule/{season}")
        if schedule is None:
            return None
        return game_log_results_due(schedule, fetched_at, datetime.now(UTC))

    def standings(self, season: str | None = None) -> pd.DataFrame:
        season = season or current_season()
        return self._cached(
            f"standings/{season}",
            lambda: leaguestandings.LeagueStandings(season=season).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    # columns kept from PlayByPlayV3: enough for score-timeline analysis
    # (garbage time, clutch) and future stint work, without the bulky
    # description/coordinate columns (shot x/y already comes via shot_chart)
    _PBP_COLS = [
        "gameId",
        "actionNumber",
        "period",
        "clock",
        "teamId",
        "personId",
        "actionType",
        "subType",
        "scoreHome",
        "scoreAway",
        "isFieldGoal",
        "xLegacy",
        "yLegacy",
        "shotDistance",
    ]

    def play_by_play(self, game_id: str) -> pd.DataFrame:
        """Trimmed event log for one completed game. Immutable once played."""
        try:
            return self._cached(
                f"pbp/v4/{game_id}",
                lambda: self._fetch_pbp(game_id),
                ttl=None,  # only fetched for finished games; the log never changes
            )
        except UpstreamError:
            legacy = self.cache.get(f"pbp/v3/{game_id}")
            if legacy is not None:
                return legacy
            raise

    def cached_play_by_play(self, game_id: str) -> pd.DataFrame | None:
        """Best cached PBP version for instant Game Center stories; never fetches."""
        current = self.cache.get(f"pbp/v4/{game_id}")
        if current is not None:
            return current
        return self.cache.get(f"pbp/v3/{game_id}")

    def box_score(self, game_id: str) -> pd.DataFrame:
        """Traditional player box score for one completed game.

        Game Center only offers this drill-down for finals, so the response is
        immutable and can live in the cache without a TTL.
        """
        return self._cached(
            f"box_score/traditional/{game_id}",
            lambda: boxscoretraditionalv3.BoxScoreTraditionalV3(
                game_id=game_id
            ).player_stats.get_data_frame(),
            ttl=None,
        )

    def _fetch_pbp(self, game_id: str) -> pd.DataFrame:
        df = playbyplayv3.PlayByPlayV3(game_id=game_id).get_data_frames()[0]
        return df[[c for c in self._PBP_COLS if c in df.columns]]

    def game_rotation(self, game_id: str) -> pd.DataFrame:
        """Exact on-court intervals per player for one finished game.

        One row per player-stint with IN/OUT_TIME_REAL in tenths of game
        seconds, plus IS_HOME. Immutable once played, like play-by-play."""
        return self._cached(
            f"rotation/{game_id}",
            lambda: self._fetch_rotation(game_id),
            ttl=None,
        )

    @staticmethod
    def _fetch_rotation(game_id: str) -> pd.DataFrame:
        r = gamerotation.GameRotation(game_id=game_id)
        cols = ["TEAM_ID", "PERSON_ID", "IN_TIME_REAL", "OUT_TIME_REAL"]
        home = r.home_team.get_data_frame()[cols].assign(IS_HOME=True)
        away = r.away_team.get_data_frame()[cols].assign(IS_HOME=False)
        return pd.concat([home, away], ignore_index=True)

    def cached_rotation(self, game_id: str) -> pd.DataFrame | None:
        """The cached rotation for a game, or None — never fetches.

        The stint builder reads through this so a half-backfilled corpus
        builds in seconds instead of inheriting the rotation endpoint's
        crawl (upstream tar-pits it to ~20s per request under load)."""
        return self.cache.get(f"rotation/{game_id}")

    def schedule(self, season: str | None = None) -> pd.DataFrame:
        """Full season schedule (all games with dates, tricodes, status)."""
        season = season or current_season()
        key = f"schedule/{season}"
        fetched_after = self._season_fetched_after(season)
        if fetched_after is None:
            fetched_after = self._schedule_results_due(key)
        return self._cached(
            key,
            lambda: scheduleleaguev2.ScheduleLeagueV2(season=season).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=fetched_after,
        )

    def _schedule_results_due(self, key: str) -> datetime | None:
        """Refetch cutoff for a live season's cached schedule (see below)."""
        info = self.cache.entry_info(key)
        cached = self.cache.get(key)
        if info is None or cached is None:
            return None
        fetched_at = datetime.fromisoformat(info["fetched_at"])
        return schedule_results_due(cached, fetched_at, datetime.now(UTC))

    def lineups(self, season: str | None = None) -> pd.DataFrame:
        """5-man lineup advanced stats (total minutes, net rating) for a season."""
        season = season or current_season()
        return self._cached(
            f"lineups/5/{season}",
            lambda: leaguedashlineups.LeagueDashLineups(
                season=season,
                group_quantity=5,
                measure_type_detailed_defense="Advanced",
                per_mode_detailed="Totals",
            ).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    def tracking_stats(
        self,
        measure: str,
        season: str | None = None,
        scope: str = "Player",
    ) -> pd.DataFrame:
        """Official optical-tracking dashboard for players or teams."""
        season = season or current_season()
        if scope not in {"Player", "Team"}:
            raise ValueError("tracking scope must be Player or Team")
        return self._cached(
            f"tracking/{scope.lower()}/{measure}/{season}",
            lambda: leaguedashptstats.LeagueDashPtStats(
                season=season,
                player_or_team=scope,
                pt_measure_type=measure,
                per_mode_simple="PerGame",
            ).get_data_frames()[0],
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    def hustle_stats(
        self,
        season: str | None = None,
        scope: str = "Player",
    ) -> pd.DataFrame:
        """Official hustle dashboard: contests, deflections, screens, and box-outs."""
        season = season or current_season()
        if scope not in {"Player", "Team"}:
            raise ValueError("hustle scope must be Player or Team")
        endpoint = leaguehustlestatsplayer if scope == "Player" else leaguehustlestatsteam
        return self._cached(
            f"hustle/{scope.lower()}/{season}",
            lambda: (
                endpoint.LeagueHustleStatsPlayer(
                    season=season, per_mode_time="PerGame"
                ).get_data_frames()[0]
                if scope == "Player"
                else endpoint.LeagueHustleStatsTeam(
                    season=season, per_mode_time="PerGame"
                ).get_data_frames()[0]
            ),
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    def team_player_on_off(self, team_id: int, season: str | None = None) -> pd.DataFrame:
        """Per-player on/off splits for one team: total minutes and team
        ORtg/DRtg/net rating with each player on vs off the floor
        (COURT_STATUS "On"/"Off"; the on and off frames are concatenated)."""
        season = season or current_season()
        return self._cached(
            f"team_on_off/{team_id}/{season}",
            lambda: self._fetch_team_on_off(team_id, season),
            ttl=self._season_ttl(season),
            fetched_after=self._season_fetched_after(season),
        )

    @staticmethod
    def _fetch_team_on_off(team_id: int, season: str) -> pd.DataFrame:
        frames = teamplayeronoffsummary.TeamPlayerOnOffSummary(
            team_id=team_id, season=season
        ).get_data_frames()
        # frames[1] and [2] are the per-player splits (one per court status);
        # frame[0] is the team's overall line and is not kept
        return pd.concat(frames[1:3], ignore_index=True)

    def draft_history(self) -> pd.DataFrame:
        """Every NBA draft pick ever, one row per pick (~8k rows).

        The table only grows on draft night, but a daily TTL keeps the
        newest class appearing without a bespoke invalidation rule."""
        return self._cached(
            "draft_history",
            lambda: drafthistory.DraftHistory(league_id="00").get_data_frames()[0],
            ttl=CURRENT_SEASON_TTL,
        )

    def draft_combine(self, year: str) -> pd.DataFrame:
        """Combine measurements for one draft year (e.g. "2014").

        Past years are immutable; the current season's year stays on the
        daily TTL while its combine results are still being published."""
        past = int(year) < int(calendar_season()[:4])
        return self._cached(
            f"draft_combine/{year}",
            lambda: draftcombinestats.DraftCombineStats(season_all_time=year).get_data_frames()[0],
            ttl=None if past else CURRENT_SEASON_TTL,
        )

    def player_contracts(self) -> pd.DataFrame:
        """Current contracts (scraped, weekly refresh): one row per player,
        salary per forward season plus guaranteed total. Personal use only —
        never serve through the public API/PWA (see ingest.salaries)."""
        return self._cached("contracts/bref", fetch_contracts, ttl=CONTRACTS_TTL)

    def player_salary_history(self, slug: str) -> pd.DataFrame:
        """One player's career salary history, fetched on demand and cached monthly."""
        safe_key = slug.removesuffix(".html").replace("/", "-")
        return self._cached(
            f"contracts/bref/history/{safe_key}",
            lambda: fetch_career_salaries(slug),
            ttl=CAREER_SALARY_TTL,
        )

    def darko_dpm(self) -> pd.DataFrame:
        """Today's DARKO plus-minus projections (darko.app), one row per
        active player. Not a stats.nba.com endpoint, but fetched through
        the same cache/rate limiter so the app stays offline-friendly."""
        return self._cached("darko/dpm", fetch_darko, ttl=CURRENT_SEASON_TTL)

    def kalshi_nba_games(self) -> pd.DataFrame:
        """Open Kalshi NBA game-winner prices, one row per game (home price).
        Personal research only -- never serve through the public API/PWA."""
        return self._cached("markets/kalshi/nba", fetch_kalshi_nba, ttl=MARKET_PRICES_TTL)

    def polymarket_nba_games(self, season: str | None = None) -> pd.DataFrame:
        """Open Polymarket NBA game prices for *season*, one row per game.
        Personal research only -- never serve through the public API/PWA."""
        season = season or calendar_season()
        return self._cached(
            f"markets/polymarket/nba/{season}",
            lambda: fetch_polymarket_nba(season),
            ttl=MARKET_PRICES_TTL,
        )

    def injury_report_index(
        self, season: str | None = None, max_age: timedelta = INJURY_INDEX_TTL
    ) -> pd.DataFrame:
        """Today's official injury-report links (URL, REPORT_AT in US Eastern).
        Scraped: personal use only, never the public API/PWA (see ingest.injuries).
        The tracker passes ``max_age=timedelta(0)`` at its scheduled checks."""
        season = season or calendar_season()
        return self._cached(
            injury_index_key(season), lambda: fetch_report_index(season), ttl=max_age
        )

    def injury_report(self, url: str) -> pd.DataFrame:
        """One official injury report, parsed; a published report never changes."""
        name = url.rsplit("/", 1)[-1].removesuffix(".pdf")
        return self._cached(f"injuries/report/{name}", lambda: fetch_injury_report(url), ttl=None)

    # -- plumbing ---------------------------------------------------------------

    def _season_ttl(self, season: str) -> timedelta | None:
        # Calendar rule, not current_season(): a season fetched in preseason
        # is still live even while the app keeps showing the prior season.
        return CURRENT_SEASON_TTL if season >= calendar_season() else None

    def _season_fetched_after(self, season: str) -> datetime | None:
        """Earliest fetch time a past season's entry may have.

        A finished season is only immutable if it was fetched after the
        season actually ended; an entry cached mid-season is a partial
        snapshot and must be refetched once the season rolls over. July 1
        after the season's end year is safely past the Finals.
        """
        if season >= calendar_season():
            return None
        end_year = int(season[:4]) + 1
        return datetime(end_year, 7, 1, tzinfo=UTC)

    def _cached(
        self,
        key: str,
        fetch: Callable[[], pd.DataFrame],
        ttl: timedelta | None,
        fetched_after: datetime | None = None,
    ) -> pd.DataFrame:
        return self.cache.get_or_fetch(
            key, lambda: self._call(fetch, key), ttl=ttl, fetched_after=fetched_after
        )

    # Empty responses are cached only briefly (see Cache.get_or_fetch): a
    # transient upstream glitch can't get pinned for a whole TTL, and a
    # legitimately empty response doesn't refetch on every render.

    def _call(self, fetch: Callable[[], pd.DataFrame], key: str = "") -> pd.DataFrame:
        """Run a remote fetch with rate limiting and retry with backoff.

        Network, HTTP, and malformed-payload failures are retried and then
        raised as :class:`UpstreamError`; anything else is a defect and
        propagates on the first attempt.
        """
        last_error: Exception | None = None
        for attempt in range(self.retries):
            with self._rate_lock:
                wait = self.delay - (time.monotonic() - self._last_call)
                if wait > 0:
                    time.sleep(wait)
                self._last_call = time.monotonic()
            try:
                return fetch()
            except _FETCH_ERRORS as e:
                last_error = e
                backoff = 2**attempt
                logger.warning(
                    "fetch %s failed (attempt %d): %s; retrying in %ss",
                    key or "<unkeyed>",
                    attempt + 1,
                    type(e).__name__,
                    backoff,
                )
                time.sleep(backoff)
        raise UpstreamError(
            f"fetch {key or '<unkeyed>'} failed after {self.retries} attempts"
        ) from last_error


def injury_index_key(season: str) -> str:
    """Cache key of the injury-report index; its fetch time is the last check."""
    return f"injuries/index/{season}"


def serving_client(**kwargs: Any) -> NBAClient:
    """An NBAClient for an app or CLI entry point.

    Installs the season-started check, so ``current_season()`` keeps the
    prior season until the new one has regular-season games (the preseason
    rollover). Every entry point that relies on the default season needs it;
    library code and tests construct ``NBAClient`` directly.
    """
    client = NBAClient(**kwargs)
    set_season_started_check(client.season_has_started)
    return client
