// Tonight: the next slate on one screen. Win chances and rest come first
// (/league/tonight); each game's projected scorers and the model's last
// game day fill in afterwards, so the slate is readable as soon as it loads.
import { $, api, countUp, escapeHTML, fmt, surname, easternDay } from "../core.js";
import { gameKey, loadPicks, seasonOf, settlePicks, tally, togglePick, unsettledDays, voidStalePicks } from "./picks.js";
import { degradedNotice, rangeBar } from "../render.js";
import { registerPage, registerRetry, showPage } from "../router.js";
import { openMatchup } from "./matchup.js";

let tonightLoaded = false;
let tonightRequest = 0;
const shortDate = (iso, options = { weekday: "short", month: "short", day: "numeric" }) =>
  new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, options);

function tags(game) {
  return [[game.away, game.away_b2b], [game.home, game.home_b2b]]
    .filter(([, b2b]) => b2b)
    .map(([team]) => `<span class="tonight-tag">${escapeHTML(team)} on a back-to-back</span>`)
    .join("");
}

// The league's own injury report index (a link only; the app shows nothing from it).
export const injuryReportURL = season => `https://official.nba.com/nba-injury-report-${encodeURIComponent(season)}-season/`;
// surnames longer than this get a smaller font rather than an ellipsis
const LONG_NAME = 11;

// Tip-offs in the viewer's own time; a game on a different local day than the
// slate's first tip shows its weekday too (e.g. a late game seen from Europe).
const localDay = date => date.toLocaleDateString("en-CA");
function tipLabel(tipoff, firstTip) {
  const tip = new Date(tipoff);
  const time = tip.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  return localDay(tip) === localDay(firstTip) ? time : `${tip.toLocaleDateString(undefined, { weekday: "short" })} ${time}`;
}

// Why the model leans the way it does: each chip is a group's share, in
// percentage points, of the win chance's distance from an even game.
export function whyHTML(game) {
  const chips = (game.why || []).slice(0, 4);
  if (!chips.length) return "";
  const items = chips.map(chip => {
    const side = chip.favors === game.home ? "home" : "away";
    const points = Math.round(Math.abs(chip.points));
    return `<li class="why-chip why-${side}">${escapeHTML(chip.label)} <b>${escapeHTML(chip.favors)} +${points}</b></li>`;
  }).join("");
  return `<ul class="tonight-why" aria-label="Why: percentage points each factor adds">${items}</ul>`;
}

// The model's pick from the exact probability (as the recap judges it), not
// the rounded percentage shown.
const modelPick = game => (Number(game.home_win_prob) >= 0.5 ? game.home : game.away);

// Beat the model: each team block is a button that picks it, until tip-off.
const cardKey = game => gameKey(easternDay(new Date(game.tipoff)), game.away, game.home);
function teamButton(game, team, pct, fav, home, started) {
  const pick = loadPicks()[cardKey(game)]?.pick;
  const picked = pick === team;
  const label = `${team} ${pct} percent${picked ? ", your pick" : ""}${started ? "" : picked ? ". Tap to clear" : ". Tap to pick"}`;
  return `<button type="button" class="tonight-team${home ? " home" : ""}${fav ? " fav" : ""}${picked ? " picked" : ""}" data-pick="${escapeHTML(team)}" aria-pressed="${picked}" aria-label="${escapeHTML(label)}"${started ? " disabled" : ""}><b>${escapeHTML(team)}</b><span data-count="${pct}">${pct}%</span>${picked ? '<small class="pick-label">Your pick</small>' : ""}</button>`;
}

