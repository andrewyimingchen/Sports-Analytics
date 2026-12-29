"""Browser checks for the PWA chart system (desktop and phone widths).

Runs the real FastAPI app against the offline fake client in a background
uvicorn server and drives it with Playwright Chromium. Skipped when
Playwright or its browser is not installed; CI runs it in the ``browser``
job (``uv sync --group browser`` + ``playwright install chromium``).
"""

from __future__ import annotations

import socket
import threading
import time

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")

import pandas as pd  # noqa: E402

from nba_insights.api import app, deps  # noqa: E402
from nba_insights.api.deps import (  # noqa: E402
    get_client,
    get_outcome_model,
    get_points_model,
    get_win_curve,
)
from nba_insights.api.routers import predictions as predictions_router  # noqa: E402
from nba_insights.ml import GameOutcomeModel  # noqa: E402
from nba_insights.ml.features import game_matchup_frame, team_form_features  # noqa: E402
from test_api import FakeCurve, FakeNBAClient, FakePointsModel  # noqa: E402
from test_ml import synthetic_team_games  # noqa: E402

# Same shape as test_api's season-forecast fixture; replaces the simulator.
SEASON_TABLE = pd.DataFrame(
    {
        "TEAM": ["T1", "T2", "T3", "T4"],
        "CONFERENCE": ["East", "East", "West", "West"],
        "PROJECTED_SEED": [1.2, 2.1, 1.1, 2.4],
        "PROJECTED_WINS": [55.0, 48.0, 58.0, 45.0],
        "PROJECTED_LOSSES": [27.0, 34.0, 24.0, 37.0],
        "PLAYOFF_PROB": [0.95, 0.8, 0.97, 0.7],
        "CHAMP_PROB": [0.25, 0.1, 0.4, 0.05],
        "CUP_PROB": [0.2, 0.1, 0.3, 0.1],
        "CUP_GROUP": ["East A", "East A", "West A", "West A"],
        "CUP_PROJECTED_GROUP_RANK": [1.2, 2.0, 1.1, 2.4],
        "CUP_GROUP_WIN_PROB": [0.7, 0.3, 0.8, 0.2],
        "CUP_WILD_CARD_PROB": [0.1, 0.2, 0.1, 0.1],
        "CUP_KNOCKOUT_PROB": [0.8, 0.5, 0.9, 0.3],
        "CUP_FINAL_PROB": [0.4, 0.2, 0.5, 0.1],
    }
)

DESKTOP = {"width": 1280, "height": 900}
PHONE = {"width": 390, "height": 844}

# Every visible chart must name itself, say what to take away, expose an
# accessible SVG label, keep its exact data one action away, and never tell
# legend entries apart by colour alone (distinct dot shapes or direct labels).
FIGURE_AUDIT = """() => [...document.querySelectorAll('figure.data-figure')]
  .filter((figure) => figure.offsetParent !== null)
  .map((figure) => {
    const legend = [...figure.querySelectorAll('[class*="-swatch"]:not([class*="-swatches"])')]
      .map((swatch) => swatch.textContent.trim()).filter(Boolean);
    const plots = [...figure.querySelectorAll('.plot-host svg[aria-label]')];
    const shapes = new Set(plots.flatMap((svg) =>
      [...svg.querySelectorAll('g[aria-label="dot"] path')].map((path) => path.getAttribute('d'))));
    const text = plots.map((svg) => svg.textContent).join(' ');
    return {
    legend,
    colourOnly: legend.length >= 2 && shapes.size < legend.length
      && !legend.every((label) => text.includes(label)),
    title: figure.querySelector('.figure-heading h3')?.textContent.trim() || '',
    takeaway: figure.querySelector('.figure-heading p')?.textContent.trim() || '',
    svgs: figure.querySelectorAll('.plot-host svg[aria-label]').length,
    unlabeled: [...figure.querySelectorAll('.plot-host svg')]
      .filter((svg) => !svg.getAttribute('aria-label') && !svg.closest('[class*="-swatch"]')
        && !svg.closest('[class*="-legend"]')).length,
    tables: figure.querySelectorAll(
      'details.viz-data table, details.viz-data [role="table"]').length,
    summaries: figure.querySelectorAll('details.viz-data > summary').length,
    width: figure.getBoundingClientRect().width,
  }; })"""
OVERFLOW = "document.documentElement.scrollWidth - window.innerWidth"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def base_url():
    app.dependency_overrides[get_client] = FakeNBAClient
    matchups = game_matchup_frame(team_form_features(synthetic_team_games(60), window=5))
    outcome = GameOutcomeModel().fit(matchups)
    app.dependency_overrides[get_outcome_model] = lambda: outcome
    app.dependency_overrides[get_points_model] = FakePointsModel
    app.dependency_overrides[get_win_curve] = FakeCurve
    patches = pytest.MonkeyPatch()
    patches.setattr(predictions_router, "_season_forecast_table", lambda *args: SEASON_TABLE)
    season_metrics = {"metrics": {"players": 241}}
    patches.setattr(predictions_router, "get_player_season_metrics", lambda: season_metrics)
    patches.setattr(deps, "get_player_season_metrics", lambda: season_metrics)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            pytest.fail("test server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/app/"
    server.should_exit = True
    thread.join(timeout=10)
    patches.undo()
    app.dependency_overrides.clear()


@pytest.fixture(scope="module")
def browser():
    with playwright_sync.sync_playwright() as playwright:
        try:
            chromium = playwright.chromium.launch()
        except Exception as error:  # browser binary not installed
            pytest.skip(f"Chromium unavailable: {error}")
        yield chromium
        chromium.close()


@pytest.fixture(params=[DESKTOP, PHONE], ids=["desktop", "phone"])
def page(request, browser):
    context = browser.new_context(viewport=request.param, reduced_motion="reduce")
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(20_000)
    yield page
    context.close()
    assert not errors, errors


def _open(page, base_url: str, view: str) -> None:
    page.goto(f"{base_url}?view={view}#{view}")


def _audit(page, minimum: int) -> list[dict]:
    labeled = "figure.data-figure .plot-host svg[aria-label]"
    page.wait_for_function(f"document.querySelectorAll('{labeled}').length >= {minimum}")
    figures = page.evaluate(FIGURE_AUDIT)
    assert len(figures) >= minimum, figures
    for figure in figures:
        assert figure["title"] and figure["takeaway"], figure
        assert figure["svgs"] >= 1 and figure["unlabeled"] == 0, figure
        assert figure["tables"] >= 1 and figure["summaries"] == 1, figure
        assert not figure["colourOnly"], figure
    assert page.evaluate(OVERFLOW) <= 0, "page scrolls horizontally"
    return figures


def _pick(page, field: str, query: str) -> None:
    page.fill(f"#{field}", query)
    page.click(f"#{field}-results button")


def test_player_profile_charts(page, base_url):
    _open(page, base_url, "players")
    page.fill("#search", "Alice")
    page.click("#results button")
    page.wait_for_selector("#split-viz figure")
    titles = {figure["title"] for figure in _audit(page, 4)}
    assert {"Career arc", "League standing"} <= titles
    assert any(title.startswith("Splits by") for title in titles)
    assert "octagon" not in page.content().lower()


def test_compare_charts(page, base_url):
    _open(page, base_url, "compare")
    _pick(page, "compare-a", "Alice")
    _pick(page, "compare-b", "Bob")
    page.click("#compare-go")
    # the career chart needs two players with career seasons; the fake has one
    titles = {figure["title"] for figure in _audit(page, 1)}
    assert "At-a-glance skill profile" in titles
    assert "radar" not in page.content().lower()


def test_team_room_charts(page, base_url):
    _open(page, base_url, "teams")
    page.wait_for_selector("#team-pick option[value='T1']", state="attached")
    page.select_option("#team-pick", "T1")
    titles = {figure["title"] for figure in _audit(page, 2)}
    assert {"Where they win", "Four factors"} <= titles


def test_tracking_charts_follow_metric_selector(page, base_url):
    _open(page, base_url, "tracking")
    page.wait_for_selector("#tracking-leader-chart figure")
    _audit(page, 1)
    options = page.eval_on_selector_all("#tracking-metric option", "els => els.map(e => e.value)")
    if len(options) > 1:
        page.select_option("#tracking-metric", options[1])
        heading = page.text_content("#tracking-leader-chart h3")
        assert options[1].replace("_", " ") in heading


def test_game_story_charts(page, base_url):
    _open(page, base_url, "games")
    page.click(".game-row[data-game-id='001']")  # the fake's final game with a timeline
    titles = {figure["title"] for figure in _audit(page, 2)}
    assert {"Game flow", "How the game was won"} <= titles


def test_methodology_charts(page, base_url):
    _open(page, base_url, "methodology")
    titles = {figure["title"] for figure in _audit(page, 1)}
    assert "Modeling journey" in titles


@pytest.mark.parametrize("recorded", [True, False])
def test_methodology_says_which_players_the_live_record_covers(page, base_url, recorded):
    points = {"mae": 4.63, "baseline_mae": 4.7, "interval_coverage": 0.8}
    if recorded:  # metrics saved by older training runs lack it
        points["rotation"] = {"mae": 5.26, "baseline_mae": 5.3}

    def with_points(route):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "metrics": {"points": points}})

    page.route("**/methodology", with_points)
    _open(page, base_url, "methodology")
    scope = page.locator(".points-scope")
    scope.wait_for()
    assert "top five by recent minutes" in scope.inner_text()
    assert ("5.26 on the same holdout, against 5.30" in scope.inner_text()) is recorded
    assert "undefined" not in scope.inner_text()


