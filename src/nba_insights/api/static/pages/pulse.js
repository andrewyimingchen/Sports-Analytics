// League pulse: leaders, team form, landscape, next games.
import { $, api, escapeHTML, fmt } from "../core.js";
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
// "Jaren Jackson Jr." -> "Jackson": the surname fits a slate card
const NAME_SUFFIXES = new Set(["JR.", "JR", "SR.", "SR", "II", "III", "IV"]);
function surname(name) {
  const parts = String(name).trim().split(/\s+/);
  while (parts.length > 1 && NAME_SUFFIXES.has(parts.at(-1).toUpperCase())) parts.pop();
  return parts.length > 1 ? parts.slice(1).join(" ") : parts[0];
}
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
        ${tile(points.recent, `Last ${points.recent.days} days`)}
        ${tile(season, `Since ${escapeHTML(trackDate(points.since))}`)}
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
    if (request !== pulseRequest || !slot || !data.last_day) return;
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
    const skipped = data.logged_too_early ? ` ${data.logged_too_early} finished games are left out: their last prediction was logged more than ${fmt(data.max_lead_hours, 0)} hours before tip-off.` : "";
    slot.innerHTML = `<section class="track-record" aria-labelledby="track-record-title">
      <h2 id="track-record-title">Model track record <small>Pre-game picks vs results</small></h2>
      <div class="track-stats">
        ${stat(day, escapeHTML(trackDate(day.date, { weekday: "short", month: "short", day: "numeric" })))}
        ${stat(data.recent, `Last ${data.recent.days} days`)}
        ${stat(data.season_to_date, `Since ${escapeHTML(trackDate(data.since))}`)}
      </div>
      <ul class="track-games" aria-label="Picks on ${escapeHTML(trackDate(day.date))}">${day.results.map(trackPick).join("")}</ul>
      ${stale}<p class="track-note">${escapeHTML(data.note)}${escapeHTML(skipped)}</p>
      <div class="track-points-slot"></div>
    </section>`;
    // filled in on its own: a slow points request never holds back the win record
    const points = await pointsRequest;
    const pointsSlot = slot.querySelector(".track-points-slot");
    if (request === pulseRequest && pointsSlot) pointsSlot.innerHTML = pointsRecordHTML(points);
  } catch { /* the rest of the pulse page stands on its own */ }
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
      return `<article class="leader-card"><h2 class="leader-title">${leaderLabels[key] || escapeHTML(key)}<span>${rows.length ? `TOP ${rows.length}` : "No qualifiers"}</span></h2>${rows.map((row,index) => {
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
    const landscapeTeams=teams.filter(team=>team.form_ortg!=null&&team.form_drtg!=null),minO=Math.min(...landscapeTeams.map(team=>Number(team.form_ortg))),maxO=Math.max(...landscapeTeams.map(team=>Number(team.form_ortg))),minD=Math.min(...landscapeTeams.map(team=>Number(team.form_drtg))),maxD=Math.max(...landscapeTeams.map(team=>Number(team.form_drtg)));
    const landscape=landscapeTeams.length?`<section class="form-board"><div class="form-board-head"><h2>League landscape</h2><span>OFFENSE → · DEFENSE BETTER ↑</span></div><svg class="shot-court" style="min-height:420px" viewBox="0 0 700 400" role="img" aria-label="Team offense versus defense"><line x1="350" y1="20" x2="350" y2="375" stroke="#343c46"/><line x1="25" y1="200" x2="675" y2="200" stroke="#343c46"/>${landscapeTeams.map(team=>{const x=40+(Number(team.form_ortg)-minO)/(maxO-minO||1)*620,y=30+(Number(team.form_drtg)-minD)/(maxD-minD||1)*340;return `<g><circle cx="${x}" cy="${y}" r="11" fill="#ff5c35"/><text x="${x}" y="${y-15}" text-anchor="middle" fill="#f4f1ea" font-size="10">${escapeHTML(team.team)}</text></g>`;}).join("")}</svg></section>`:"";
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
    $("pulse-content").innerHTML = `${degradedNotice(pulseData.degraded)}${slate}<div class="track-record-slot"></div><div class="leader-grid">${cards}</div><section class="form-board"><div class="form-board-head"><h2>Team form index</h2><span>NET · WIN% · ELO</span></div><div class="team-form-list">${formRows}</div></section>${landscape}`;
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

registerPage("pulse", loadPulse);
registerRetry("pulse", () => { pulseLoaded = false; loadPulse(); });