function cardHTML(game, firstTip) {
  const homePct = Math.round(Number(game.home_win_prob) * 100), awayPct = 100 - homePct;
  const away = escapeHTML(game.away), home = escapeHTML(game.home);
  const started = new Date(game.tipoff) <= new Date();
  const tip = started ? `Started ${tipLabel(game.tipoff, firstTip)}` : tipLabel(game.tipoff, firstTip);
  const favourite = modelPick(game);
  return `<article class="tonight-card" data-away="${away}" data-home="${home}" data-key="${escapeHTML(cardKey(game))}" data-model="${escapeHTML(modelPick(game))}" data-tip="${escapeHTML(game.tipoff)}" aria-label="${away} at ${home}, ${escapeHTML(tip)}: ${escapeHTML(favourite)} favoured, ${Math.max(homePct, awayPct)} percent">
    <header><span class="tonight-tip${started ? " started" : ""}">${escapeHTML(tip)}</span>${tags(game)}</header>
    <div class="tonight-teams">
      ${teamButton(game, game.away, awayPct, favourite === game.away, false, started)}
      <span class="tonight-at" aria-hidden="true">@</span>
      ${teamButton(game, game.home, homePct, favourite === game.home, true, started)}
    </div>
    <i class="tonight-bar" style="--away:${awayPct}%" aria-hidden="true"></i>
    ${whyHTML(game)}
    <div class="tonight-scorers"><p class="tonight-pending">Projecting scorers…</p></div>
    <button type="button" class="tonight-open" data-away="${away}" data-home="${home}">Full matchup →</button>
  </article>`;
}

function scorersHTML(data) {
  const side = team => {
    const players = team.players.slice(0, 2);
    const rows = players.map(player => {
      const range = player.interval_80 ? `<small>${fmt(player.interval_80[0], 0)}–${fmt(player.interval_80[1], 0)}</small>` : "";
      return `<li><span title="${escapeHTML(player.player)}"${surname(player.player).length > LONG_NAME ? ' class="long-name"' : ""}>${escapeHTML(surname(player.player))}</span><b>${fmt(player.projected_points)}</b>${range}${rangeBar(player.interval_80, player.projected_points)}</li>`;
    }).join("");
    return `<div><h3>${escapeHTML(team.team)}</h3>${rows ? `<ul>${rows}</ul>` : '<p class="tonight-pending">No recent games</p>'}</div>`;
  };
  return `${side(data.away)}${side(data.home)}`;
}

// Projected scorers, four games at a time; a failure leaves a quiet note.
async function loadScorers(request) {
  const cards = [...document.querySelectorAll("#tonight-content .tonight-card")];
  let next = 0, staleAsOf = null;
  const worker = async () => {
    while (next < cards.length) {
      const card = cards[next++];
      const slot = card.querySelector(".tonight-scorers");
      try {
        const params = new URLSearchParams({ home: card.dataset.home, away: card.dataset.away, top: "5" });
        const data = await api(`/predict/matchup-players?${params}`);
        if (request !== tonightRequest) return;
        slot.innerHTML = scorersHTML(data);
        if (data.stale && !staleAsOf) {
          staleAsOf = data.data_as_of;
          const note = $("tonight-scorer-note");
          note.textContent = `Player data is from ${new Date(staleAsOf).toLocaleDateString(undefined, { month: "short", day: "numeric" })}: the latest refresh failed, so projections may be out of date.`;
          note.classList.add("stale-note");
        }
      } catch {
        if (request === tonightRequest) slot.innerHTML = '<p class="tonight-pending">Scorer projections unavailable</p>';
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(4, cards.length) }, worker));
}

// The latest scored game day's recap: each pick and headline scorer. Where
// it goes depends on the Eastern calendar: today's results ("Tonight so far";
// finished games leave the slate) lead the page; yesterday's lead it in the
// morning (before noon and the first tip) and sit folded below the slate
// later; anything older is labelled with its date, folded below.
const RECAP_LEAD_UNTIL_HOUR = 12;
const easternHour = date => Number(date.toLocaleString("en-US", { timeZone: "America/New_York", hour: "numeric", hourCycle: "h23" }));
const scoreLine = game => `${escapeHTML(game.away)} ${game.away_score}–${game.home_score} ${escapeHTML(game.home)}`;

export function recapPlacement(now, firstTip, date) {
  const today = easternDay(now);
  const yesterday = easternDay(new Date(now.getTime() - 24 * 3600 * 1000));
  if (date === today) return { title: "Tonight so far", lead: true };
  if (date === yesterday) {
    return { title: `Last night · ${shortDate(date)}`, lead: now < firstTip && easternHour(now) < RECAP_LEAD_UNTIL_HOUR };
  }
  return { title: `Last game day · ${shortDate(date)}`, lead: false };
}