def test_exact_data_is_keyboard_reachable(page, base_url):
    _open(page, base_url, "players")
    page.fill("#search", "Alice")
    page.click("#results button")
    summary = page.locator("#profile-trend-chart details.viz-data > summary")
    summary.focus()
    assert page.evaluate("document.activeElement.tagName") == "SUMMARY"
    page.keyboard.press("Enter")
    table = page.locator("#profile-trend-chart details.viz-data table")
    assert table.is_visible()
    assert table.locator("caption").inner_text()
    assert table.locator("thead th[scope='col']").count() >= 2


def test_chart_libraries_are_served_locally(page, base_url):
    requests: list[str] = []
    page.on("request", lambda request: requests.append(request.url))
    _open(page, base_url, "pulse")
    page.wait_for_function("Boolean(window.Plot && window.d3)")
    external = [url for url in requests if not url.startswith(base_url.rsplit("/app/", 1)[0])]
    assert not external, external
    # web fonts resolve from the stylesheets' own location and all load
    page.evaluate("document.fonts.ready.then(() => true)")
    fonts = [url for url in requests if url.endswith(".ttf")]
    assert fonts, "no web fonts were requested"
    assert all("/app/fonts/" in url for url in fonts), fonts
    statuses = page.evaluate(
        "[...document.fonts].map((face) => `${face.family} ${face.weight} ${face.status}`)"
    )
    assert any(status.endswith("loaded") for status in statuses), statuses
    assert not [status for status in statuses if status.endswith("error")], statuses


def test_shell_and_charts_load_offline_after_first_visit(browser, base_url):
    context = browser.new_context(viewport=DESKTOP)
    page = context.new_page()
    page.goto(f"{base_url}?view=offline#pulse")
    # wait for the worker to install (precaching the shell), then let it take control
    assert page.evaluate("navigator.serviceWorker.ready.then(() => true)")
    page.reload()
    page.wait_for_function("navigator.serviceWorker.controller !== null")
    context.set_offline(True)
    page.reload()
    page.wait_for_function("Boolean(window.Plot && window.d3)")
    assert "POSSESSION LAB" in page.title()
    assert page.locator("#page-pulse").count() == 1
    context.close()


def test_explore_chart(page, base_url):
    _open(page, base_url, "explore")
    titles = {figure["title"] for figure in _audit(page, 1)}
    assert any(" by " in title for title in titles)


def test_season_outlook_charts(page, base_url):
    _open(page, base_url, "outlook")
    titles = {figure["title"] for figure in _audit(page, 4)}
    assert {"East projected wins", "Playoff probability", "Championship probability"} <= titles


def test_matchup_charts(page, base_url):
    _open(page, base_url, "matchup")
    page.wait_for_selector("#home option[value='T2']", state="attached")
    page.select_option("#away", "T1")
    page.select_option("#home", "T2")
    page.click("#go")
    titles = {figure["title"] for figure in _audit(page, 2)}
    assert {"Same-sample league ranks", "Why the prediction moved"} <= titles
    # one reading order everywhere: away on the left, home on the right
    names = page.locator("#prediction .team-name").all_inner_texts()
    assert names == ["T1", "T2"]
    segments = page.eval_on_selector_all(
        "#prediction .prob-track > div", "els => els.map(e => e.className)"
    )
    assert segments == ["prob-away", "prob-home"]
    legends = page.locator("#prediction .prob-legends span").all_inner_texts()
    assert legends[0].startswith("T1") and legends[1].startswith("T2")
    # and the form asks for the home team first
    fields = page.eval_on_selector_all(
        ".match-form select, .match-form input", "els => els.map(e => e.id)"
    )
    assert fields.index("home") < fields.index("away")
    assert fields.index("home-missing") < fields.index("away-missing")


def test_partial_data_is_announced_where_it_happens(page, base_url):
    # the fixture's draft-history source is down, and its pulse has no slate
    _open(page, base_url, "players")
    page.fill("#search", "Alice")
    page.click("#results button")
    notice = page.locator("#profile-deep .degraded-note")
    notice.first.wait_for()
    text = notice.first.inner_text()
    assert "Partial data" in text and "Draft pedigree" in text
    assert notice.first.get_attribute("role") == "status"
    _open(page, base_url, "pulse")
    page.wait_for_selector("#pulse-content .leader-grid")
    pulse_notes = page.locator("#pulse-content .degraded-note").all_inner_texts()
    assert any("Next games" in note for note in pulse_notes)


