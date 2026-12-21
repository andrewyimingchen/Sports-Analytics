// League pulse: leaders, team form, landscape, next games.
import { $, api, escapeHTML, fmt, surname } from "../core.js";
import { degradedNotice } from "../render.js";
import { loadMeta } from "../meta.js";
import { registerPage, registerRetry } from "../router.js";
import { openPlayerProfile } from "./profile.js";
import { openTeamRoom } from "./teams.js";
import { openMatchup } from "./matchup.js";

let pulseLoaded = false;
let pulseData = null;
let pulseRequest = 0; // only the newest season request may render
const leaderLabels = {points:"Points",assists:"Assists",rebounds:"Rebounds",threes:"Threes",net_rating:"Net rating",clutch_net:"Clutch net"};
const leaderStats = {points:"PTS",assists:"AST",rebounds:"REB",threes:"FG3M",net_rating:"NET_RATING",clutch_net:"CLUTCH_NET_RATING"};
// Projected top scorer per team on each card, filled in after the slate
// renders (four requests at a time). Optional: a failed projection leaves
// the card as it was. The endpoint picks the rotation by minutes, then sorts
// by projected points, so ask for the whole top five and take the first.
function updateScorerNote(staleAsOf) {
  const slate = document.querySelector("#pulse-content .pulse-slate");
  if (!slate) return;
  let note = slate.querySelector(".slate-scorer-note");
  if (!note) {
    note = document.createElement("p");
    note.className = "slate-scorer-note";
    slate.append(note);
  }
  const stale = staleAsOf ? ` Player data is from ${escapeHTML(new Date(staleAsOf).toLocaleDateString(undefined, { month:"short", day:"numeric" }))}: the latest refresh failed.` : "";
  note.classList.toggle("stale-note", Boolean(staleAsOf));
  note.innerHTML = `Bottom line: each team's projected top scorer (points), assuming the usual rotation.${stale}`;
}
async function loadSlateScorers(request) {
  const cards = [...document.querySelectorAll("#pulse-content .slate-card")];
  let next = 0, staleAsOf = null;
  const worker = async () => {
    while (next < cards.length) {
      const card = cards[next++];
      try {
        const params = new URLSearchParams({ home: card.dataset.home, away: card.dataset.away, top: "5" });
        const data = await api(`/predict/matchup-players?${params}`);
        if (request !== pulseRequest) return;
        const [away, home] = [data.away.players[0], data.home.players[0]];
        if (!away && !home) continue;
        const part = player => player ? `${escapeHTML(surname(player.player))} ${fmt(player.projected_points)}` : "—";
        const spoken = [[data.away.team, away], [data.home.team, home]].filter(([, player]) => player)
          .map(([team, player]) => `${escapeHTML(player.player)} ${fmt(player.projected_points)} points for ${escapeHTML(team)}`).join(", ");
        card.insertAdjacentHTML("beforeend", `<span class="slate-scorers" aria-label="Projected top scorers: ${spoken}">${part(away)} · ${part(home)}</span>`);
        if (data.stale && !staleAsOf) staleAsOf = data.data_as_of;
        updateScorerNote(staleAsOf); // shown with the first line, stale warning as soon as it applies
      } catch { /* the card keeps its win chances */ }
    }
  };
  await Promise.all(Array.from({ length: Math.min(4, cards.length) }, worker));
}
// How the model's logged pre-game picks turned out (/league/track-record).
// Optional: on any failure, or before anything has been scored, the slot stays empty.
const TRACK_STALE_MS = 36 * 3600 * 1000;
function trackDate(date, options = { month: "short", day: "numeric" }) {
  return new Date(`${date}T12:00:00`).toLocaleDateString(undefined, options);
}
function trackPick(game) {
  const home = game.home_win_prob >= 0.5;
  const pct = Math.round((home ? game.home_win_prob : 1 - game.home_win_prob) * 100);
  const score = game.away_score == null ? "" : `${escapeHTML(game.away)} ${game.away_score}–${game.home_score} ${escapeHTML(game.home)}`;
  const team = escapeHTML(home ? game.home : game.away);
  return `<li class="${game.correct ? "hit" : "miss"}"><span class="track-mark" aria-hidden="true">${game.correct ? "✓" : "✗"}</span><span class="visually-hidden">${game.correct ? "Right:" : "Missed:"}</span> <b>${team}</b> ${pct}%<small>${score}</small></li>`;
}
// The points model's logged projections against box scores (/league/points-record).
// Two windows over the same players (e.g. the first days of tracking) would
// show the same number twice; the longer one is left out until they differ.
const sameSample = (a, b) => a?.players != null && a.players === b?.players && a.mae === b?.mae;