// The recap shows this many games: wrong picks first (most confident first),
// then the closest finals; the rest wait behind Show all, in tip order.
const RECAP_SHOWN = 5;
export function notableGames(results, shown = RECAP_SHOWN) {
  const confidence = game => Math.abs(Number(game.home_win_prob) - 0.5);
  const margin = game => Math.abs(game.home_score - game.away_score);
  const ranked = [...results].sort((a, b) =>
    (a.correct - b.correct) || (a.correct ? margin(a) - margin(b) : confidence(b) - confidence(a)));
  return new Set(ranked.slice(0, shown).map(game => game.game_id));
}

export function recapHTML(day, points, title) {
  const summary = [`Picked <b>${day.correct} of ${day.games}</b> winners`];
  const mine = loadPicks();
  // counted on exactly the recap's games, so the day's verdict can't depend
  // on which request (recap or schedule) settled a pick first
  const shownKeys = new Set((day.results || []).map(game => gameKey(day.date, game.away, game.home)));
  const yours = tally(Object.fromEntries(Object.entries(mine).filter(([key]) => shownKeys.has(key))));
  const youLine = yours.games
    ? `<p class="recap-you">Beat the model: you <b>${yours.you} of ${yours.games}</b> · the model ${yours.model} of ${yours.games} on your games${yours.you > yours.model ? " — you won the day" : yours.you === yours.model ? " — a tie" : ""}</p>`
    : "";
  const players = points?.date === day.date ? points.results || [] : [];
  if (players.length && points.mae != null) summary.push(`points off by <b>${fmt(points.mae, 1)}</b> per player`);
  const results = day.results || [];
  const notable = notableGames(results);
  const rows = results.map((game, index) => {
    const yourPick = mine[gameKey(day.date, game.away, game.home)];
    const yourMark = yourPick?.winner
      ? `<span class="recap-yours ${yourPick.pick === yourPick.winner ? "hit" : "miss"}">you ${yourPick.pick === yourPick.winner ? "✓" : "✗"}</span>`
      : "";
    const pickHome = Number(game.home_win_prob) >= 0.5;
    const pick = pickHome ? game.home : game.away;
    const pct = Math.round(100 * (pickHome ? game.home_win_prob : 1 - game.home_win_prob));
    const star = players
      .filter(p => (p.team === game.home && p.opponent === game.away) || (p.team === game.away && p.opponent === game.home))
      .sort((a, b) => b.projected_points - a.projected_points)[0];
    const starText = star
      ? `<span class="recap-star">${escapeHTML(surname(star.player))} <b>${star.points}</b> <small>proj ${fmt(star.projected_points, 0)}</small></span>`
      : "";
    return `<li class="${game.correct ? "hit" : "miss"}"${notable.has(game.game_id) ? "" : " hidden data-extra"}><span class="recap-mark" style="--i:${index}" aria-label="${game.correct ? "pick right" : "pick wrong"}">${game.correct ? "✓" : "✗"}</span><span class="recap-score">${scoreLine(game)}</span><span class="recap-pick">${escapeHTML(pick)} ${pct}%${yourMark}</span>${starText}</li>`;
  }).join("");
  const surprises = [...players]
    .sort((a, b) => Math.abs(b.points - b.projected_points) - Math.abs(a.points - a.projected_points))
    .slice(0, 3)
    .map(p => `${escapeHTML(surname(p.player))} ${p.points} <small>(proj ${fmt(p.projected_points, 0)})</small>`);
  return `<header><h2>${escapeHTML(title)}</h2><p>${summary.join(" · ")}</p>${youLine}</header>
    <ul class="recap-games">${rows}</ul>
    ${results.length > notable.size ? `<button type="button" class="link-button recap-more" data-recap-all>Show all ${results.length} games</button>` : ""}
    ${surprises.length ? `<p class="recap-surprises">Biggest surprises: ${surprises.join(", ")}</p>` : ""}
    <button type="button" class="link-button" data-page-link="pulse">Full track record →</button>`;
}