def test_tapping_a_point_shows_its_tooltip_on_touch_phones(browser, base_url):
    context = browser.new_context(viewport=PHONE, has_touch=True, is_mobile=True)
    page = context.new_page()
    _open(page, base_url, "players")
    page.fill("#search", "Alice")
    page.tap("#results button")
    chart = "#profile-pct-chart .plot-host svg[aria-label]"
    page.wait_for_selector(chart)
    dot = page.locator(f'{chart} g[aria-label="dot"] circle').first
    dot.scroll_into_view_if_needed()
    # Emulated touch still tracks a mouse position; if the chart renders or
    # scrolls under it, Plot's pointer shows a tip before any tap (the CI
    # flake). Park it in the 16px page gutter, which no chart covers.
    page.mouse.move(1, PHONE["height"] // 2)
    tip = page.locator(f'{chart} g[aria-label="tip"]')
    assert "percentile" not in (tip.text_content() or "")  # nothing shown before the tap
    box = dot.bounding_box()
    page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.wait_for_function(
        "(sel) => document.querySelector(sel)?.textContent.includes('percentile')",
        arg=f'{chart} g[aria-label="tip"]',
    )
    assert _tip_contrast(page, f'{chart} g[aria-label="tip"]') >= 4.5
    context.close()


def _tip_contrast(page, selector: str) -> float:
    """WCAG contrast between a Plot tip's text and the box drawn behind it."""
    return page.evaluate(
        """(sel) => {
          const tip = document.querySelector(sel);
          const rgb = (value) => {
            const probe = document.createElement('div');
            probe.style.color = value;
            document.body.append(probe);
            const parts = getComputedStyle(probe).color.match(/[\\d.]+/g).slice(0, 3).map(Number);
            probe.remove();
            return parts;
          };
          const luminance = (color) => {
            const [r, g, b] = color.map((channel) => {
              const c = channel / 255;
              return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
            });
            return 0.2126 * r + 0.7152 * g + 0.0722 * b;
          };
          const box = rgb(getComputedStyle(tip.querySelector('path')).fill);
          const text = rgb(getComputedStyle(tip.querySelector('text')).fill);
          const [hi, lo] = [luminance(box), luminance(text)].sort((a, b) => b - a);
          return (hi + 0.05) / (lo + 0.05);
        }""",
        selector,
    )


@pytest.mark.parametrize("nav", [".desktop-nav", ".mobile-nav"])
def test_primary_navigation_updates_page_url_and_current_item(browser, base_url, nav):
    viewport = DESKTOP if nav == ".desktop-nav" else PHONE
    context = browser.new_context(viewport=viewport)
    page = context.new_page()
    page.goto(base_url)
    assert "active" in page.locator("#page-tonight").get_attribute("class").split()
    targets = ["pulse", "players", "games", "more", "tonight"]
    if nav == ".desktop-nav":
        targets.insert(3, "matchup")  # on the phone Matchup lab lives in More
    for target in targets:
        page.click(f'{nav} [data-page="{target}"]')
        assert page.locator(f"#page-{target}").get_attribute("class").split().count("active") == 1
        assert page.locator(f'{nav} [data-page="{target}"]').get_attribute("aria-current") == "page"
        assert page.evaluate("location.hash") == ("" if target == "tonight" else f"#{target}")
        assert page.locator(".page.active").count() == 1
    # secondary pages open from the More hub and keep More current
    page.click(f'{nav} [data-page="more"]')
    page.click('#page-more [data-page="outlook"]')
    assert page.evaluate("location.hash") == "#outlook"
    assert page.locator(f'{nav} [data-page="more"]').get_attribute("aria-current") == "page"
    context.close()


def test_player_deep_link_opens_profile_and_stays_shareable(page, base_url):
    page.goto(f"{base_url}#players/1")
    page.wait_for_selector("#profile .profile-identity .profile-name")
    assert page.text_content("#profile .profile-identity .profile-name") == "Alice Hooper"
    assert page.locator("#page-players").get_attribute("class").split().count("active") == 1
    assert page.evaluate("location.hash") == "#players/1"
    # a link pasted into the open tab routes without a reload
    page.evaluate("location.hash = '#players/999'")
    page.wait_for_selector("#profile >> text=Player not found")
    # opening a profile from search rewrites the URL to that profile
    page.fill("#search", "Alice")
    page.click("#results button")
    page.wait_for_function("location.hash === '#players/1'")


@pytest.mark.parametrize("route", ["players/1", "teams", "methodology", "compare"])
def test_status_badge_settles_on_pages_that_do_not_need_meta(page, base_url, route):
    # these pages never call loadMeta themselves; the badge must not stay on "Loading"
    page.goto(f"{base_url}#{route}")
    # (the badge is hidden on phones, so wait on its text rather than visibility)
    page.wait_for_function(
        "document.getElementById('app-status').textContent.includes('data available')"
    )


def test_unknown_hash_falls_back_to_tonight(page, base_url):
    page.goto(f"{base_url}#not-a-page/7")
    assert page.locator("#page-tonight").get_attribute("class").split().count("active") == 1


def test_forecast_tables_expose_every_team_in_order(page, base_url):
    _open(page, base_url, "outlook")
    _audit(page, 4)
    east = page.locator("#outlook-east-chart details.viz-data")
    east.locator("summary").click()
    rows = east.locator('[role="row"]:not(.header)')
    assert rows.count() == 2  # T1 and T2 play in the East
    assert "T1" in rows.first.text_content()
    title = page.locator("#outlook-title-chart details.viz-data")
    title.locator("summary").click()
    teams = title.locator("tbody th").all_text_contents()
    assert teams == ["T3", "T1", "T2", "T4"]  # sorted by title probability


def test_pulse_long_slate_scrolls_and_opens_matchup(page, base_url):
    def supply_games(route):
        response = route.fetch()
        payload = response.json()
        game = {"away": "T1", "home": "T2", "home_win_prob": 0.615, "tipoff": "2026-12-18T01:00Z"}
        payload.update(next_slate=[game] * 12, degraded=[])
        route.fulfill(response=response, json=payload)

    page.route("**/league/pulse?*", supply_games)
    _open(page, base_url, "pulse")
    strip = page.locator(".game-strip")
    assert strip.evaluate("el => el.scrollWidth > el.clientWidth")
    assert page.evaluate("document.body.scrollWidth <= innerWidth")
    last = strip.get_by_role("button").last
    assert "38%" in last.text_content() and "62%" in last.text_content()
    last.click()
    page.wait_for_selector("#page-matchup.active")
    assert page.input_value("#away") == "T1"
    assert page.input_value("#home") == "T2"


def test_pulse_ignores_a_superseded_season_response(page, base_url):
    _open(page, base_url, "pulse")
    page.wait_for_selector("#pulse-content .leader-card")
    seasons = page.eval_on_selector_all("#pulse-season option", "els => els.map(e => e.value)")
    assert len(seasons) >= 2
    first, other = seasons[0], seasons[1]
    held = []

    def hold_other_season(route):
        if f"season={other}" in route.request.url:
            held.append(route)  # answered later, after the newer pick rendered
        else:
            route.continue_()

    # context.route: by now the service worker controls the page, and its
    # fetches bypass page.route
    page.context.route("**/league/pulse?*", hold_other_season)
    page.select_option("#pulse-season", other)
    page.select_option("#pulse-season", first)
    page.wait_for_selector("#pulse-content .leader-card")
    assert len(held) == 1

    response = held[0].fetch()
    payload = response.json()
    for rows in payload["leaders"].values():
        for row in rows:
            row["PLAYER_NAME"] = "Stale Season"
    held[0].fulfill(response=response, json=payload)
    page.wait_for_timeout(300)
    assert page.input_value("#pulse-season") == first
    assert "Stale Season" not in page.inner_text("#pulse-content")


def test_matchup_lists_projected_scorers_for_both_sides(page, base_url):
    _open(page, base_url, "matchup")
    page.wait_for_selector("#home option[value='T2']", state="attached")
    page.select_option("#away", "T1")
    page.select_option("#home", "T2")
    page.click("#go")
    page.wait_for_selector("#matchup-scorers .scorer-grid")
    teams = page.locator("#matchup-scorers .scorer-team")
    assert teams.count() == 2
    away, home = teams.nth(0), teams.nth(1)  # away on the left, as everywhere
    assert away.locator("h3").inner_text().startswith("T1")
    assert "Alice Hooper" in away.inner_text()
    assert "26.4" in away.inner_text() and "19–35" in away.inner_text()
    assert "No recent games" in home.inner_text()  # the fixture log has no T2 players
    assert "usual rotation" in page.inner_text("#matchup-scorers")
    assert page.evaluate("document.body.scrollWidth <= innerWidth")


def test_matchup_scorers_say_when_player_data_is_stale(page, base_url):
    def mark_stale(route):
        response = route.fetch()
        payload = response.json()
        payload.update(stale=True, data_as_of="2026-12-10T08:00:00+00:00")
        route.fulfill(response=response, json=payload)

    page.context.route("**/predict/matchup-players?*", mark_stale)
    _open(page, base_url, "matchup")
    page.wait_for_selector("#home option[value='T2']", state="attached")
    page.select_option("#away", "T1")
    page.select_option("#home", "T2")
    page.click("#go")
    note = page.wait_for_selector("#matchup-scorers .stale-note")
    assert "latest refresh failed" in note.inner_text()


def _pulse_with_slate(page, games):
    def supply_games(route):
        response = route.fetch()
        payload = response.json()
        payload.update(next_slate=games, degraded=[])
        route.fulfill(response=response, json=payload)

    page.context.route("**/league/pulse?*", supply_games)


def test_pulse_cards_show_each_teams_projected_top_scorer(page, base_url):
    tip = "2026-12-18T01:00Z"
    _pulse_with_slate(
        page,
        [
            {"away": "T1", "home": "T2", "home_win_prob": 0.6, "tipoff": tip},
            {"away": "T3", "home": "T4", "home_win_prob": 0.5, "tipoff": tip},
        ],
    )
    _open(page, base_url, "pulse")
    line = page.wait_for_selector(".slate-card .slate-scorers")
    # the fixture log has one player (Alice Hooper, T1): away side filled, home blank
    assert line.inner_text() == "Hooper 26.4 · —"
    assert "Alice Hooper 26.4 points for T1" in line.get_attribute("aria-label")
    assert page.locator(".slate-card .slate-scorers").count() == 1  # T3/T4: no players
    note = page.locator(".slate-scorer-note")
    assert "projected top scorer" in note.inner_text() and "refresh failed" not in note.inner_text()
    assert page.evaluate("document.body.scrollWidth <= innerWidth")


def test_pulse_cards_name_the_top_projected_scorer_and_warn_when_stale(page, base_url):
    _pulse_with_slate(
        page, [{"away": "T1", "home": "T2", "home_win_prob": 0.6, "tipoff": "2026-12-18T01:00Z"}]
    )
    seen = []

    def two_scorers(route):
        seen.append(route.request.url)
        player = {"player_id": 1, "minutes_recent": 30, "interval_80": None, "projected_line": {}}
        side = {"opponent": "T2", "home": False}
        route.fulfill(
            json={
                # the endpoint lists players by projected points: the first is the top scorer
                "away": {
                    **side,
                    "team": "T1",
                    "players": [
                        {**player, "player": "Big Scorer", "projected_points": 28, "last_10": 27},
                        {**player, "player": "Iron Man", "projected_points": 12, "last_10": 11},
                    ],
                },
                "home": {"team": "T2", "opponent": "T1", "home": True, "players": []},
                "note": "",
                "data_as_of": "2026-12-10T08:00:00+00:00",
                "stale": True,
            }
        )

    page.context.route("**/predict/matchup-players?*", two_scorers)
    _open(page, base_url, "pulse")
    line = page.wait_for_selector(".slate-card .slate-scorers")
    assert line.inner_text() == "Scorer 28.0 · —"
    assert "top=5" in seen[0]
    note = page.locator(".slate-scorer-note.stale-note")
    assert "latest refresh failed" in note.inner_text()


def test_pulse_cards_keep_their_odds_when_projections_fail(page, base_url):
    _pulse_with_slate(
        page, [{"away": "T1", "home": "T2", "home_win_prob": 0.6, "tipoff": "2026-12-18T01:00Z"}]
    )
    page.context.route(
        "**/predict/matchup-players?*",
        lambda route: route.fulfill(status=503, json={"detail": "points model unavailable"}),
    )
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    _open(page, base_url, "pulse")
    page.wait_for_selector(".slate-card")
    page.wait_for_timeout(300)
    assert "40%" in page.inner_text(".slate-card")
    assert page.locator(".slate-scorers, .slate-scorer-note").count() == 0
    assert not errors


def _track_record(last_logged_at, **extra):
    summary = {"accuracy": 0.75, "log_loss": 0.6, "brier": 0.2}
    game = {"tipoff": "2026-12-19T00:00Z", "logged_at": "2026-12-18T23:45Z"}
    return {
        "season": "2026-27",
        "since": "2026-11-19",
        "last_day": {
            "date": "2026-12-19",
            "games": 2,
            "correct": 1,
            **summary,
            "accuracy": 0.5,
            "results": [
                {
                    **game,
                    "game_id": "g1",
                    "away": "T1",
                    "home": "T2",
                    "home_win_prob": 0.3,
                    "away_score": 110,
                    "home_score": 99,
                    "home_win": False,
                    "correct": True,
                },
                {
                    **game,
                    "game_id": "g2",
                    "away": "T3",
                    "home": "T4",
                    "home_win_prob": 0.62,
                    "away_score": 104,
                    "home_score": 101,
                    "home_win": False,
                    "correct": False,
                },
            ],
        },
        "recent": {"days": 7, "games": 32, "correct": 23, **summary},
        "season_to_date": {"games": 152, "correct": 98, **summary, "accuracy": 98 / 152},
        "logged_too_early": 40,
        "last_logged_at": last_logged_at,
        "results_pending": 0,
        "schedule_as_of": "2026-12-19T11:00:00+00:00",
        "current_season": True,
        "max_lead_hours": 36,
        "note": "Each game's last win chance logged before tip-off.",
        **extra,
    }


def test_pulse_shows_the_models_track_record(page, base_url):
    now = page.evaluate("new Date().toISOString()")
    page.context.route(
        "**/league/track-record?*", lambda route: route.fulfill(json=_track_record(now))
    )
    _open(page, base_url, "pulse")
    panel = page.wait_for_selector(".track-record")
    stats = page.locator(".track-stats div").all_inner_texts()
    assert stats[0].startswith("1/2") and "50%" in stats[0]
    assert stats[1].startswith("23/32") and "Last 7 days" in stats[1]
    assert stats[2].startswith("98/152") and "64%" in stats[2]
    # the per-game picks are folded behind their date
    fold = page.locator(".track-games-fold")
    assert fold.locator(".track-games").is_hidden()
    fold.locator("summary").click()
    picks = [" ".join(text.split()) for text in page.locator(".track-games li").all_inner_texts()]
    # the pick is the side the model favoured: T1 at 70% (away), T4 at 62%
    assert "T1 70%" in picks[0] and "T1 110–99 T2" in picks[0]
    assert "T4 62%" in picks[1]
    assert page.locator(".track-games li.hit").count() == 1
    assert "40 finished games are left out" in panel.inner_text()
    assert page.locator(".track-note.stale-note").count() == 0
    assert page.evaluate("document.body.scrollWidth <= innerWidth")


def test_pulse_track_record_names_the_tracker_downtime(page, base_url):
    now = page.evaluate("new Date().toISOString()")
    gap = {
        "start": "2026-12-10",
        "end": "2026-12-15",
        "game_days": 6,
        "games": 41,
        "label": "Dec 10–15 (6 game days, 41 games)",
    }
    record = _track_record(now, missed_days=[gap])
    page.context.route("**/league/track-record?*", lambda route: route.fulfill(json=record))
    _open(page, base_url, "pulse")
    panel = page.wait_for_selector(".track-record")
    assert "the tracker wasn't running: Dec 10–15 (6 game days, 41 games)" in panel.inner_text()


def test_pulse_explains_an_empty_track_record_by_the_downtime(page, base_url):
    gap = {
        "start": "2026-10-21",
        "end": "2026-10-25",
        "game_days": 5,
        "games": 40,
        "label": "Oct 21–25 (5 game days, 40 games)",
    }
    record = _track_record(None, last_day=None, missed_days=[gap])
    page.context.route("**/league/track-record?*", lambda route: route.fulfill(json=record))
    _open(page, base_url, "pulse")
    note = page.wait_for_selector(".track-record .track-note")
    assert "No picks were logged for Oct 21–25" in note.inner_text()


def test_pulse_track_record_warns_when_logging_stopped(page, base_url):
    page.context.route(
        "**/league/track-record?*",
        lambda route: route.fulfill(json=_track_record("2026-12-08T23:45:00+00:00")),
    )
    _open(page, base_url, "pulse")
    warning = page.wait_for_selector(".track-note.stale-note")
    assert "No prediction logged since" in warning.inner_text()


def test_pulse_track_record_flags_missing_results_not_old_seasons(page, base_url):
    record = _track_record("2026-04-12T23:45:00+00:00", current_season=False, results_pending=2)
    page.context.route("**/league/track-record?*", lambda route: route.fulfill(json=record))
    _open(page, base_url, "pulse")
    page.wait_for_selector(".track-record")
    notes = page.locator(".track-note.stale-note").all_inner_texts()
    # a past season's last prediction is old by design: only the results notice shows
    assert len(notes) == 1 and notes[0].startswith("2 recent games have no final score yet")


def _points_record(**extra):
    summary = {"mae": 5.1, "baseline_mae": 5.6, "bias": 0.8, "within_80": 0.79}
    return {
        "season": "2026-27",
        "since": "2026-12-20",
        "last_day": {
            "date": "2026-12-20",
            "players": 2,
            **summary,
            "mae": 7.0,
            "results": [
                {
                    "player_id": 1,
                    "player": "Jayson Tatum",
                    "team": "BOS",
                    "opponent": "DET",
                    "projected_points": 26.1,
                    "interval_80": [17.0, 35.0],
                    "points": 38,
                    "last_10": 29.0,
                },
                {
                    "player_id": 2,
                    "player": "Cade Cunningham",
                    "team": "DET",
                    "opponent": "BOS",
                    "projected_points": 24.0,
                    "interval_80": None,
                    "points": 22,
                    "last_10": 25.0,
                },
            ],
        },
        "recent": {"days": 7, "players": 40, **summary},
        "season_to_date": {"players": 40, **summary},
        "did_not_play": 3,
        "results_pending": 0,
        "last_logged_at": None,
        "current_season": True,
        "data_as_of": "2026-12-21T11:00:00+00:00",
        "stale": False,
        "note": "Each rotation player's last projection logged before tip-off.",
        **extra,
    }


def test_pulse_track_record_includes_points_projections(page, base_url):
    now = page.evaluate("new Date().toISOString()")
    page.context.route(
        "**/league/track-record?*", lambda route: route.fulfill(json=_track_record(now))
    )
    page.context.route(
        "**/league/points-record?*",
        lambda route: route.fulfill(json=_points_record(last_logged_at=now)),
    )
    _open(page, base_url, "pulse")
    block = page.wait_for_selector(".track-points")
    tiles = page.locator(".track-points .track-stats div").all_inner_texts()
    assert tiles[0].startswith("±7.0") and "10-game avg ±5.6" in tiles[0]
    text = " ".join(block.inner_text().split())
    assert "79% of results inside the 80% range" in text
    assert "projections run 0.8 points high" in text
    assert "3 projected rotation players didn't play" in text
    assert "Tatum 26.1 → 38" in text
    assert page.locator(".track-points .stale-note").count() == 0
    assert page.evaluate("document.body.scrollWidth <= innerWidth")


def test_pulse_points_block_is_optional_and_says_when_box_scores_lag(page, base_url):
    now = page.evaluate("new Date().toISOString()")
    page.context.route(
        "**/league/track-record?*", lambda route: route.fulfill(json=_track_record(now))
    )
    page.context.route(
        "**/league/points-record?*",
        lambda route: route.fulfill(
            json=_points_record(
                stale=True, results_pending=2, last_logged_at="2026-12-08T23:45:00+00:00"
            )
        ),
    )
    _open(page, base_url, "pulse")
    notes = page.wait_for_selector(".track-points").inner_text()
    assert "the latest refresh failed" in notes and "2 finished games aren't" in notes
    assert "No projection logged since" in notes

    # a failing points endpoint leaves the win record in place
    page.context.unroute("**/league/points-record?*")
    page.context.route(
        "**/league/points-record?*", lambda route: route.fulfill(status=500, json={})
    )
    page.reload()
    page.wait_for_selector(".track-record")
    page.wait_for_timeout(200)
    assert page.locator(".track-points").count() == 0


def test_pulse_win_record_does_not_wait_for_points(page, base_url):
    now = page.evaluate("new Date().toISOString()")
    page.context.route(
        "**/league/track-record?*", lambda route: route.fulfill(json=_track_record(now))
    )
    held = []
    page.context.route("**/league/points-record?*", held.append)  # never answered
    _open(page, base_url, "pulse")
    page.wait_for_selector(".track-record .track-stats", timeout=5000)
    assert page.locator(".track-points").count() == 0 and held


def test_pulse_without_a_track_record_shows_no_panel(page, base_url):
    page.context.route(
        "**/league/track-record?*",
        lambda route: route.fulfill(status=500, json={"detail": "boom"}),
    )
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    _open(page, base_url, "pulse")
    page.wait_for_selector(".leader-grid")
    page.wait_for_timeout(300)
    assert page.locator(".track-record").count() == 0 and not errors


def test_page_title_focus_ring_shows_for_keyboard_only(page, base_url):
    _open(page, base_url, "pulse")
    page.wait_for_selector(".pulse-slate, .leader-grid")
    nav = ".desktop-nav" if page.viewport_size["width"] > 900 else ".mobile-nav"
    page.click(f'{nav} [data-page="games"]')
    page.wait_for_function("document.activeElement?.classList.contains('section-title')")
    ring = "getComputedStyle(document.activeElement).outlineStyle"
    assert page.evaluate(ring) == "none"  # moved focus after a click: no lime box
    # a keyboard user: focus a nav link and press Enter
    page.locator(f'{nav} [data-page="players"]').focus()
    page.keyboard.press("Enter")
    page.wait_for_function(
        "document.activeElement?.closest('#page-players') && "
        "document.activeElement.classList.contains('section-title')"
    )
    assert page.evaluate(ring) != "none"  # keyboard users still see where they are


def test_matchup_season_opens_on_the_meta_default(page, base_url):
    _open(page, base_url, "matchup")
    page.wait_for_function("document.querySelector('#prediction-season').options.length > 1")
    meta = page.evaluate("fetch('/meta').then(r => r.json())")
    assert page.input_value("#prediction-season") == meta["default_prediction_season"]
    assert page.input_value("#outlook-season") == meta["prediction_seasons"][-1]


def _tonight(games, **extra):
    return {
        "season": "2026-27",
        "game_day": "2026-12-20",
        "games": games,
        "data_as_of": "2026-12-20T11:00:00+00:00",
        "stale": False,
        "degraded": [],
        **extra,
    }


TONIGHT_GAMES = [
    {
        "away": "T1",
        "home": "T2",
        "tipoff": "2026-12-20T20:00:00+00:00",
        "home_win_prob": 0.4,
        "home_rest_days": 1.0,
        "away_rest_days": 2.0,
        "home_b2b": True,
        "away_b2b": False,
        "why": [
            {"key": "rest", "label": "Rest", "points": -6.2, "favors": "T1"},
            {"key": "home", "label": "Home court", "points": 5.4, "favors": "T2"},
            {"key": "form", "label": "Form", "points": -9.2, "favors": "T1"},
        ],
    },
    {
        "away": "T3",
        "home": "T4",
        "tipoff": "2026-12-21T00:30:00+00:00",
        "home_win_prob": 0.7,
        "home_rest_days": 2.0,
        "away_rest_days": 2.0,
        "home_b2b": False,
        "away_b2b": False,
    },
]


def test_tonight_is_the_default_screen(page, base_url):
    page.clock.set_fixed_time("2026-12-20T21:00:00Z")  # 4 PM Eastern, after the first tip
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    now = page.evaluate("new Date().toISOString()")
    page.context.route(
        "**/league/track-record?*", lambda route: route.fulfill(json=_track_record(now))
    )
    page.goto(base_url)
    cards = page.locator(".tonight-card")
    cards.first.wait_for()
    assert cards.count() == 2
    assert "2 games" in page.inner_text("#tonight-summary")
    first = cards.first
    # the away side is favoured at 60%; the home side is on a back-to-back
    assert first.locator(".tonight-team.fav b").inner_text() == "T1"
    assert "T2 on a back-to-back" in first.inner_text()
    # projected scorers fill in from /predict/matchup-players (fixture: Alice Hooper, T1)
    page.wait_for_function(
        "document.querySelector('.tonight-card .tonight-scorers li')?.innerText.includes('Hooper')"
    )
    assert "26.4" in first.locator(".tonight-scorers").inner_text()
    # the 80% range is drawn on the shared 0-50 scale, the projection marked
    bar = first.locator(".tonight-scorers .range-bar").first
    style = bar.get_attribute("style")
    assert "--mid:52.8%" in style and bar.get_attribute("aria-hidden") == "true"
    chips = first.locator(".why-chip")
    assert chips.count() == 3
    assert chips.first.text_content() == "Rest T1 +6"
    assert "why-home" in chips.nth(1).get_attribute("class")
    # the clock is past the slate's first tip: last night's recap sits below, folded
    recap = page.locator("#tonight-recap-bottom details.tonight-recap")
    recap.wait_for()
    summary = recap.locator("summary").text_content()
    assert summary.startswith("Last night") and "1 of 2 picks right" in summary
    assert page.locator("#tonight-recap-top").is_hidden()
    recap.locator("summary").click()
    assert "T1 110–99 T2" in recap.inner_text()
    assert page.evaluate("document.body.scrollWidth <= innerWidth")

    first.locator(".tonight-open").click()
    page.wait_for_function("document.querySelector('#page-matchup').classList.contains('active')")
    assert page.input_value("#away") == "T1" and page.input_value("#home") == "T2"


def test_tonight_leads_with_last_nights_recap_in_the_morning(page, base_url):
    # 9:00 AM Eastern on slate day, before the 3:00 PM first tip
    page.clock.set_fixed_time("2026-12-20T14:00:00Z")
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    page.context.route(
        "**/league/track-record?*",
        lambda route: route.fulfill(json=_track_record("2026-12-19T23:45:00Z")),
    )
    points = _points_record()
    points["last_day"]["date"] = "2026-12-19"
    for player, (team, opponent) in zip(
        points["last_day"]["results"], [("T1", "T2"), ("T2", "T1")], strict=True
    ):
        player.update(team=team, opponent=opponent)
    page.context.route("**/league/points-record?*", lambda route: route.fulfill(json=points))
    page.goto(base_url)
    recap = page.locator("#tonight-recap-top section.tonight-recap")
    recap.wait_for()
    text = " ".join(recap.inner_text().split())
    assert "LAST NIGHT" in text.upper() and "Picked 1 of 2 winners" in text
    assert "points off by 7.0 per player" in text
    # the game's headline scorer (highest projection) and the biggest surprise
    assert "Tatum 38 proj 26" in text
    assert "Biggest surprises: Tatum 38 (proj 26)" in text
    assert page.locator(".recap-games .miss .recap-mark").text_content() == "✗"
    # it comes before the slate
    assert page.evaluate(
        "document.querySelector('#tonight-recap-top').compareDocumentPosition("
        "document.querySelector('.tonight-grid')) & Node.DOCUMENT_POSITION_FOLLOWING"
    )


def test_tonight_leads_with_tonights_own_results_so_far(page, base_url):
    page.clock.set_fixed_time("2026-12-21T03:00:00Z")  # 10 PM Eastern, slate night
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES[1:]))
    )
    record = _track_record("2026-12-20T19:45:00Z")
    record["last_day"]["date"] = "2026-12-20"
    record["last_day"]["results"] = record["last_day"]["results"][:1]
    record["last_day"].update(games=1, correct=1)
    page.context.route("**/league/track-record?*", lambda route: route.fulfill(json=record))
    page.goto(base_url)
    # the finished game has left the slate; it reads in the open recap above it
    recap = page.locator("#tonight-recap-top section.tonight-recap")
    recap.wait_for()
    assert recap.locator("h2").text_content() == "Tonight so far"
    assert "T1 110–99 T2" in recap.inner_text()