function pointsRecordHTML(points) {
  if (!points?.last_day) return "";
  const day = points.last_day;
  const tile = (summary, label) => summary.mae == null ? "" : `<div><b>±${fmt(summary.mae, 1)}</b><span>${label}${summary.baseline_mae == null ? "" : ` · 10-game avg ±${fmt(summary.baseline_mae, 1)}`}</span></div>`;
  const season = points.season_to_date;
  const facts = [];
  if (season.within_80 != null) facts.push(`${fmt(season.within_80 * 100, 0)}% of results inside the 80% range`);
  if (season.bias != null) facts.push(Math.abs(season.bias) < 0.5 ? "no lean high or low" : `projections run ${fmt(Math.abs(season.bias), 1)} points ${season.bias > 0 ? "high" : "low"}`);
  if (points.did_not_play) facts.push(`${points.did_not_play} projected rotation players didn't play`);
  const misses = day.results.slice(0, 3).map(player => `${escapeHTML(surname(player.player))} ${fmt(player.projected_points, 1)} → ${player.points}`).join(" · ");
  const notices = [];
  const lastLogged = points.last_logged_at ? new Date(points.last_logged_at) : null;
  if (points.current_season && lastLogged && Date.now() - lastLogged.getTime() > TRACK_STALE_MS) {
    notices.push(`No projection logged since ${lastLogged.toLocaleDateString(undefined, { month: "short", day: "numeric" })}, so later games aren't scored.`);
  }
  if (points.stale && points.data_as_of) notices.push(`Box scores are from ${new Date(points.data_as_of).toLocaleDateString(undefined, { month: "short", day: "numeric" })}: the latest refresh failed.`);
  if (points.results_pending) notices.push(`${points.results_pending} finished ${points.results_pending === 1 ? "game isn't" : "games aren't"} in the box scores yet.`);
  return `<div class="track-points">
      <h3>Points projections <small>Mean miss per player</small></h3>
      <div class="track-stats">
        ${tile(day, escapeHTML(trackDate(day.date, { weekday: "short", month: "short", day: "numeric" })))}
        ${sameSample(points.recent, day) ? "" : tile(points.recent, `Last ${points.recent.days} days`)}
        ${sameSample(season, points.recent) || sameSample(season, day) ? "" : tile(season, `Since ${escapeHTML(trackDate(points.since))}`)}
      </div>
      <p class="track-note">${escapeHTML(facts.join(" · "))}${misses ? `<br>Biggest misses ${escapeHTML(trackDate(day.date))}: ${misses}` : ""}</p>
      ${notices.map(text => `<p class="track-note stale-note">${escapeHTML(text)}</p>`).join("")}
      <p class="track-note">${escapeHTML(points.note)}</p>
    </div>`;
}
async function loadTrackRecord(request, season) {
  try {
    const query = `season=${encodeURIComponent(season)}`;
    const pointsRequest = api(`/league/points-record?${query}`).catch(() => null); // optional block
    const data = await api(`/league/track-record?${query}`);
    const slot = document.querySelector("#pulse-content .track-record-slot");
    if (request !== pulseRequest || !slot) return;
    const gaps = (data.missed_days || []).map(run => run.label).join("; ");
    if (!data.last_day) {
      // nothing scored yet, but say why when the tracker was down
      if (gaps) slot.innerHTML = `<section class="track-record" aria-labelledby="track-record-title"><h2 id="track-record-title">Model track record <small>Pre-game picks vs results</small></h2><p class="track-note stale-note">No picks were logged for ${escapeHTML(gaps)}: the tracker wasn't running, so no game is scored yet.</p></section>`;
      return;
    }
    const pct = summary => summary.accuracy == null ? "" : ` · ${fmt(summary.accuracy * 100, 0)}%`;
    const stat = (summary, label) => `<div><b>${summary.correct}/${summary.games}</b><span>${label}${pct(summary)}</span></div>`;
    const day = data.last_day;
    const lastLogged = data.last_logged_at ? new Date(data.last_logged_at) : null;
    const notices = [];
    if (data.current_season && lastLogged && Date.now() - lastLogged.getTime() > TRACK_STALE_MS) {
      notices.push(`No prediction logged since ${lastLogged.toLocaleDateString(undefined, { month: "short", day: "numeric" })}, so later games aren't scored.`);
    }
    if (data.results_pending) {
      const asOf = data.schedule_as_of ? ` (schedule from ${new Date(data.schedule_as_of).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })})` : "";
      notices.push(`${data.results_pending} recent ${data.results_pending === 1 ? "game has" : "games have"} no final score yet${asOf}, so ${data.results_pending === 1 ? "it isn't" : "they aren't"} scored.`);
    }
    const stale = notices.map(text => `<p class="track-note stale-note">${escapeHTML(text)}</p>`).join("");
    const skipped = data.logged_too_early
      ? ` ${data.logged_too_early} finished games are left out: their last prediction was logged more than ${fmt(data.max_lead_hours, 0)} hours before tip-off${gaps ? ` (the tracker wasn't running: ${escapeHTML(gaps)})` : ""}.`
      : gaps ? ` No picks were logged for ${escapeHTML(gaps)}: the tracker wasn't running.` : "";
    slot.innerHTML = `<section class="track-record" aria-labelledby="track-record-title">
      <h2 id="track-record-title">Model track record <small>Pre-game picks vs results</small></h2>
      <div class="track-stats">
        ${stat(day, escapeHTML(trackDate(day.date, { weekday: "short", month: "short", day: "numeric" })))}
        ${stat(data.recent, `Last ${data.recent.days} days`)}
        ${stat(data.season_to_date, `Since ${escapeHTML(trackDate(data.since))}`)}
      </div>
      <details class="track-games-fold"><summary>Every pick on ${escapeHTML(trackDate(day.date))}</summary><ul class="track-games" aria-label="Picks on ${escapeHTML(trackDate(day.date))}">${day.results.map(trackPick).join("")}</ul></details>
      ${stale}<p class="track-note">${escapeHTML(data.note)}${escapeHTML(skipped)}</p>
      <div class="track-points-slot"></div>
    </section>`;
    // filled in on its own: a slow points request never holds back the win record
    const points = await pointsRequest;
    const pointsSlot = slot.querySelector(".track-points-slot");
    if (request === pulseRequest && pointsSlot) pointsSlot.innerHTML = pointsRecordHTML(points);
  } catch { /* the rest of the pulse page stands on its own */ }
}
// Offense (x) vs defense (y, better up) per team. Narrow screens get their
// own viewBox so text stays legible; labels are placed greedily (above,
// below, right, left) and skipped when every spot collides; each dot keeps
// a tooltip with the numbers either way.
function landscapeSVG(teams) {
  const narrow = window.innerWidth < 640;
  const W = narrow ? 360 : 700, H = narrow ? 400 : 380, pad = narrow ? 26 : 40, r = narrow ? 5 : 7, font = 12;
  const ortg = teams.map(team => Number(team.form_ortg)), drtg = teams.map(team => Number(team.form_drtg));
  const [minO, maxO, minD, maxD] = [Math.min(...ortg), Math.max(...ortg), Math.min(...drtg), Math.max(...drtg)];
  const mean = values => values.reduce((sum, value) => sum + value, 0) / values.length;
  const x = value => pad + (value - minO) / (maxO - minO || 1) * (W - 2 * pad);
  const y = value => pad + (value - minD) / (maxD - minD || 1) * (H - 2 * pad);
  const points = teams.map(team => ({ team: String(team.team), o: Number(team.form_ortg), d: Number(team.form_drtg) }))
    .map(point => ({ ...point, cx: x(point.o), cy: y(point.d) }));
  const boxes = points.map(point => [point.cx - r, point.cy - r, point.cx + r, point.cy + r]);
  const overlaps = box => boxes.some(other => box[0] < other[2] && box[2] > other[0] && box[1] < other[3] && box[3] > other[1]);
  const labels = points.map(point => {
    const width = point.team.length * font * 0.62;
    const spots = [
      [point.cx, point.cy - r - 4, "middle"], [point.cx, point.cy + r + font + 1, "middle"],
      [point.cx + r + 4, point.cy + font / 3, "start"], [point.cx - r - 4, point.cy + font / 3, "end"],
    ];
    for (const [lx, ly, anchor] of spots) {
      const left = anchor === "middle" ? lx - width / 2 : anchor === "start" ? lx : lx - width;
      const box = [left - 1, ly - font + 2, left + width + 1, ly + 2];
      if (box[0] < 2 || box[2] > W - 2 || box[1] < 2 || box[3] > H - 2 || overlaps(box)) continue;
      boxes.push(box);
      return `<text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="${anchor}" fill="#f4f1ea" font-size="${font}">${escapeHTML(point.team)}</text>`;
    }
    return "";
  }).join("");
  const dots = points.map(point => `<circle cx="${point.cx.toFixed(1)}" cy="${point.cy.toFixed(1)}" r="${r}" fill="#ff5c35"><title>${escapeHTML(point.team)}: offense ${fmt(point.o, 1)}, defense ${fmt(point.d, 1)}</title></circle>`).join("");
  const ax = x(mean(ortg)).toFixed(1), ay = y(mean(drtg)).toFixed(1);
  return `<svg class="landscape" viewBox="0 0 ${W} ${H}" role="img" aria-label="Team offense versus defense: offensive rating left to right, defensive rating with better defense at the top; lines mark the league average."><line x1="${ax}" y1="${pad / 2}" x2="${ax}" y2="${H - pad / 2}" stroke="#343c46"/><line x1="${pad / 2}" y1="${ay}" x2="${W - pad / 2}" y2="${ay}" stroke="#343c46"/>${dots}${labels}</svg>`;
}
async function loadPulse() {
  if (pulseLoaded) return;
  const request = ++pulseRequest;
  try {
    await loadMeta();
    const data = await api(`/league/pulse?season=${encodeURIComponent($("pulse-season").value)}`);
    if (request !== pulseRequest) return; // a later season pick superseded this response
    pulseData = data;
    pulseLoaded = true;
    const cards = Object.entries(pulseData.leaders).map(([key,rows]) => {
      const stat = leaderStats[key];
      return `<article class="leader-card${key === Object.keys(pulseData.leaders)[0] ? " selected" : ""}" id="leader-${escapeHTML(key)}" role="tabpanel" aria-labelledby="leader-tab-${escapeHTML(key)}"><h2 class="leader-title">${leaderLabels[key] || escapeHTML(key)}<span>${rows.length ? `TOP ${rows.length}` : "No qualifiers"}</span></h2>${rows.map((row,index) => {
        const name=`${escapeHTML(row.PLAYER_NAME)}<small>${escapeHTML(row.TEAM_ABBREVIATION || "—")}</small>`;
        const player=row.PLAYER_ID!=null?`<button class="leader-name entity-link" data-player-id="${Number(row.PLAYER_ID)}" data-player-name="${escapeHTML(row.PLAYER_NAME)}">${name}</button>`:`<span class="leader-name">${name}</span>`;
        return `<div class="leader-row"><span class="leader-rank">0${index+1}</span>${player}<b class="leader-value">${stat.includes("RATING") && Number(row[stat]) > 0 ? "+" : ""}${fmt(row[stat])}</b></div>`;
      }).join("")}</article>`;
    }).join("");
    const teams = pulseData.team_form || [];
    const maxNet = Math.max(1, ...teams.map(team => Math.abs(Number(team.form_net) || 0)));
    const formRows = teams.map(team => {
      const net = Number(team.form_net) || 0, width = Math.max(3, Math.abs(net) / maxNet * 100);
      return `<div class="team-form-row"><button class="entity-link" data-team="${escapeHTML(team.team)}"><b>${escapeHTML(team.team)}</b></button><div class="net-bar"><i class="${net < 0 ? "negative" : ""}" style="width:${width}%"></i></div><span>${net >= 0 ? "+" : ""}${fmt(net)}</span><span>${fmt((Number(team.form_win_pct)||0)*100,0)}%</span><span>${team.elo==null?"—":fmt(team.elo,0)}</span></div>`;
    }).join("");
    const landscapeTeams=teams.filter(team=>team.form_ortg!=null&&team.form_drtg!=null);
    const landscape=landscapeTeams.length?`<section class="form-board"><div class="form-board-head"><h2>League landscape</h2><span>OFFENSE → · DEFENSE BETTER ↑ · LINES AT LEAGUE AVERAGE</span></div>${landscapeSVG(landscapeTeams)}</section>`:"";
    const games = pulseData.next_slate || [];
    const slate = games.length ? `
      <section class="pulse-slate">
        <h2>Next games <small>Projected win chances</small></h2>
        <div class="game-strip" tabindex="0" role="region" aria-label="Upcoming matchups and projected win probabilities">
          ${games.map(game => {
            const away = escapeHTML(game.away), home = escapeHTML(game.home);
            const homePct = Math.round(Number(game.home_win_prob) * 100);
            const tip = new Date(game.tipoff).toLocaleString(undefined, {
              month:"short", day:"numeric", hour:"numeric", minute:"2-digit",
            });
            return `<button class="slate-card" data-away="${away}" data-home="${home}">
              <span>${tip}</span>
              <b>${away} <small>@</small> ${home}</b>
              <span>${100-homePct}% <i style="--away:${100-homePct}%"></i> ${homePct}%</span>
            </button>`;
          }).join("")}
        </div>
      </section>` : "";
    const cutoff=teams.map(team=>team.last_game_date).filter(Boolean).sort().at(-1);
    const cutoffLabel=cutoff?new Date(cutoff).toLocaleDateString(undefined,{year:"numeric",month:"short",day:"numeric"}):"date unavailable";
    $("pulse-context").innerHTML=`<span><b>${escapeHTML(pulseData.minimum_games)}</b> games minimum</span><span>Team form through <b>${escapeHTML(cutoffLabel)}</b></span>`;
    $("pulse-content").innerHTML = `${degradedNotice(pulseData.degraded)}${slate}<div class="track-record-slot"></div><div class="leader-tabs" role="tablist" aria-label="Leaderboards">${Object.keys(pulseData.leaders).map((key, index) => `<button type="button" role="tab" id="leader-tab-${escapeHTML(key)}" aria-controls="leader-${escapeHTML(key)}" aria-selected="${index === 0}" tabindex="${index === 0 ? 0 : -1}">${leaderLabels[key] || escapeHTML(key)}</button>`).join("")}</div><div class="leader-grid">${cards}</div><section class="form-board"><div class="form-board-head"><h2>Team form index</h2><span>NET · WIN% · ELO</span></div><div class="team-form-list">${formRows}</div></section>${landscape}`;
    if (games.length) loadSlateScorers(request);
    loadTrackRecord(request, $("pulse-season").value);
  } catch (error) { if (request !== pulseRequest) return; $("pulse-content").innerHTML = `<div class="panel empty-state"><div><h2>League pulse unavailable</h2><p class="error">${escapeHTML(error.message)}</p><button class="btn" data-retry="pulse">Retry league data</button></div></div>`; }
}
$("pulse-season").addEventListener("change",()=>{pulseLoaded=false;$("pulse-content").innerHTML='<div class="panel empty-state"><div class="loading">LOADING HISTORICAL PULSE…</div></div>';loadPulse();});

$("pulse-content").addEventListener("click",event=>{
  const player=event.target.closest("[data-player-id]");
  if(player){openPlayerProfile(Number(player.dataset.playerId),player.dataset.playerName);return;}
  const team=event.target.closest("[data-team]");
  if(team){openTeamRoom(team.dataset.team);return;}
  const game=event.target.closest("[data-away][data-home]");
  if(game)openMatchup(game.dataset.away,game.dataset.home);
});

/** Team abbreviations from the loaded pulse, if any. */
export const pulseTeams = () => pulseData?.team_form?.map(row => row.team);

// Phone leaderboards: one card at a time behind a tab row (CSS shows every
// card on wider screens). Arrow keys move between tabs.
function selectLeader(tab, focus = false) {
  const list = tab.closest(".leader-tabs");
  list.querySelectorAll('[role="tab"]').forEach(other => {
    const selected = other === tab;
    other.setAttribute("aria-selected", String(selected));
    other.tabIndex = selected ? 0 : -1;
    document.getElementById(other.getAttribute("aria-controls"))?.classList.toggle("selected", selected);
  });
  if (focus) tab.focus();
}
$("pulse-content").addEventListener("click", event => {
  const tab = event.target.closest('.leader-tabs [role="tab"]');
  if (tab) selectLeader(tab);
});
$("pulse-content").addEventListener("keydown", event => {
  const tab = event.target.closest('.leader-tabs [role="tab"]');
  if (!tab || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  const tabs = [...tab.parentElement.children], index = tabs.indexOf(tab);
  const next = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1 }[event.key];
  event.preventDefault();
  selectLeader(tabs[(next + tabs.length) % tabs.length], true);
});
registerPage("pulse", loadPulse);
registerRetry("pulse", () => { pulseLoaded = false; loadPulse(); });