async function loadRecap(request, season, firstTip) {
  const query = `season=${encodeURIComponent(season)}`;
  const [wins, points] = await Promise.all([
    api(`/league/track-record?${query}`).catch(() => null),
    api(`/league/points-record?${query}`).catch(() => null),
  ]);
  if (request !== tonightRequest || !wins?.last_day?.results?.length) return;
  const day = wins.last_day;
  settlePicks(day.results.map(game => ({ day: day.date, away: game.away, home: game.home, winner: game.home_win ? game.home : game.away })));
  renderBeatStrip();
  const { title, lead } = recapPlacement(new Date(), firstTip, day.date);
  const slot = $(lead ? "tonight-recap-top" : "tonight-recap-bottom");
  if (!slot) return;
  const body = recapHTML(day, points?.last_day, title);
  slot.innerHTML = lead
    ? `<section class="tonight-recap">${body}</section>`
    : `<details class="tonight-recap"><summary>${escapeHTML(title)}: ${day.correct} of ${day.games} picks right</summary>${body}</details>`;
  slot.hidden = false;
}

// The season line: your settled picks against the model's on the same games.
export function beatStripHTML(record, anyPicks) {
  if (!record.games) {
    return anyPicks
      ? '<p class="beat-strip">Beat the model: your picks are in; your record starts with the first final.</p>'
      : '<p class="beat-strip">Beat the model: tap a team on any game to pick the winner before tip-off. Your record against the model shows here.</p>';
  }
  const lead = record.you > record.model ? "you lead" : record.you < record.model ? "the model leads" : "level";
  return `<p class="beat-strip"><span>Beat the model</span> You <b>${record.you}/${record.games}</b> · Model <b>${record.model}/${record.games}</b> · ${lead}${record.streak > 1 ? ` · streak ${record.streak}` : ""}</p>`;
}

function renderBeatStrip() {
  const slot = $("beat-strip");
  if (!slot) return;
  const picks = loadPicks();
  slot.innerHTML = beatStripHTML(tally(picks), Object.keys(picks).length > 0);
}

// Picks from days the recap doesn't cover (missed mornings) settle against
// the schedule's finals; one request, only when such picks wait.
// Each pick settles against its own season's schedule (the last picks of a
// season still settle after the next one starts).
async function settleOlderPicks(request) {
  const today = easternDay(new Date());
  const seasons = [...new Set(unsettledDays(loadPicks()).filter(day => day < today).map(seasonOf))];
  for (const season of seasons) {
    const data = await api(`/games?season=${encodeURIComponent(season)}`).catch(() => null);
    if (request !== tonightRequest) return;
    if (!data?.games) continue;
    settlePicks(data.games.filter(game => game.STATUS === "Final" && game.WINNER)
      .map(game => ({ day: game.GAME_DATE, away: game.AWAY, home: game.HOME, winner: game.WINNER })));
    voidStalePicks(season, today);
  }
  if (seasons.length) renderBeatStrip();
}