def test_tonight_dates_an_older_recap(page, base_url):
    page.clock.set_fixed_time("2026-12-20T21:00:00Z")
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    record = _track_record("2026-12-17T23:45:00Z")
    record["last_day"]["date"] = "2026-12-17"  # a tracker outage since
    page.context.route("**/league/track-record?*", lambda route: route.fulfill(json=record))
    page.goto(base_url)
    summary = page.locator("#tonight-recap-bottom details.tonight-recap summary")
    summary.wait_for()
    assert summary.text_content().startswith("Last game day")
    assert "Last night" not in page.inner_text("#tonight-content")


def test_tonight_says_when_team_data_is_stale_or_missing(page, base_url):
    page.context.route(
        "**/league/tonight",
        lambda route: route.fulfill(
            json=_tonight(
                TONIGHT_GAMES[:1],
                stale=True,
                data_as_of="2026-12-12T11:00:00+00:00",
                degraded=[{"section": "next_slate", "reason": "upstream unavailable"}],
            )
        ),
    )
    page.context.route(
        "**/predict/matchup-players?*", lambda route: route.fulfill(status=503, json={})
    )
    page.goto(base_url)
    page.locator(".tonight-card").first.wait_for()
    assert "latest refresh failed" in page.inner_text(".tonight-note.stale-note")
    page.wait_for_function(
        "document.querySelector('.tonight-scorers').innerText.includes('unavailable')"
    )


