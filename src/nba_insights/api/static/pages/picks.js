// Beat the model: the viewer's own winner picks, kept in this browser only
// (nothing is sent to the server). Each pick stores the model's pick as shown
// when it was made, so "you vs the model" is always counted on the same games.
const PICKS_KEY = "possession-lab-picks-v1";

/** One game: its US Eastern date plus the matchup, e.g. "2026-12-21|NYK@CLE". */
export const gameKey = (day, away, home) => `${day}|${away}@${home}`;

// The last picks written this visit: when storage refuses a write (blocked,
// full), picks still last the visit instead of vanishing.
let memory = null;

export function loadPicks() {
  if (memory) return structuredClone(memory);
  try { return JSON.parse(localStorage.getItem(PICKS_KEY)) || {}; } catch { return {}; }
}

function savePicks(picks) {
  memory = structuredClone(picks);
  try { localStorage.setItem(PICKS_KEY, JSON.stringify(picks)); } catch { /* kept in memory for the visit */ }
}

/** Forget the in-memory copy (tests; a new visit starts from storage). */
export function resetPicksMemory() { memory = null; }

/** Pick *team* (or clear the pick when it is already chosen). Settled games never change. */
export function togglePick(key, team, modelPick) {
  const picks = loadPicks();
  if (picks[key]?.winner) return picks;
  if (picks[key]?.pick === team) delete picks[key];
  else picks[key] = { pick: team, model: modelPick, at: new Date().toISOString() };
  savePicks(picks);
  return picks;
}

/** Settle picks against finals: [{ day, away, home, winner }]. */
export function settlePicks(finals) {
  const picks = loadPicks();
  let changed = false;
  for (const game of finals) {
    const pick = picks[gameKey(game.day, game.away, game.home)];
    if (pick && !pick.winner && game.winner) { pick.winner = game.winner; changed = true; }
  }
  if (changed) savePicks(picks);
  return picks;
}

/** Settled picks (optionally one day's): your record, the model's on the same games, your streak. */
export function tally(picks, day = null) {
  const settled = Object.entries(picks)
    .filter(([key, pick]) => pick.winner && (!day || key.startsWith(`${day}|`)))
    .sort(([a, x], [b, y]) => (a.slice(0, 10) + x.at).localeCompare(b.slice(0, 10) + y.at));
  let streak = 0;
  for (const [, pick] of [...settled].reverse()) {
    if (pick.pick !== pick.winner) break;
    streak += 1;
  }
  return {
    games: settled.length,
    you: settled.filter(([, pick]) => pick.pick === pick.winner).length,
    model: settled.filter(([, pick]) => pick.model === pick.winner).length,
    streak,
  };
}

/** Days with picks still waiting for a result, oldest first. */
export const unsettledDays = picks => [...new Set(Object.entries(picks)
  .filter(([, pick]) => !pick.winner).map(([key]) => key.slice(0, 10)))].sort();