async function loadTonight() {
  if (tonightLoaded) return;
  const request = ++tonightRequest;
  try {
    const data = await api("/league/tonight");
    if (request !== tonightRequest) return;
    tonightLoaded = true;
    const games = data.games || [];
    const isTonight = data.game_day && data.game_day === easternDay(new Date());
    $("tonight-title").textContent = isTonight || !games.length ? "Tonight." : "Next up.";
    const staleSince = data.stale && data.data_as_of
      ? new Date(data.data_as_of).toLocaleDateString(undefined, { month: "short", day: "numeric" })
      : null;
    if (!games.length) {
      $("tonight-summary").textContent = "";
      // only a clean, fresh answer may say there are no games
      const inconclusive = data.degraded?.length || staleSince;
      $("tonight-content").innerHTML = inconclusive
        ? `${degradedNotice(data.degraded)}<div class="panel empty-state"><div><h2>Tonight's slate unavailable</h2><p>${staleSince ? `The schedule and team data are from ${escapeHTML(staleSince)}: the latest refresh failed.` : "Win chances couldn't be computed right now."} Games may still be on.</p><button class="btn" data-retry="tonight">Retry</button></div></div>`
        : `<div class="panel empty-state"><div><h2>No games scheduled</h2><p>Nothing on the schedule yet. League pulse has standings, form and leaders.</p><button type="button" class="btn" data-page-link="pulse">Open League pulse</button></div></div>`;
      // your record still shows, and the last picks still settle
      if (Object.keys(loadPicks()).length) {
        $("tonight-content").insertAdjacentHTML("afterbegin", '<div id="beat-strip"></div>');
        renderBeatStrip();
        settleOlderPicks(request);
      }
      return;
    }
    const firstTip = new Date(games[0].tipoff);
    const first = firstTip.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
    const firstDate = firstTip.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
    $("tonight-summary").textContent = `${firstDate} · ${games.length} ${games.length === 1 ? "game" : "games"} · first tip ${first}`;
    const stale = staleSince
      ? `<p class="tonight-note stale-note">Team data is from ${escapeHTML(staleSince)}: the latest refresh failed, so win chances may be out of date.</p>`
      : "";
    $("tonight-content").innerHTML = `${degradedNotice(data.degraded)}${stale}
      <div id="beat-strip"></div>
      <div id="tonight-recap-top" hidden></div>
      <div class="tonight-grid">${games.map(game => cardHTML(game, firstTip)).join("")}</div>
      <p class="tonight-note" id="tonight-scorer-note">Pre-game win chances from team form, rest and home court; games stay here until they're over. Scorers: each team's two highest projections from its usual rotation (80% range in small type and as a bar on a 0–50 point scale); no injury news is used, so check the <a href="${injuryReportURL(data.season)}" target="_blank" rel="noopener">official injury report</a> before tip-off. Chips: percentage points each factor adds to the favorite's edge. Tap a team to make your own pick; picks stay in this browser.</p>
      <div id="tonight-recap-bottom" hidden></div>`;
    for (const number of document.querySelectorAll("#tonight-content [data-count]")) countUp(number, Number(number.dataset.count));
    renderBeatStrip();
    loadScorers(request);
    loadRecap(request, data.season, firstTip);
    settleOlderPicks(request);
  } catch (error) {
    if (request !== tonightRequest) return;
    $("tonight-content").innerHTML = `<div class="panel empty-state"><div><h2>Tonight's slate unavailable</h2><p class="error">${escapeHTML(error.message)}</p><button class="btn" data-retry="tonight">Retry</button></div></div>`;
  }
}

$("tonight-content").addEventListener("click", event => {
  const team = event.target.closest(".tonight-team[data-pick]");
  if (team && !team.disabled) {
    const card = team.closest(".tonight-card");
    // a page left open past tip-off: the game's picks lock now
    if (new Date(card.dataset.tip) <= new Date()) {
      for (const button of card.querySelectorAll(".tonight-team[data-pick]")) button.disabled = true;
      return;
    }
    togglePick(card.dataset.key, team.dataset.pick, card.dataset.model);
    const chosen = loadPicks()[card.dataset.key]?.pick;
    for (const button of card.querySelectorAll(".tonight-team[data-pick]")) {
      const picked = button.dataset.pick === chosen;
      button.classList.toggle("picked", picked);
      button.setAttribute("aria-pressed", String(picked));
      button.querySelector(".pick-label")?.remove();
      if (picked) button.insertAdjacentHTML("beforeend", '<small class="pick-label">Your pick</small>');
      const pct = button.querySelector("[data-count]").dataset.count;
      button.setAttribute("aria-label", `${button.dataset.pick} ${pct} percent${picked ? ", your pick. Tap to clear" : ". Tap to pick"}`);
    }
    renderBeatStrip();
    return;
  }
  const all = event.target.closest("[data-recap-all]");
  if (all) {
    all.closest(".tonight-recap").querySelectorAll(".recap-games [data-extra]").forEach(row => { row.hidden = false; });
    return all.remove();
  }
  const open = event.target.closest(".tonight-open");
  if (open) return openMatchup(open.dataset.away, open.dataset.home);
  const link = event.target.closest("[data-page-link]");
  if (link) showPage(link.dataset.pageLink);
});

registerPage("tonight", loadTonight);
registerRetry("tonight", () => { tonightLoaded = false; loadTonight(); });