def test_tonight_never_calls_an_unavailable_slate_empty(page, base_url):
    degraded = [{"section": "next_slate", "reason": "model artifact unavailable"}]
    page.context.route(
        "**/league/tonight",
        lambda route: route.fulfill(json=_tonight([], game_day=None, degraded=degraded)),
    )
    page.goto(base_url)
    page.get_by_role("heading", name="Tonight's slate unavailable").wait_for()
    assert "No games scheduled" not in page.inner_text("#tonight-content")
    assert page.locator("#tonight-content [data-retry='tonight']").count() == 1


def test_matchup_keeps_more_current_on_the_phone(browser, base_url):
    context = browser.new_context(viewport=PHONE)
    page = context.new_page()
    page.goto(f"{base_url}#matchup")
    page.locator("#page-matchup.active").wait_for()
    assert page.locator('.mobile-nav [data-page="more"]').get_attribute("aria-current") == "page"
    context.close()


def test_tonight_without_games_points_to_league_pulse(page, base_url):
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight([], game_day=None))
    )
    page.goto(base_url)
    page.get_by_role("button", name="Open League pulse").click()
    page.wait_for_function("document.querySelector('#page-pulse').classList.contains('active')")


def test_games_group_by_day_with_odds_and_model_picks(page, base_url):
    # the fake schedule: 001 T2@T1 final (T1 won), 002 T4@T3 upcoming
    page.context.route(
        "**/league/tonight",
        lambda route: route.fulfill(
            json=_tonight([{**TONIGHT_GAMES[0], "away": "T4", "home": "T3", "home_win_prob": 0.35}])
        ),
    )
    record = _track_record(
        "2026-12-20T00:00:00+00:00",
        games=[{"game_id": "001", "home_win_prob": 0.3, "correct": False}],
    )
    page.context.route("**/league/track-record?*", lambda route: route.fulfill(json=record))
    _open(page, base_url, "games")
    page.wait_for_selector(".game-row.final .game-pick.miss")
    days = page.locator(".game-day h3").all_inner_texts()
    assert len(days) == 2  # one heading per day
    upcoming = " ".join(page.inner_text(".game-row.upcoming").split())
    assert "T4 65%" in upcoming  # the away side is the model's favourite
    final = page.locator(".game-row.final")
    assert "T2 70%" in " ".join(final.inner_text().split())  # pick: T2 at 70%, wrong
    assert final.locator(".won").inner_text().startswith("T1")
    assert page.evaluate("document.body.scrollWidth <= innerWidth")
    # rows have no button chrome: only a hairline top border
    widths = page.evaluate(
        "(() => { const s = getComputedStyle(document.querySelector('.game-row'));"
        " return [s.borderLeftWidth, s.borderRightWidth, s.borderBottomWidth]; })()"
    )
    assert widths == ["0px", "0px", "0px"]


