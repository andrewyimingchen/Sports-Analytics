// Beat the model: the viewer's own winner picks, kept in this browser only
// (nothing is sent to the server). Each pick stores the model's pick as shown
// when it was made, so "you vs the model" is always counted on the same games.
const PICKS_KEY = "possession-lab-picks-v1";

/** One game: its US Eastern date plus the matchup, e.g. "2026-12-21|NYK@CLE". */
export const gameKey = (day, away, home) => `${day}|${away}@${home}`;

// Only when storage refuses a write (blocked, full) do picks live in memory
// for the visit; otherwise storage is the one source, read fresh each time,
// so two open tabs never overwrite each other's picks.
let memory = null;

export function loadPicks() {
  if (memory) return structuredClone(memory);
  try { return JSON.parse(localStorage.getItem(PICKS_KEY)) || {}; } catch { return {}; }
}

function savePicks(picks) {
  try {
    localStorage.setItem(PICKS_KEY, JSON.stringify(picks));
    memory = null;
  } catch {
    memory = structuredClone(picks);
  }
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
  .filter(([, pick]) => !pick.winner && !pick.void).map(([key]) => key.slice(0, 10)))].sort();

/** The NBA season a US Eastern game date belongs to, e.g. 2026-12-21 -> "2026-27". */
export function seasonOf(day) {
  const year = Number(day.slice(0, 4)), start = Number(day.slice(5, 7)) >= 8 ? year : year - 1;
  return `${start}-${String((start + 1) % 100).padStart(2, "0")}`;
}

// a pick whose game still has no final this long after its date (postponed,
// or missing from the schedule) is set aside instead of re-checked forever
const VOID_AFTER_DAYS = 3;

/** After *season*'s schedule was read: void its picks that can no longer settle. */
export function voidStalePicks(season, today) {
  const picks = loadPicks();
  const cutoff = new Date(`${today}T12:00:00Z`).getTime() - VOID_AFTER_DAYS * 86400000;
  let changed = false;
  for (const [key, pick] of Object.entries(picks)) {
    const day = key.slice(0, 10);
    if (!pick.winner && !pick.void && seasonOf(day) === season && new Date(`${day}T12:00:00Z`).getTime() < cutoff) {
      pick.void = true;
      changed = true;
    }
  }
  if (changed) savePicks(picks);
  return picks;
}
