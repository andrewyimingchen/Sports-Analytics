// Unit tests for Beat the model's pick store (node --test, in-memory localStorage).
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

const store = new Map();
globalThis.localStorage = {
  getItem: key => (store.has(key) ? store.get(key) : null),
  setItem: (key, value) => store.set(key, String(value)),
};
const { gameKey, loadPicks, resetPicksMemory, seasonOf, settlePicks, tally, togglePick, unsettledDays, voidStalePicks } = await import(
  "../../src/nba_insights/api/static/pages/picks.js"
);

beforeEach(() => { store.clear(); resetPicksMemory(); });

test("a pick toggles, switches sides, and keeps the model's shown pick", () => {
  const key = gameKey("2026-12-21", "NYK", "CLE");
  assert.equal(key, "2026-12-21|NYK@CLE");
  togglePick(key, "CLE", "NYK");
  assert.deepEqual([loadPicks()[key].pick, loadPicks()[key].model], ["CLE", "NYK"]);
  togglePick(key, "NYK", "NYK");
  assert.equal(loadPicks()[key].pick, "NYK");
  togglePick(key, "NYK", "NYK");
  assert.equal(loadPicks()[key], undefined);
});

test("settled picks never change; tally counts you and the model on the same games", () => {
  const a = gameKey("2026-12-19", "T1", "T2"), b = gameKey("2026-12-20", "T3", "T4");
  const c = gameKey("2026-12-20", "T5", "T6");
  togglePick(a, "T1", "T2");
  togglePick(b, "T4", "T4");
  togglePick(c, "T5", "T6");
  assert.deepEqual(unsettledDays(loadPicks()), ["2026-12-19", "2026-12-20"]);
  settlePicks([
    { day: "2026-12-19", away: "T1", home: "T2", winner: "T1" },
    { day: "2026-12-20", away: "T3", home: "T4", winner: "T4" },
    { day: "2026-12-20", away: "T9", home: "T8", winner: "T8" },  // not picked: ignored
  ]);
  togglePick(a, "T2", "T2");  // settled: can't be changed
  const picks = loadPicks();
  assert.equal(picks[a].pick, "T1");
  assert.deepEqual(tally(picks), { games: 2, you: 2, model: 1, streak: 2 });
  assert.deepEqual(tally(picks, "2026-12-20"), { games: 1, you: 1, model: 1, streak: 1 });
  assert.deepEqual(unsettledDays(picks), ["2026-12-20"]);  // c still waits
  settlePicks([{ day: "2026-12-20", away: "T5", home: "T6", winner: "T6" }]);
  assert.deepEqual(tally(loadPicks()), { games: 3, you: 2, model: 2, streak: 0 });
});

test("unreadable storage reads as no picks", () => {
  store.set("possession-lab-picks-v1", "{not json");
  assert.deepEqual(loadPicks(), {});
});

test("blocked storage keeps picks for the visit", () => {
  const original = globalThis.localStorage.setItem;
  globalThis.localStorage.setItem = () => { throw new Error("QuotaExceededError"); };
  try {
    togglePick("2026-12-21|A@B", "B", "A");
    assert.equal(loadPicks()["2026-12-21|A@B"].pick, "B");
  } finally {
    globalThis.localStorage.setItem = original;
  }
});

test("seasons from dates, and picks that can no longer settle are set aside", () => {
  assert.equal(seasonOf("2026-12-21"), "2026-27");
  assert.equal(seasonOf("2027-04-12"), "2026-27");
  assert.equal(seasonOf("2027-10-20"), "2027-28");
  assert.equal(seasonOf("2099-11-01"), "2099-00");
  togglePick("2027-04-10|A@B", "A", "B");  // postponed: never final
  togglePick("2027-04-13|C@D", "C", "D");  // recent: still waits
  voidStalePicks("2026-27", "2027-04-14");
  const picks = loadPicks();
  assert.equal(picks["2027-04-10|A@B"].void, true);
  assert.equal(picks["2027-04-13|C@D"].void, undefined);
  assert.deepEqual(unsettledDays(picks), ["2027-04-13"]);
  assert.equal(tally(picks).games, 0);
});

test("a second tab's picks are never overwritten", () => {
  togglePick("2026-12-21|A@B", "A", "B");  // this tab
  const other = JSON.parse(store.get("possession-lab-picks-v1"));
  other["2026-12-21|C@D"] = { pick: "C", model: "D", at: "x" };  // another tab writes
  store.set("possession-lab-picks-v1", JSON.stringify(other));
  togglePick("2026-12-21|E@F", "E", "F");  // this tab again
  assert.deepEqual(Object.keys(loadPicks()).sort(), ["2026-12-21|A@B", "2026-12-21|C@D", "2026-12-21|E@F"]);
});