def test_games_flag_stale_win_chances(page, base_url):
    stale = _tonight(
        [{**TONIGHT_GAMES[0], "away": "T4", "home": "T3"}],
        stale=True,
        data_as_of="2026-12-12T11:00:00+00:00",
    )
    page.context.route("**/league/tonight", lambda route: route.fulfill(json=stale))
    _open(page, base_url, "games")
    note = page.wait_for_selector(".game-note.stale-note")
    assert "latest refresh failed" in note.inner_text()


def test_games_without_overlays_still_list_the_schedule(page, base_url):
    page.context.route("**/league/tonight", lambda route: route.fulfill(status=500, json={}))
    page.context.route("**/league/track-record?*", lambda route: route.fulfill(status=500, json={}))
    _open(page, base_url, "games")
    page.wait_for_selector(".game-row.final")
    page.wait_for_timeout(300)
    assert page.locator(".game-pick:not(.muted)").count() == 0
    assert page.locator(".game-note").count() == 0


def test_pulse_leaderboards_are_tabs_on_the_phone(page, base_url):
    _open(page, base_url, "pulse")
    page.wait_for_selector(".leader-card")
    cards = page.locator(".leader-card")
    if page.viewport_size["width"] > 580:  # responsive.css phone breakpoint
        assert page.locator(".leader-tabs").is_hidden()
        assert page.locator(".leader-card:visible").count() == cards.count()
        return
    tabs = page.locator('.leader-tabs [role="tab"]')
    assert tabs.count() == cards.count() > 1
    assert page.locator(".leader-card:visible").count() == 1
    first_title = page.locator(".leader-card:visible .leader-title").inner_text()
    tabs.nth(1).click()
    assert tabs.nth(1).get_attribute("aria-selected") == "true"
    assert page.locator(".leader-card:visible").count() == 1
    assert page.locator(".leader-card:visible .leader-title").inner_text() != first_title
    page.locator('.leader-tabs [role="tab"][aria-selected="true"]').focus()
    page.keyboard.press("ArrowLeft")
    assert tabs.nth(0).get_attribute("aria-selected") == "true"


def test_pulse_landscape_labels_never_overlap(page, base_url):
    _open(page, base_url, "pulse")
    page.wait_for_selector(".landscape circle")
    overlaps = page.evaluate(
        """(() => {
          const boxes = [...document.querySelectorAll('.landscape text')]
            .map(t => t.getBoundingClientRect());
          let hits = 0;
          boxes.forEach((a, i) => boxes.slice(i + 1).forEach(b => {
            const x = a.left < b.right && a.right > b.left;
            if (x && a.top < b.bottom && a.bottom > b.top) hits++;
          }));
          return hits;
        })()"""
    )
    assert overlaps == 0
    # every dot names its team on hover, labelled or not
    assert (
        page.locator(".landscape circle title").count() == page.locator(".landscape circle").count()
    )
    size = page.evaluate(
        "parseFloat(getComputedStyle(document.querySelector('.landscape text')).fontSize)"
    )
    assert size >= 11


def test_players_landing_lists_tonights_scorers(page, base_url):
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    _open(page, base_url, "players")
    first = page.wait_for_selector(".landing-player")
    assert "Alice Hooper" in first.inner_text()  # the fixture's T1 scorer
    assert "top projected scorers" in page.text_content("#profile")
    first.click()
    page.wait_for_selector("#profile .profile-identity .profile-name")
    assert page.text_content("#profile .profile-identity .profile-name") == "Alice Hooper"
    assert page.evaluate("document.body.scrollWidth <= innerWidth")


def test_players_landing_says_when_a_game_is_missing_or_data_is_stale(page, base_url):
    page.context.route(
        "**/league/tonight",
        lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES, stale=True)),
    )
    # the second game's projections fail; the first (fixture: Alice Hooper) still lists
    page.context.route(
        "**/predict/matchup-players?*home=T4*",
        lambda route: route.fulfill(status=503, json={"detail": "x"}),
    )
    _open(page, base_url, "players")
    page.wait_for_selector(".landing")
    text = page.text_content("#profile")
    assert f"unavailable for 1 of {len(TONIGHT_GAMES)} games" in text
    assert "schedule or team-data refresh failed" in text


def test_matchup_pick_clears_earlier_absences(page, base_url):
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    _open(page, base_url, "matchup")
    page.locator(".matchup-pick").first.wait_for()
    page.fill("#home-missing", "80")
    with page.expect_request("**/predict/game?*") as request:
        page.locator(".matchup-pick").first.click()
    assert "home_missing_min=0&" in request.value.url


