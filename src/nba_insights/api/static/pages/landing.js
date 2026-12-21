// Landing content for Players and Matchup lab: start from tonight's slate
// instead of an empty panel. Both read /league/tonight (shared, cached for a
// few minutes); Players also asks /predict/matchup-players per game.
import { $, api, escapeHTML, fmt } from "../core.js";

const SLATE_TTL_MS = 5 * 60 * 1000;
let slateRequest = null;
let slateAt = 0;

/** The next slate (memoised briefly; a failure is retried next call). */
export function loadSlate() {
  if (!slateRequest || Date.now() - slateAt > SLATE_TTL_MS) {
    slateAt = Date.now();
    slateRequest = api("/league/tonight").catch(error => { slateRequest = null; throw error; });
  }
  return slateRequest;
}

const tipTime = tipoff => new Date(tipoff).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
const started = tipoff => new Date(tipoff) <= new Date();
const dayLabel = tipoff => new Date(tipoff).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });

// --- Players: tonight's top projected scorers -----------------------------

const SCORERS_SHOWN = 10;
let playersLanding = null;

async function scorersForSlate(games) {
  const players = [];
  let next = 0, stale = false;
  const worker = async () => {
    while (next < games.length) {
      const game = games[next++];
      try {
        const params = new URLSearchParams({ home: game.home, away: game.away, top: "3" });
        const data = await api(`/predict/matchup-players?${params}`);
        stale ||= Boolean(data.stale);
        for (const side of [data.away, data.home]) {
          for (const player of side.players) players.push({ ...player, team: side.team, opponent: side.opponent, home: side.home, tipoff: game.tipoff });
        }
      } catch { /* one game's failure leaves the others */ }
    }
  };
  await Promise.all(Array.from({ length: Math.min(4, games.length) }, worker));
  players.sort((a, b) => b.projected_points - a.projected_points);
  return { players: players.slice(0, SCORERS_SHOWN), stale };
}

function scorersHTML(slate, scorers) {
  const rows = scorers.players.map((player, index) => {
    const range = player.interval_80 ? `<small>${fmt(player.interval_80[0], 0)}–${fmt(player.interval_80[1], 0)}</small>` : "";
    const when = started(player.tipoff) ? "started" : tipTime(player.tipoff);
    return `<li><span class="landing-rank">${String(index + 1).padStart(2, "0")}</span><button type="button" class="entity-link landing-player" data-player-id="${Number(player.player_id)}" data-player-name="${escapeHTML(player.player)}"><b>${escapeHTML(player.player)}</b><small>${escapeHTML(player.team)} ${player.home ? "vs" : "@"} ${escapeHTML(player.opponent)} · ${escapeHTML(when)}</small></button><span class="landing-pts">${fmt(player.projected_points)}${range}</span></li>`;
  }).join("");
  const stale = scorers.stale ? '<p class="landing-note stale-note">The latest player-data refresh failed, so these projections may be out of date.</p>' : "";
  return `<div class="landing"><div class="subhead"><h2>Tonight's top projected scorers</h2><span>${escapeHTML(dayLabel(slate.games[0].tipoff))}</span></div><ol class="landing-list">${rows}</ol>${stale}<p class="landing-note">Projected points with an 80% range, assuming each team's usual rotation; check injury news. Pick a player for the full profile, or search for anyone, current or retired.</p></div>`;
}

export async function loadPlayersLanding() {
  const profile = $("profile");
  if (!profile.querySelector("[data-landing]") || playersLanding) return;
  playersLanding = (async () => {
    try {
      const slate = await loadSlate();
      if (!slate.games?.length) return;
      const scorers = await scorersForSlate(slate.games);
      // a profile may have opened meanwhile: only replace the untouched empty state
      if (!scorers.players.length || !profile.querySelector("[data-landing]")) return;
      profile.innerHTML = scorersHTML(slate, scorers);
    } catch { /* keep the plain empty state */ } finally {
      playersLanding = null;
    }
  })();
  return playersLanding;
}

// --- Matchup lab: tonight's games as one-tap picks ------------------------

export async function loadMatchupPicks(run) {
  const slot = $("matchup-picks");
  if (!slot || slot.dataset.loaded) return;
  try {
    const slate = await loadSlate();
    if (!slate.games?.length) return;
    slot.dataset.loaded = "1";
    const buttons = slate.games.map(game => {
      const favourite = game.home_win_prob >= 0.5 ? game.home : game.away;
      const pct = Math.round(Math.max(game.home_win_prob, 1 - game.home_win_prob) * 100);
      return `<button type="button" class="matchup-pick" data-away="${escapeHTML(game.away)}" data-home="${escapeHTML(game.home)}"><b>${escapeHTML(game.away)} @ ${escapeHTML(game.home)}</b><small>${started(game.tipoff) ? "Started" : escapeHTML(tipTime(game.tipoff))} · ${escapeHTML(favourite)} ${pct}%</small></button>`;
    }).join("");
    slot.innerHTML = `<h3>Tonight · ${escapeHTML(dayLabel(slate.games[0].tipoff))}</h3><div class="matchup-pick-grid">${buttons}</div>`;
    slot.hidden = false;
    slot.addEventListener("click", event => {
      const pick = event.target.closest(".matchup-pick");
      if (pick) run(pick.dataset.away, pick.dataset.home);
    });
  } catch { /* no picks: the form still works */ }
}
