// Tonight: the next slate on one screen. Win chances and rest come first
// (/league/tonight); each game's projected scorers and the model's last
// game day fill in afterwards, so the slate is readable as soon as it loads.
import { $, api, escapeHTML, fmt, surname } from "../core.js";
import { degradedNotice } from "../render.js";
import { registerPage, registerRetry, showPage } from "../router.js";
import { openMatchup } from "./matchup.js";

let tonightLoaded = false;
let tonightRequest = 0;
const easternDay = date => date.toLocaleDateString("en-CA", { timeZone: "America/New_York" });
const shortDate = (iso, options = { weekday: "short", month: "short", day: "numeric" }) =>
  new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, options);

function tags(game) {
  return [[game.away, game.away_b2b], [game.home, game.home_b2b]]
    .filter(([, b2b]) => b2b)
    .map(([team]) => `<span class="tonight-tag">${escapeHTML(team)} on a back-to-back</span>`)
    .join("");
}

// Tip-offs in the viewer's own time; a game on a different local day than the
// slate's first tip shows its weekday too (e.g. a late game seen from Europe).
const localDay = date => date.toLocaleDateString("en-CA");
function tipLabel(tipoff, firstTip) {
  const tip = new Date(tipoff);
  const time = tip.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  return localDay(tip) === localDay(firstTip) ? time : `${tip.toLocaleDateString(undefined, { weekday: "short" })} ${time}`;
}

function cardHTML(game, firstTip) {
  const homePct = Math.round(Number(game.home_win_prob) * 100), awayPct = 100 - homePct;
  const away = escapeHTML(game.away), home = escapeHTML(game.home);
  const started = new Date(game.tipoff) <= new Date();
  const tip = started ? `Started ${tipLabel(game.tipoff, firstTip)}` : tipLabel(game.tipoff, firstTip);
  const favourite = homePct >= 50 ? game.home : game.away;
  return `<article class="tonight-card" data-away="${away}" data-home="${home}" aria-label="${away} at ${home}, ${escapeHTML(tip)}: ${escapeHTML(favourite)} favoured, ${Math.max(homePct, awayPct)} percent">
    <header><span class="tonight-tip${started ? " started" : ""}">${escapeHTML(tip)}</span>${tags(game)}</header>
    <div class="tonight-teams">
      <div class="tonight-team${awayPct > 50 ? " fav" : ""}"><b>${away}</b><span>${awayPct}%</span></div>
      <span class="tonight-at" aria-hidden="true">@</span>
      <div class="tonight-team home${homePct >= 50 ? " fav" : ""}"><b>${home}</b><span>${homePct}%</span></div>
    </div>
    <i class="tonight-bar" style="--away:${awayPct}%" aria-hidden="true"></i>
    <div class="tonight-scorers"><p class="tonight-pending">Projecting scorers…</p></div>
    <button type="button" class="tonight-open" data-away="${away}" data-home="${home}">Full matchup →</button>
  </article>`;
}

function scorersHTML(data) {
  const side = team => {
    const players = team.players.slice(0, 2);
    const rows = players.map(player => {
      const range = player.interval_80 ? `<small>${fmt(player.interval_80[0], 0)}–${fmt(player.interval_80[1], 0)}</small>` : "";
      return `<li><span title="${escapeHTML(player.player)}">${escapeHTML(surname(player.player))}</span><b>${fmt(player.projected_points)}</b>${range}</li>`;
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

// How the model did on the last scored game day (wins, then points).
async function loadLastDay(request, season) {
  const query = `season=${encodeURIComponent(season)}`;
  const [wins, points] = await Promise.all([
    api(`/league/track-record?${query}`).catch(() => null),
    api(`/league/points-record?${query}`).catch(() => null),
  ]);
  const slot = $("tonight-last");
  if (request !== tonightRequest || !slot || !wins?.last_day) return;
  const day = wins.last_day;
  const parts = [`picked <b>${day.correct} of ${day.games}</b> winners`];
  if (points?.last_day?.date === day.date && points.last_day.mae != null) {
    parts.push(`points off by <b>${fmt(points.last_day.mae, 1)}</b> per player`);
  }
  slot.innerHTML = `<span>${escapeHTML(shortDate(day.date))}: the model ${parts.join(" · ")}</span><button type="button" class="link-button" data-page-link="pulse">Track record →</button>`;
  slot.hidden = false;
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
      <div class="tonight-last" id="tonight-last" hidden></div>
      <div class="tonight-grid">${games.map(game => cardHTML(game, firstTip)).join("")}</div>
      <p class="tonight-note" id="tonight-scorer-note">Pre-game win chances from team form, rest and home court; games stay here until they're over. Scorers: each team's two highest projections from its usual rotation (80% range in small type); no injury news is used, so check it before tip-off.</p>`;
    loadScorers(request);
    loadLastDay(request, data.season);
  } catch (error) {
    if (request !== tonightRequest) return;
    $("tonight-content").innerHTML = `<div class="panel empty-state"><div><h2>Tonight's slate unavailable</h2><p class="error">${escapeHTML(error.message)}</p><button class="btn" data-retry="tonight">Retry</button></div></div>`;
  }
}

$("tonight-content").addEventListener("click", event => {
  const open = event.target.closest(".tonight-open");
  if (open) return openMatchup(open.dataset.away, open.dataset.home);
  const link = event.target.closest("[data-page-link]");
  if (link) showPage(link.dataset.pageLink);
});

registerPage("tonight", loadTonight);
registerRetry("tonight", () => { tonightLoaded = false; loadTonight(); });