def test_players_landing_without_a_slate_keeps_the_search_prompt(page, base_url):
    page.context.route("**/league/tonight", lambda route: route.fulfill(json=_tonight([])))
    _open(page, base_url, "players")
    page.wait_for_timeout(500)
    assert page.locator("#profile [data-landing]").count() == 1
    assert page.locator(".landing").count() == 0


def test_matchup_picks_run_one_of_tonights_games(page, base_url):
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    _open(page, base_url, "matchup")
    picks = page.locator(".matchup-pick")
    picks.first.wait_for()
    assert picks.count() == len(TONIGHT_GAMES)
    assert "T1 @ T2" in picks.first.inner_text()
    picks.first.click()
    page.wait_for_selector("#prediction .prediction-result")
    assert (page.input_value("#away"), page.input_value("#home")) == ("T1", "T2")


def _flow_pulse(page, base_url):
    _open(page, base_url, "pulse")
    page.wait_for_selector("#pulse-content .leader-card")


def _flow_profile(page, base_url):
    _open(page, base_url, "players")
    page.fill("#search", "Alice")
    page.click("#results button")
    page.wait_for_selector("#split-viz figure")


def _flow_compare(page, base_url):
    _open(page, base_url, "compare")
    _pick(page, "compare-a", "Alice")
    _pick(page, "compare-b", "Bob")
    page.click("#compare-go")
    page.wait_for_selector("#compare-skill-chart figure")


def _flow_team(page, base_url):
    _open(page, base_url, "teams")
    page.wait_for_selector("#team-pick option[value='T1']", state="attached")
    page.select_option("#team-pick", "T1")
    page.wait_for_selector("#team-factor-chart figure")


def _flow_game(page, base_url):
    _open(page, base_url, "games")
    page.click(".game-row[data-game-id='001']")
    page.wait_for_selector("#game-flow-chart figure")


def _flow_matchup(page, base_url):
    _open(page, base_url, "matchup")
    page.wait_for_selector("#home option[value='T2']", state="attached")
    page.select_option("#away", "T1")
    page.select_option("#home", "T2")
    page.click("#go")
    page.wait_for_selector("#matchup-rank-chart figure")


def _flow_outlook(page, base_url):
    _open(page, base_url, "outlook")
    page.wait_for_selector("#outlook-title-chart figure")


PRIMARY_FLOWS = {
    "pulse": _flow_pulse,
    "profile": _flow_profile,
    "compare": _flow_compare,
    "team": _flow_team,
    "game": _flow_game,
    "matchup": _flow_matchup,
    "outlook": _flow_outlook,
}


@pytest.mark.parametrize("flow", PRIMARY_FLOWS)
def test_primary_flows_have_no_serious_accessibility_violations(page, base_url, flow):
    axe_sync = pytest.importorskip("axe_playwright_python.sync_playwright")
    PRIMARY_FLOWS[flow](page, base_url)
    violations = axe_sync.Axe().run(page).response["violations"]
    # Moderate issues block too, now that heading levels never skip.
    blocking = [
        f"{v['id']} ({v['impact']}): {[node['target'] for node in v['nodes'][:3]]}"
        for v in violations
        if v["impact"] in ("moderate", "serious", "critical")
    ]
    assert not blocking, blocking


def test_phone_page_titles_leave_room_for_content(browser, base_url):
    context = browser.new_context(viewport=PHONE)
    page = context.new_page()
    page.goto(f"{base_url}#players")
    page.locator("#page-players.active").wait_for()
    head = page.locator("#page-players .app-head").bounding_box()
    assert head["height"] < 140  # was ~230 with the poster-size title and tagline
    assert page.locator("#page-players .app-meta").is_hidden()
    page.goto(f"{base_url}#ask")
    page.locator("#page-ask.active").wait_for()
    assert page.locator("#page-ask .app-meta").is_visible()  # says how answers are made
    context.close()


def test_tonight_links_the_official_injury_report(page, base_url):
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    page.goto(base_url)
    link = page.get_by_role("link", name="official injury report")
    link.wait_for()
    assert (
        link.get_attribute("href") == "https://official.nba.com/nba-injury-report-2026-27-season/"
    )
    assert link.get_attribute("rel") == "noopener"


def test_tracking_table_shows_25_rows_then_all(page, base_url):
    records = [
        {
            "PLAYER_ID": i,
            "PLAYER_NAME": f"Player {i}",
            "TEAM_ABBREVIATION": "T1",
            "GP": 20,
            "DRIVES": 30 - i / 10,
        }
        for i in range(40)
    ]
    data = {
        "season": "2026-27",
        "category": "drives",
        "label": "Drives",
        "scope": "player",
        "definitions": {"DRIVES": "Drives per game"},
        "percentage_metrics": [],
        "available_metrics": ["DRIVES"],
        "missing_metrics": [],
        "games_column": "GP",
        "minimum_games": 10,
        "source": {"status": "available", "stale": False},
        "count": 40,
        "records": records,
        "share_url": "/app/#tracking",
    }
    page.context.route("**/tracking?*", lambda route: route.fulfill(json=data))
    # a saved favorite far down the list stays visible
    page.add_init_script(
        "localStorage.setItem('nba-insights-favorites-v1', JSON.stringify(['player:33']))"
    )
    _open(page, base_url, "tracking")
    page.wait_for_selector(".tracking-table .tracking-row")
    visible = page.locator(".tracking-table .tracking-row:not(.header):visible")
    assert visible.count() == 26  # 25 rows plus the saved favorite
    assert any("Player 33" in name for name in visible.all_inner_texts())
    more = page.locator("[data-show-all]")
    assert more.inner_text() == "Show all 40"
    more.click()
    assert page.locator(".tracking-table .tracking-row:not(.header):visible").count() == 40
    assert page.locator("[data-show-all]").count() == 0


def test_games_fold_upcoming_days_after_the_next_slate(page, base_url):
    TEAMS = {"a": ("T1", "T2"), "b": ("T3", "T4"), "c": ("T5", "T6")}

    def game(gid, date, tip):
        return {
            "GAME_ID": gid,
            "GAME_DATE": date,
            "STATUS": "Scheduled",
            "STATUS_TEXT": "7:00 pm ET",
            "AWAY": TEAMS[gid][0],
            "HOME": TEAMS[gid][1],
            "AWAY_PTS": 0,
            "HOME_PTS": 0,
            "WINNER": "",
            "TOP_SCORER": "",
            "TIPOFF": tip,
        }

    schedule = {
        "season": "2026-27",
        "games": [
            game("a", "2026-12-21", "2026-12-22T00:00:00+00:00"),
            game("b", "2026-12-22", "2026-12-23T00:00:00+00:00"),
            game("c", "2026-12-23", "2026-12-24T00:00:00+00:00"),
        ],
    }
    page.context.route("**/games?*", lambda route: route.fulfill(json=schedule))
    slate = [{**TONIGHT_GAMES[0], "away": "T1", "home": "T2"}]  # game a only
    held = []
    page.context.route("**/league/tonight", held.append)  # answered later
    _open(page, base_url, "games")
    page.wait_for_selector(".game-row.upcoming")
    folded = page.locator("details.game-day")
    assert folded.count() == 2
    assert page.locator(".game-row.upcoming:visible").count() == 1
    # the viewer opens one; the win chances arriving re-render without closing it
    folded.first.locator("summary").click()
    assert page.locator(".game-row.upcoming:visible").count() == 2
    page.wait_for_timeout(300)
    held[0].fulfill(json=_tonight(slate))
    page.wait_for_selector(".game-row.upcoming .game-pick:not(.muted)")
    assert page.locator(".game-row.upcoming:visible").count() == 2


def test_pulse_points_record_shows_one_tile_while_windows_match(page, base_url):
    now = page.evaluate("new Date().toISOString()")
    page.context.route(
        "**/league/track-record?*", lambda route: route.fulfill(json=_track_record(now))
    )
    points = _points_record()
    day = {k: points["last_day"][k] for k in ("players", "mae", "baseline_mae")}
    points["recent"] = {"days": 7, **day}
    points["season_to_date"] = {**points["season_to_date"], **day}
    page.context.route("**/league/points-record?*", lambda route: route.fulfill(json=points))
    _open(page, base_url, "pulse")
    page.wait_for_selector(".track-points .track-stats div")
    assert page.locator(".track-points .track-stats div").count() == 1


def test_games_keep_a_predicted_day_open(page, base_url):
    def game(gid, date, tip, away, home):
        return {
            "GAME_ID": gid,
            "GAME_DATE": date,
            "STATUS": "Scheduled",
            "STATUS_TEXT": "",
            "AWAY": away,
            "HOME": home,
            "AWAY_PTS": 0,
            "HOME_PTS": 0,
            "WINNER": "",
            "TOP_SCORER": "",
            "TIPOFF": tip,
        }

    schedule = {
        "season": "2026-27",
        "games": [
            game("a", "2026-12-21", "2026-12-21T20:00:00+00:00", "T1", "T2"),
            game("b", "2026-12-22", "2026-12-23T00:00:00+00:00", "T3", "T4"),
        ],
    }
    page.context.route("**/games?*", lambda route: route.fulfill(json=schedule))
    predicted = [{**TONIGHT_GAMES[0], "away": "T3", "home": "T4"}]
    page.context.route("**/league/tonight", lambda route: route.fulfill(json=_tonight(predicted)))
    _open(page, base_url, "games")
    page.wait_for_selector(".game-row.upcoming .game-pick:not(.muted)")
    assert page.locator("details.game-day").count() == 0


def test_recap_shows_the_most_notable_games_first(page, base_url):
    page.clock.set_fixed_time("2026-12-20T14:00:00Z")
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    record = _track_record("2026-12-19T23:45:00Z")
    base = record["last_day"]["results"][0]
    games = []
    for i in range(8):
        correct = i not in (2, 5)  # two wrong picks: 5 at 80%, 2 at 55%
        prob = {2: 0.55, 5: 0.8}.get(i, 0.6)
        margin = 1 + i  # game 0 is the closest
        games.append(
            {
                **base,
                "game_id": f"g{i}",
                "away": f"A{i}",
                "home": f"H{i}",
                "home_win_prob": prob,
                "correct": correct,
                "home_score": 100 + (margin if correct else -margin),
                "away_score": 100,
            }
        )
    record["last_day"].update(results=games, games=8, correct=6)
    page.context.route("**/league/track-record?*", lambda route: route.fulfill(json=record))
    page.goto(base_url)
    recap = page.locator("#tonight-recap-top .tonight-recap")
    recap.wait_for()
    shown = recap.locator(".recap-games li:visible .recap-score").all_inner_texts()
    # tip order kept; the 5 shown are both misses and the three closest hits
    assert [text.split()[0] for text in shown] == ["A0", "A1", "A2", "A3", "A5"]
    more = recap.locator("[data-recap-all]")
    assert more.inner_text() == "Show all 8 games"
    more.click()
    assert recap.locator(".recap-games li:visible").count() == 8


def _picks(page):
    return page.evaluate("JSON.parse(localStorage.getItem('possession-lab-picks-v1') || '{}')")


def test_beat_the_model_pick_switch_and_clear(page, base_url):
    page.clock.set_fixed_time("2026-12-20T15:00:00Z")  # before the 20:00Z first tip
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    page.goto(base_url)
    card = page.locator(".tonight-card").first
    card.wait_for()
    assert "tap a team on any game" in page.inner_text("#beat-strip")
    home = card.locator('.tonight-team[data-pick="T2"]')
    home.click()
    assert home.get_attribute("aria-pressed") == "true"
    assert "Your pick" in home.text_content()
    # the model's pick as shown (T1 at 60%) is kept beside yours
    assert _picks(page) == {
        "2026-12-20|T1@T2": {**_picks(page)["2026-12-20|T1@T2"], "pick": "T2", "model": "T1"}
    }
    assert "your picks are in" in page.inner_text("#beat-strip")
    away = card.locator('.tonight-team[data-pick="T1"]')
    away.click()
    assert away.get_attribute("aria-pressed") == "true"
    assert home.get_attribute("aria-pressed") == "false"
    away.click()  # tapping your pick again clears it
    assert _picks(page) == {}
    # a reload shows the saved pick
    card.locator('.tonight-team[data-pick="T2"]').click()
    page.reload()
    page.locator('.tonight-team[data-pick="T2"][aria-pressed="true"]').wait_for()


def test_beat_the_model_picks_lock_at_tip_off(page, base_url):
    page.clock.set_fixed_time("2026-12-20T21:00:00Z")  # the first game has tipped
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    page.goto(base_url)
    cards = page.locator(".tonight-card")
    cards.first.wait_for()
    assert cards.first.locator(".tonight-team").first.is_disabled()
    second = cards.nth(1).locator(".tonight-team").first
    assert not second.is_disabled()
    # left open past the second game's tip: a tap is refused and the buttons lock
    page.clock.set_fixed_time("2026-12-21T01:00:00Z")
    second.click()
    assert second.is_disabled() and _picks(page) == {}


def test_beat_the_model_scores_you_against_the_model(page, base_url):
    page.clock.set_fixed_time("2026-12-20T14:00:00Z")
    # picks made on Dec 19: T1 (right; model T2 wrong) and T3 (right; model T4 wrong)
    page.add_init_script(
        """localStorage.setItem('possession-lab-picks-v1', JSON.stringify({
          '2026-12-19|T1@T2': {pick: 'T1', model: 'T2', at: '2026-12-19T20:00:00Z'},
          '2026-12-19|T3@T4': {pick: 'T3', model: 'T4', at: '2026-12-19T20:01:00Z'},
          '2026-12-17|A1@H1': {pick: 'H1', model: 'A1', at: '2026-12-17T20:00:00Z'}
        }))"""
    )
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    page.context.route(
        "**/league/track-record?*",
        lambda route: route.fulfill(json=_track_record("2026-12-19T23:45:00Z")),
    )
    # Dec 17 isn't in the recap: it settles from the schedule's finals
    older = {
        "season": "2026-27",
        "games": [
            {
                "GAME_ID": "x",
                "GAME_DATE": "2026-12-17",
                "STATUS": "Final",
                "STATUS_TEXT": "Final",
                "AWAY": "A1",
                "HOME": "H1",
                "AWAY_PTS": 99,
                "HOME_PTS": 101,
                "WINNER": "H1",
                "TOP_SCORER": "",
                "TIPOFF": "2026-12-18T00:00:00+00:00",
            }
        ],
    }
    page.context.route("**/games?*", lambda route: route.fulfill(json=older))
    page.goto(base_url)
    recap = page.locator("#tonight-recap-top .tonight-recap")
    recap.wait_for()
    you = " ".join(recap.locator(".recap-you").inner_text().split())
    assert "you 2 of 2" in you and "the model 0 of 2" in you and "you won the day" in you
    assert recap.locator(".recap-yours.hit").count() == 2
    page.wait_for_function("document.querySelector('#beat-strip').innerText.includes('3/3')")
    strip = " ".join(page.inner_text("#beat-strip").split())
    assert "You 3/3" in strip and "Model 0/3" in strip and "you lead" in strip
    assert "streak 3" in strip


def test_motion_is_off_when_reduced_motion_is_asked(browser, base_url):
    context = browser.new_context(reduced_motion="reduce")
    page = context.new_page()
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight(TONIGHT_GAMES))
    )
    page.goto(base_url)
    page.locator(".tonight-card").first.wait_for()
    assert (
        page.evaluate("getComputedStyle(document.querySelector('.tonight-bar')).animationName")
        == "none"
    )
    # numbers read their final value at once
    assert page.locator(".tonight-team.fav span").first.inner_text() == "60%"
    context.close()


def test_beat_the_model_record_shows_without_games(page, base_url):
    page.add_init_script(
        """localStorage.setItem('possession-lab-picks-v1', JSON.stringify({
          '2026-12-17|A1@H1': {pick: 'H1', model: 'H1', at: '2026-12-17T20:00:00Z', winner: 'H1'}
        }))"""
    )
    page.context.route(
        "**/league/tonight", lambda route: route.fulfill(json=_tonight([], game_day=None))
    )
    page.goto(base_url)
    page.get_by_role("heading", name="No games scheduled").wait_for()
    assert "You 1/1" in page.inner_text("#beat-strip")


def test_beat_the_model_uses_the_exact_probability_for_the_models_pick(page, base_url):
    page.clock.set_fixed_time("2026-12-20T15:00:00Z")
    close = [{**TONIGHT_GAMES[0], "home_win_prob": 0.498}]  # shows 50% home, model leans away
    page.context.route("**/league/tonight", lambda route: route.fulfill(json=_tonight(close)))
    page.goto(base_url)
    # the highlighted favourite is the model's recorded pick
    assert page.locator(".tonight-team.fav").get_attribute("data-pick") == "T1"
    page.locator('.tonight-team[data-pick="T2"]').click()
    assert _picks(page)["2026-12-20|T1@T2"]["model"] == "T1"
