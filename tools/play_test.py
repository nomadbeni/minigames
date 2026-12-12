#!/usr/bin/env python3
"""Plays the games in a headless browser (see AGENTS.md). Goes further than tools/smoke_test.py:

  every game    loads and is played a little on a desktop (keyboard, mouse) and on a phone (touch):
                no JavaScript error, no request to a host other than the allowed font hosts,
                no sideways scrolling; then five kinds of broken saved data are written into
                localStorage, and the game must still start and play without an error
  scenarios     short real play-throughs that check the outcome
                (paid, delivered, quest taken, level cleared, death counted, save written)
  generators    the Gyémántbánya and Kincsvadász level generators (and the E-Útvesztő maze generator, the Mahjong boards), taken from the published pages,
                make hundreds of levels; each must be found, be a valid puzzle and have exactly one
                solution (checked by an independent solver)
  perf          the games that draw the most (many objects or a 3D view) are played for 10 seconds at phone
                size with the processor slowed down 4x; the average and the worst frame time are printed,
                below 30 frames per second as a warning, not a failure (the CI machine's speed varies)
  sokoban       every Dobozmester level is proven solvable by a push-level breadth-first search with
                dead-square and frozen-block pruning (--quick: the first 10 levels); hitting the state
                or time limit is reported as a failure, never as a silent pass

Usage:
  pip install playwright && python3 -m playwright install chromium   # once
  python3 tools/play_test.py                 # everything (a few minutes)
  python3 tools/play_test.py --quick         # fewer generated levels
  python3 tools/play_test.py horda csapda    # only these games (and their scenarios)
  python3 tools/play_test.py --only generators
  python3 tools/play_test.py --only capabilities   # the shared browser-capability module with mocked APIs
  python3 tools/play_test.py --only compat         # screen sizes (phone, handheld, desktop) and offline play
  python3 tools/play_test.py --only perf           # frame rate of the busiest games on a slowed-down phone
"""
import asyncio
import json
import os
import re
import sys
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent.parent
ALLOWED_HOSTS = {"fonts.googleapis.com", "fonts.gstatic.com"}
SKIP = {"tools", "assets", "_site"}
PARALLEL = 4


# ---------------------------------------------------------------- server and pages

class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass   # the browser closing a connection early is not a test failure


def start_server(directory=ROOT):
    httpd = QuietServer(("127.0.0.1", 0), partial(Quiet, directory=str(directory)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def list_games():
    return [d.name for d in sorted(ROOT.iterdir())
            if d.is_dir() and not d.name.startswith(".") and d.name not in SKIP and (d / "index.html").exists()]


class Run:
    """One browser context with everything that went wrong in it."""

    def __init__(self, browser, base, mobile=False, seed=None, hooks=True, scale=1):
        self.browser, self.base, self.mobile, self.seed, self.hooks, self.scale = browser, base, mobile, seed, hooks, scale
        self.errors, self.external = [], []

    async def __aenter__(self):
        size = {"width": 390, "height": 780} if self.mobile else {"width": 1280, "height": 800}
        self.ctx = await self.browser.new_context(viewport=size, has_touch=self.mobile, is_mobile=self.mobile,
                                                  device_scale_factor=self.scale)
        if self.hooks:
            # The games only put their test helpers (window.__kigyo etc.) on the page when this is set.
            await self.ctx.add_init_script("window.__GAMES_TEST__ = true")
        if self.seed is not None:
            # Written once per tab, before any game script runs; a reload keeps what the game saved.
            await self.ctx.add_init_script(
                "(e=>{if(!sessionStorage.getItem('seeded')){sessionStorage.setItem('seeded','1');"
                "for(const [k,v] of Object.entries(e))localStorage.setItem(k,v)}})(" + json.dumps(self.seed) + ")")

        async def route(r):
            u = urlparse(r.request.url)
            if r.request.url.startswith(self.base) or u.scheme in ("data", "blob"):
                await r.continue_()
            elif u.hostname in ALLOWED_HOSTS:
                await r.fulfill(status=200, body="")   # allowed, but never wait on the network
            else:
                self.external.append(r.request.url)
                await r.fulfill(status=200, body="")
        await self.ctx.route("**/*", route)
        self.page = await self.ctx.new_page()
        self.page.on("pageerror", lambda e: self.errors.append(f"JS error: {e}"))
        self.page.on("console", lambda m: m.type == "error" and self.errors.append(f"console error: {m.text}"))
        self.page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))
        return self

    async def goto(self, route):
        await self.page.goto(f"{self.base}/{route}", wait_until="load", timeout=20000)

    async def __aexit__(self, *exc):
        await self.ctx.close()


async def poke(page, mobile=False):
    """Plays a little without knowing the game: main button, taps or clicks, the usual keys."""
    for _ in range(2):
        btn = page.locator(", ".join([
            "#ov:not([hidden]) .btn.hot", "dialog[open] button", ".modal:not([hidden]) button",
            "button.hot", "button.primary", ".btn.primary", 'button:has-text("Start")', 'button:has-text("Indul")',
            'button:has-text("Kezd")', 'button:has-text("Játék")', 'button:has-text("Új")',
        ])).filter(visible=True).first
        if await btn.count():
            try:
                await btn.click(timeout=2000)
            except Exception:
                pass
        await page.wait_for_timeout(300)
    area = page.locator("canvas, #board, #field, #stage, main").filter(visible=True).first
    if await area.count():
        box = await area.bounding_box()
        if box:
            for fx, fy in [(.5, .5), (.3, .6), (.7, .4), (.5, .8)]:
                x, y = box["x"] + box["width"] * fx, box["y"] + box["height"] * fy
                try:
                    await (page.touchscreen.tap(x, y) if mobile else page.mouse.click(x, y))
                except Exception:
                    pass
                await page.wait_for_timeout(120)
    for key in ["ArrowRight", "ArrowRight", "ArrowLeft", "ArrowUp", "ArrowDown", "Space", "Enter", "KeyJ", "KeyK"]:
        await page.keyboard.down(key)
        await page.wait_for_timeout(70)
        await page.keyboard.up(key)
    await page.wait_for_timeout(800)


# ---------------------------------------------------------------- every game

# The reading games' saves are named here so they are always tested; other keys are found at run time.
KNOWN_KEYS = ["olvaso:xp", "olvaso:mastery", "olvaso:settings", "olvaso:sound", "bringa-muhely:save", "bringa:own",
              "bringa:penz", "bringa-futam:best", "betu-csata:best", "bunyo:save", "csapda:save", "horda:save",
              "kalandor:save", "kertvedo:save", "kocka-kert:save", "dobozmester:save", "tankorseg:save", "kokori-kaland:save",
              "pasziansz:save", "kigyo-save", "kigyo-best", "nyilak-save", "nyilak-prog", "pici-gyumolcsvago-save",
              "kozapor-save", "kozapor-best", "urflotta-save", "urflotta-best", "szarnycsapas-best", "duplazo-save",
              "duplazo-best", "kardvihar-save", "kardvihar-best", "bombasz-save", "bombasz-best", "bombasz-sound",
              "szigetrepulo-save", "szigetrepulo-best", "szigetrepulo-set", "mahjong-save",
              "napszel-save", "napszel-best", "napszel-sound",
              "napszel3d-save", "napszel3d-best", "napszel3d-sound", "napszel3d-set"]
BROKEN = {
    "not JSON": '{"half":',
    "a string": '"szöveg"',
    "a huge number": "1e308",
    "an array": '[1,"x",null]',
    "wrong shapes": json.dumps({
        "day": "x", "served": -3, "lv": "ab", "dayStars": "q", "szin": "red;}", "szinek": 5,
        "tiles": [1, None, {"s": "crop", "c": "zz", "g": "x"}], "orders": [{}, {"items": "x"}],
        "inv": {"repa": "x", "zz": 1}, "got": 5, "dead": {}, "unlocked": "ricsi", "have": 7, "done": [1],
        "deaths": "x", "total": "x", "best": "<b>x</b>", "wave": None, "won": 99, "x": 999, "y": -4, "hp": "x",
        "q": 1e9, "qs": "x", "v": 1, "split": "<img>", "size": 77, "seed": "zz", "lvl": -1, "money": "sok",
        "__proto__": {"polluted": 1}}),
}


async def test_game(browser, base, game):
    problems = []
    route = f"{game}/index.html"
    async with Run(browser, base, hooks=False) as r:
        await r.goto(route)
        hooks = await r.page.evaluate("Object.keys(window).filter(k => k.startsWith('__'))")
        if hooks:
            problems.append(f"test helpers on the published page: {', '.join(hooks)}")
        if not (await r.page.title()).strip():
            problems.append("no <title>")
        if await r.page.locator('a.home-link[href="../index.html"]').count() != 1:
            problems.append("no back link")
        await poke(r.page)
        keys = set(KNOWN_KEYS) | set(await r.page.evaluate("Object.keys(localStorage)"))
        problems += [f"desktop: {e}" for e in r.errors] + [f"request to another site: {u}" for u in r.external]
    async with Run(browser, base, mobile=True) as r:
        await r.goto(route)
        await poke(r.page, mobile=True)
        overflow = await r.page.evaluate("document.documentElement.scrollWidth - innerWidth")
        if overflow > 1:
            problems.append(f"phone: scrolls sideways ({overflow}px)")
        problems += [f"phone: {e}" for e in r.errors]
    for name, value in BROKEN.items():
        async with Run(browser, base, seed={k: value for k in keys}) as r:
            await r.goto(route)
            await poke(r.page)
            await r.page.reload()
            await poke(r.page)
            if await r.page.evaluate("({}).polluted") is not None:
                problems.append(f"saves as {name}: saved data reached the object prototype")
            problems += [f"saves as {name}: {e}" for e in r.errors]
    return problems


async def test_start_page(browser, base, games):
    problems = []
    async with Run(browser, base) as r:
        await r.goto("index.html")
        await r.page.wait_for_timeout(300)
        hrefs = await r.page.locator("a[href]").evaluate_all("as => as.map(a => a.getAttribute('href'))")
        for g in games:
            if not any(h.lstrip("./").startswith(f"{g}/") for h in hrefs):
                problems.append(f"no link to {g}")
        # every card shows its cover picture, and the pictures really load
        covers = await r.page.locator("section:not(.fav):not(.recent) img.cover").evaluate_all(
            "is => Promise.all(is.map(i => (i.loading = 'eager', i.decode().then(() => i.naturalWidth, () => 0))))")
        if len(covers) != len(games) or 0 in covers:
            problems.append(f"cover pictures: {len(covers)} cards with a picture of {len(games)}, {covers.count(0)} do not load")
        problems += r.errors + [f"request to another site: {u}" for u in r.external]
    # search: accent- and case-insensitive, Hungarian and English
    async with Run(browser, base) as r:
        await r.goto("index.html")
        q, shown = r.page.locator("#q"), "document.querySelectorAll('section:not(.recent) .card').length"
        for word, must in [("BUNYO", "bunyo"), ("zombie", "horda"), ("vár", "tundervar")]:
            await q.fill(word)
            slugs = await r.page.locator("section:not(.recent) .star").evaluate_all("bs => bs.map(b => b.dataset.slug)")
            if must not in slugs or len(slugs) >= len(games):
                problems.append(f"search '{word}' should find {must} and filter the rest: {slugs}")
        await q.fill("qqqxxx")
        if await r.page.evaluate(shown) != 0 or not await r.page.locator(".nomatch").count():
            problems.append("a search with no match does not say so")
        await q.fill("")
        if await r.page.evaluate(shown) < len(games):
            problems.append("clearing the search does not bring every game back")
        # "Folytatás" shelf: the opened game comes first, the list keeps at most 3
        for slug in ["csapda", "horda", "bunyo", "horda"]:
            await r.page.locator(f'section:not(.recent):not(.fav) .card:has(.star[data-slug="{slug}"]) > a').click()
            await r.page.go_back()
        rec = await r.page.locator("section.recent .star").evaluate_all("bs => bs.map(b => b.dataset.slug)")
        if rec != ["horda", "bunyo", "csapda"]:
            problems.append(f"the Continue shelf is wrong: {rec}")
        problems += r.errors + [f"request to another site: {u}" for u in r.external]
    async with Run(browser, base, seed={"games-recent": '["horda",5,"nincs-ilyen","<b>","horda","bunyo","csapda","kalandor"]'}) as r:
        await r.goto("index.html")
        rec = await r.page.locator("section.recent .star").evaluate_all("bs => bs.map(b => b.dataset.slug)")
        if rec != ["horda", "bunyo", "csapda"]:
            problems.append(f"a broken games-recent value is not cleaned: {rec}")
        problems += r.errors
    async with Run(browser, base, seed={"games-recent": '{"a":1}'}) as r:
        await r.goto("index.html")
        if await r.page.locator("section.recent").count():
            problems.append("a games-recent value that is not a list still shows a shelf")
        problems += r.errors
    return problems


# ---------------------------------------------------------------- scenarios

class Fail(Exception):
    pass


def check(cond, msg):
    if not cond:
        raise Fail(msg)


def save(**kv):
    return {k: json.dumps(v) for k, v in kv.items()}


async def wait_js(page, expr, timeout=5000):
    """Waits until a JavaScript expression is true. Polls with evaluate(), because the pages' Content-Security-Policy
    (rightly) blocks the string evaluation that page.wait_for_function() uses."""
    t0 = time.time()
    while True:
        if await page.evaluate(expr):
            return
        if (time.time() - t0) * 1000 > timeout:
            raise Fail(f"timed out after {timeout} ms waiting for: {expr}")
        await page.wait_for_timeout(50)


async def hold(page, key, ms):
    await page.keyboard.down(key)
    await page.wait_for_timeout(ms)
    await page.keyboard.up(key)


async def txt(page, sel):
    return (await page.locator(sel).first.inner_text()).replace("·", "")


async def sc_kit(page):
    k = await page.evaluate("({xp:K.xp, split:K.settings.split, sound:K.sound, lv:K.level('fék'), rank:K.rank().name})")
    check(k == {"xp": 0, "split": "auto", "sound": True, "lv": 2, "rank": "Bronz"}, f"broken shared saves repaired: {k}")
    m = json.loads(await page.evaluate("K.seen('fék'), localStorage.getItem('olvaso:mastery')"))
    check(m == {"fék": 4}, f"only valid word counts are kept: {m}")
    steps = await page.evaluate("""(() => { const out = []; for (let i = 0; i < 9; i++) { const h = K.word('gyors|tüzelés');
        out.push(h.includes('class="dot"') ? 2 : h.includes('class="p1"') ? 1 : 0); K.seen('gyors|tüzelés'); } return out; })()""")
    check(steps == [2, 2, 2, 2, 1, 1, 1, 1, 0], f"long words are split until mastered: {steps}")


async def sc_kit_weighting(page):
    # 'ritka' was never read right, the others 8 times: it must come much more often, and never twice in a row
    res = await page.evaluate("""(() => { const L = ['ritka', 'fék', 'lánc', 'nyereg'];
        let n = 0, prev = null, twice = 0;
        for (let i = 0; i < 400; i++) { const w = K.pickWord(L); if (w === 'ritka') n++; if (w === prev) twice++; prev = w; }
        return {n, twice}; })()""")
    check(res["twice"] == 0, f"the same word came twice in a row {res['twice']} times")
    check(res["n"] > 150, f"the rarely read word should come most often: {res['n']} of 400")


async def sc_bike_shop(page):
    zones = {"első gumi": "elso", "hátsó gumi": "hatso", "küllő": "hatso", "fék": "fek", "lánc": "lanc", "nyereg": "nyereg",
             "kormány": "kormany", "váltó": "valto", "lámpa": "lampa", "pedál": "pedal", "csengő": "csengo", "akku": "akku",
             "első kerék": "elso", "első szelep": "elso", "macska": "lampa"}
    complaint = await txt(page, "#complaint")
    zone = next((z for k, z in zones.items() if k in complaint), None)
    check(zone, f"complaint understood: {complaint}")
    await page.locator(f'.zone[data-z="{zone}"]').dispatch_event("click")
    await page.locator(".box").first.wait_for()
    for box in await page.locator(".box").all():
        if await page.locator(".box.yes").count():
            break
        await box.click()
        await page.wait_for_timeout(80)
    await page.locator("#fixb").wait_for()
    for _ in range(3):
        await page.keyboard.press("Space")
        await page.wait_for_timeout(250)
    await page.locator("#nx").wait_for(timeout=8000)
    check(int(await txt(page, "#money")) > 0, "the repair was paid")


async def sc_farm_delivery(page):
    await page.locator('[data-o="0"]').click()
    await page.locator('[data-k="repa"]').click()
    await page.locator('[data-k="repa"]').click()
    await page.locator("#give").click()
    check(await txt(page, "#money") == "24", "an exact delivery pays double")
    check("×1" in await txt(page, "#basket"), "two carrots left the stock")


async def sc_farm_tile(page):
    tile = page.locator(".tile").first
    for _ in range(3):
        await tile.click()
    check(await txt(page, "#money") == "18", "the seed was paid for")
    check(await page.locator(".tile").first.locator(".drop").count() == 0, "the tile was watered")


async def sc_dungeon(page):
    for k in ["ArrowUp", "ArrowLeft", "ArrowUp"]:
        await hold(page, k, 60)
        await page.wait_for_timeout(200)
    await page.locator('.icons button[data-e="gomba"]').click()
    check("a célhoz bekapcsolva" in await txt(page, "#ovc"), "the right picture turns on the compass")
    await page.locator("#ok").click()
    check("Hozz 3 gombát" in await txt(page, "#quest"), "the quest shows in the quest bar")


async def sc_invasion(page):
    await page.locator('[data-w="0"]').click()
    await page.wait_for_timeout(200)
    before = int(await txt(page, "#sun"))
    box = await page.locator("#cv").bounding_box()
    cs, after = box["width"] / 5, before
    # The sun counter is redrawn by the game loop, so wait for it. A falling sun may sit on the tapped
    # cell (the tap then collects it instead of planting), so a second empty cell is tried.
    for c, r in [(2, 6), (1, 7), (3, 5)]:
        card = page.locator('[data-k="borso"]')
        if await card.is_disabled():
            break
        await card.click()
        await page.mouse.click(box["x"] + cs * (c + .5), box["y"] + cs * .6 + cs * (r + .5))
        try:
            await wait_js(page, f"+document.querySelector('#sun').textContent <= {before - 75}", timeout=3000)
        except Exception:
            pass
        after = int(await txt(page, "#sun"))
        if after <= before - 75:
            break
    check(before - 100 <= after <= before - 75, f"planting costs sun: {before} -> {after}")


async def sc_brawl(page):
    await page.locator('[data-d="0"]').click()
    await page.locator("#go").click()
    await page.wait_for_timeout(2600)
    # A lassabb CI-gépen az ellenfél néha kitér; addig ütünk, amíg talál (legfeljebb 30 kör).
    hp = 100.0
    for _ in range(30):
        await hold(page, "d", 150)
        await hold(page, "j", 60)
        await hold(page, "k", 60)
        hp = float(await page.locator("#h1").evaluate("e => parseFloat(e.style.width)"))
        if hp < 100:
            break
    check(hp < 100, f"hits take the opponent's health ({hp}%)")


async def sc_sokoban(page):
    await page.locator('[data-l="0"]').click()
    await page.keyboard.press("ArrowRight")
    await page.keyboard.press("ArrowRight")
    await page.locator("#ovc", has_text="PÁLYA KÉSZ").wait_for(timeout=3000)
    saved = json.loads(await page.evaluate("localStorage.getItem('dobozmester:save')"))
    check(0 in saved["won"], f"the first Sokoban level is saved: {saved}")


async def sc_tank(page):
    await page.locator("#go").click()
    await hold(page, "Space", 500)
    shots = await page.locator("#score").get_attribute("data-shots")
    check(int(shots or 0) >= 1, f"the tank fires: {shots}")


PAD = """window.__pad = {id: 'test pad', index: 0, connected: true, mapping: 'standard', axes: [0, 0, 0, 0],
  buttons: Array.from({length: 17}, () => ({pressed: false, value: 0}))};
Object.defineProperty(navigator, 'getGamepads', {value: () => [window.__pad], configurable: true});"""


async def pad(page, button, ms=120):
    await page.evaluate(f"__pad.buttons[{button}].pressed = true; __pad.buttons[{button}].value = 1")
    await page.wait_for_timeout(ms)
    await page.evaluate(f"__pad.buttons[{button}].pressed = false; __pad.buttons[{button}].value = 0")
    await page.wait_for_timeout(120)


async def sc_tank_gamepad(page):
    await page.add_init_script(PAD)
    await page.reload()
    await page.evaluate("dispatchEvent(new Event('gamepadconnected'))")
    await page.wait_for_timeout(200)
    check(await page.locator("text=Kontroller csatlakoztatva").count() == 1, "the connected note shows")
    await pad(page, 0)                                   # A in the menu presses the highlighted button
    check(await page.locator("#ov").is_hidden(), "the A button starts the battle from the menu")
    await page.wait_for_timeout(1500)
    x0 = await page.evaluate("__tank.S.player.x")
    await pad(page, 15, 700)                             # d-pad right drives the tank
    check(await page.evaluate("__tank.S.player.x") != x0, "the d-pad moves the tank")
    await pad(page, 0, 500)                              # A fires
    shots = await page.locator("#score").get_attribute("data-shots")
    check(int(shots or 0) >= 1, f"the A button fires: {shots}")


async def sc_tank_over(page):
    await page.locator("#go").click()
    await page.evaluate("__tank.S.lives = 1; __tank.S.player.shield = 0")
    await page.evaluate("(() => { const S = __tank.S; S.bullets.push({x: S.player.x + 6, y: S.player.y + 6, dir: 0, spd: .1, owner: null, enemy: true, steel: false}); })()")
    await page.locator("#ovc", has_text="VÉGE").wait_for(timeout=6000)
    await page.locator("#ovNew").click()
    check(await page.locator("#ov").is_hidden(), "New game closes the game-over window")


async def sc_caveman(page):
    await page.locator("#ovNew").click()
    x0 = await page.evaluate("__kk.S.p.x")
    await hold(page, "ArrowRight", 1200)
    x1 = await page.evaluate("__kk.S.p.x")
    check(x1 > x0 + 40, f"the caveman walks right ({x0} -> {x1})")
    saved = json.loads(await page.evaluate("localStorage.getItem('kokori-kaland:save')"))
    check(saved["cur"]["lvl"] == 0, f"the run is saved: {saved}")


async def sc_caveman_calm(page):
    await page.locator("#ovNew").click()
    await page.evaluate("__kk.hurt()")
    check(await page.evaluate("__kk.S.shake") > 0, "a hit shakes the screen with normal motion")
    await page.emulate_media(reduced_motion="reduce")
    await page.reload()
    await page.locator("#ovNew, #ovGo, #ov .btn.hot").first.click()
    await page.evaluate("__kk.S.p.inv = 0; __kk.S.shake = 0; __kk.hurt()")
    check(await page.evaluate("__kk.S.shake") == 0, "reduced motion: a hit does not shake the screen")


async def sc_bricks_swipe(page):
    await page.locator('[data-diff="normal"]').click()
    before = int(await txt(page, "#level"))
    box = await page.locator("#cv").bounding_box()
    x, y = box["x"] + box["width"] * .5, box["y"] + box["height"] * .95
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x - box["width"] * .2, y - box["height"] * .5, steps=6)
    await page.mouse.up()
    await wait_js(page, f"+document.querySelector('#level').textContent > {before}", timeout=30000)
    saved = json.loads(await page.evaluate("localStorage.getItem('tegla-save')"))
    check(saved["level"] == before + 1, f"the round is saved: {saved.get('level')}")
    await page.reload()
    await page.wait_for_timeout(300)
    check(int(await txt(page, "#level")) == before + 1, "the saved round comes back after a reload")


async def sc_bricks_keys(page):
    await page.locator('[data-diff="normal"]').click()
    await page.evaluate("document.activeElement && document.activeElement.blur()")
    before = int(await txt(page, "#level"))
    for _ in range(6):
        await page.keyboard.press("ArrowLeft")
    await page.keyboard.press("Space")
    await wait_js(page, f"+document.querySelector('#level').textContent > {before}", timeout=30000)
    await page.locator("#sndBtn").click()
    check(await page.evaluate("localStorage.getItem('tegla-sound')") == "0", "muting is saved")
    await page.reload()
    check(await page.locator("#sndBtn").get_attribute("aria-pressed") == "false", "the game stays muted after a reload")


async def sc_breakout(page):
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    for lives in (2, 1, 0):
        await page.keyboard.press("Space")
        await page.wait_for_timeout(150)
        # the ball is sent past the paddle, the real physics has to notice it falling out
        await page.evaluate("""(() => { const F = __falbonto, G = F.G, pd = G.paddle;
            G.balls.forEach(b => { b.stuck = false; b.x = pd.x > 5 ? 0.5 : 9.5; b.y = F.PY + F.PH + 0.5; b.vx = 0; b.vy = 12; }); })()""")
        await wait_js(page, f"__falbonto.G.lives === {lives}", timeout=5000)
        hearts = (await txt(page, "#lives")).count("♥")
        check(hearts == lives, f"the lives counter shows {lives}: {hearts}")
    await page.locator("#ov h2", has_text="Vége").wait_for(timeout=3000)
    check(await page.evaluate("localStorage.getItem('falbonto-save')") is None, "the save is cleared at game over")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await txt(page, "#lives") == "♥♥♥", "a new game starts with three lives")


async def sc_snake(page):
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    # an apple right in front of the head: the real step has to eat it and grow
    await page.evaluate("(() => { const G = __kigyo.G; G.food = [G.s[0][0] + 1, G.s[0][1]]; })()")
    await page.keyboard.press("ArrowRight")  # the direction it already faces just starts it
    await wait_js(page, "__kigyo.G.eat === 1", timeout=3000)
    check(await page.evaluate("__kigyo.G.s.length") == 4, "eating an apple makes the snake longer")
    check(await txt(page, "#score") == "1", "the score shows 1")
    saved = json.loads(await page.evaluate("localStorage.getItem('kigyo-save')"))
    check(saved and saved["eat"] == 1, "the game is saved after an apple")
    await page.keyboard.press("Space")
    await page.locator("#ov h2", has_text="Szünet").wait_for(timeout=2000)
    await page.reload()
    await page.locator('#card button[data-act="cont"]').click()
    check(await page.evaluate("[__kigyo.G.eat, __kigyo.G.s.length, __kigyo.G.phase]") == [1, 4, "wait"],
          "the game continues after a reload, waiting for a direction")
    # head straight into the wall: the game has to end
    await page.evaluate("(() => { const G = __kigyo.G; G.food = [0, 0]; })()")
    await page.keyboard.press("ArrowUp")
    await page.locator("#ov h2", has_text="Vége").wait_for(timeout=6000)
    check(await page.evaluate("localStorage.getItem('kigyo-save')") is None, "the save is cleared at game over")
    check(await page.evaluate("JSON.parse(localStorage.getItem('kigyo-best'))['2']") >= 1, "the record is saved")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await page.evaluate("[__kigyo.G.score, __kigyo.G.s.length]") == [0, 3], "a new game starts from zero")


async def sc_baby(page):
    await page.locator('#card button[data-act="play"]').click()
    check(await page.locator("#ov").is_hidden(), "Play closes the menu")
    check(await page.locator("#lock").is_visible(), "the lock shows while playing")
    await wait_js(page, "__baba.G.fruits.length > 0", timeout=4000)
    box = await page.locator("#cv").bounding_box()
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    total = "__baba.S.total"
    # a tap on a fruit cuts it in two
    await page.evaluate(f"__baba.put({box['width'] / 2}, {box['height'] / 2}, 0)")
    await page.mouse.click(cx, cy)
    check(await page.evaluate(f"[{total}, __baba.G.fruits.length, __baba.G.halves.length]") == [1, 0, 2],
          "a tap cuts the fruit into two halves")
    # a swipe across a fruit cuts it too
    await page.evaluate(f"__baba.put({box['width'] / 2}, {box['height'] / 2}, 2)")
    await page.mouse.move(cx - 120, cy - 10)
    await page.mouse.down()
    await page.mouse.move(cx + 120, cy + 10, steps=8)
    await page.mouse.up()
    check(await page.evaluate(total) == 2, "a swipe cuts the fruit")
    # a tap on the empty sky does nothing bad, just sparkles
    await page.mouse.click(box["x"] + 30, box["y"] + box["height"] - 30)
    check(await page.evaluate(total) == 2, "a tap on the sky cuts nothing")
    # any key cuts the highest fruit
    await page.evaluate(f"__baba.put({box['width'] / 2}, {box['height'] / 3}, 6)")
    await page.keyboard.press("KeyF")
    check(await page.evaluate(total) == 3, "a key press cuts a fruit")
    saved = json.loads(await page.evaluate("localStorage.getItem('pici-gyumolcsvago-save')"))
    check(saved["total"] == 3, "the counter is saved")
    cut = f"(() => {{ __baba.put({box['width'] / 2}, {box['height'] / 2}, 1); __baba.slice(0); }})()"
    for _ in range(6):
        await page.evaluate(cut)
    check(await page.evaluate(f"[{total}, __baba.G.party > 0]") == [9, False], "no party before the tenth fruit")
    # the milestone counts from the saved total: 9 saved, reload, the next fruit is the tenth
    await page.reload()
    check(await page.evaluate(f"[{total}, __baba.G.party > 0]") == [9, False], "a reload neither resets nor parties")
    await page.locator('#card button[data-act="play"]').click()
    await page.evaluate(cut)
    check(await page.evaluate(f"[{total}, __baba.G.party > 0]") == [10, True], "the tenth fruit parties after a reload")
    await page.reload()
    check(await page.evaluate("__baba.G.party > 0") is False, "reloading at ten does not party again")
    await page.locator('#card button[data-act="play"]').click()
    for _ in range(9):
        await page.evaluate(cut)
    check(await page.evaluate("__baba.G.party > 0") is False, "no party at 19")
    await page.evaluate(cut)
    check(await page.evaluate(f"[{total}, __baba.G.party > 0]") == [20, True], "the twentieth fruit parties")
    # the menu only opens on a long press, the same way for the lock, Escape and the controller's Start
    await page.locator("#lock").click()
    await page.wait_for_timeout(300)
    check(await page.locator("#ov").is_hidden(), "a short tap on the lock does not open the menu")
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(300)
    check(await page.locator("#ov").is_hidden(), "a short Escape does not open the menu")
    lb = await page.locator("#lock").bounding_box()
    await page.mouse.move(lb["x"] + lb["width"] / 2, lb["y"] + lb["height"] / 2)
    await page.mouse.down()
    await page.wait_for_timeout(1800)
    await page.mouse.up()
    check(await page.locator("#ov").is_visible(), "holding the lock opens the menu")
    check(await txt(page, "#tot") == "20", "the menu shows the counter")
    await page.keyboard.press("Escape")
    check(await page.locator("#ov").is_hidden(), "Escape continues the game")
    await page.keyboard.down("Escape")
    await page.wait_for_timeout(1800)
    await page.keyboard.up("Escape")
    check(await page.locator("#ov").is_visible(), "holding Escape opens the menu")
    # settings and counter survive a reload
    await page.locator('#card button[data-speed="gyors"]').click()
    await page.locator('#card button[data-act="snd"]').click()
    await page.reload()
    check(await page.evaluate("[__baba.S.total, __baba.S.speed, __baba.S.sound]") == [20, "gyors", False],
          "counter, speed and sound are kept after a reload")
    # resetting the counter needs two taps
    await page.locator('#card button[data-act="reset"]').click()
    check(await page.evaluate("__baba.S.total") == 20, "one tap does not reset the counter")
    await page.locator('#card button[data-act="reset"]').click()
    check(await txt(page, "#tot") == "0", "the second tap resets the counter")


async def sc_baby_gamepad(page):
    await page.add_init_script(PAD)
    await page.reload()
    await page.evaluate("dispatchEvent(new Event('gamepadconnected'))")
    await page.locator('#card button[data-act="play"]').click()
    await page.wait_for_timeout(200)
    await pad(page, 9, 300)
    check(await page.locator("#ov").is_hidden(), "a short Start does not open the menu")
    await pad(page, 9, 1900)
    check(await page.locator("#ov").is_visible(), "holding Start opens the menu")


async def sc_baby_broken(page):
    check(await page.evaluate("[__baba.S.total, __baba.S.speed, __baba.S.sound]") == [0, "lassu", True],
          "a broken save falls back to the defaults")
    await page.locator('#card button[data-act="play"]').click()
    await wait_js(page, "__baba.G.fruits.length > 0", timeout=4000)

async def sc_snake_swipe(page):
    await page.locator('#card button[data-act="wrap"]').click()
    await page.locator('#card button[data-act="new"]').click()
    box = await page.locator("#cv").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x, y - 60, steps=5)
    await page.mouse.up()
    await wait_js(page, "__kigyo.G.d[1] === -1", timeout=2000)
    # with the wrap-around wall the snake comes back on the other side instead of dying
    await wait_js(page, "__kigyo.G.s[0][1] === __kigyo.N - 1", timeout=6000)
    check(await page.evaluate("__kigyo.G.phase") == "play", "the wrap-around wall does not end the game")


FREE_ARROW = "(() => { const G = __nyilak.G; const a = G.arrows.find(a => !a.gone && __nyilak.rayHit(a.cells, a.dir, G.occ, G.w, G.h).id < 0); return a ? a.id : -1; })()"
BLOCKED_ARROW = "(() => { const G = __nyilak.G; const a = G.arrows.find(a => !a.gone && __nyilak.rayHit(a.cells, a.dir, G.occ, G.w, G.h).id >= 0); return a ? a.id : -1; })()"


async def sc_arrows(page):
    await page.locator('#card button[data-act="play"]').click()
    check(await page.locator("#ov").is_hidden(), "Play closes the menu")
    # a free arrow slides out, by a real click on its tail cell
    aid = await page.evaluate(FREE_ARROW)
    box = await page.locator("#cv").bounding_box()
    x, y = await page.evaluate(f"""(() => {{ const G = __nyilak.G, c = G.arrows[{aid}].cells[0], cv = document.getElementById('cv').getBoundingClientRect();
      const cell = Math.floor(Math.min((cv.width-8)/G.w, (cv.height-8)/G.h, 64)), ox = Math.round((cv.width-cell*G.w)/2), oy = Math.round((cv.height-cell*G.h)/2);
      return [ox + (c[0]+.5)*cell, oy + (c[1]+.5)*cell]; }})()""")
    await page.mouse.click(box["x"] + x, box["y"] + y)
    check(await page.evaluate(f"__nyilak.G.arrows[{aid}].gone"), "a click on a free arrow takes it off the board")
    # a blocked arrow costs a heart and stays
    bid = await page.evaluate(BLOCKED_ARROW)
    check(bid >= 0, "level 1 has a blocked arrow at the start")
    await page.evaluate(f"__nyilak.tap({bid})")
    check(await page.evaluate(f"[__nyilak.G.hearts, __nyilak.G.arrows[{bid}].gone]") == [2, False], "a blocked arrow costs a heart and stays")
    # the half-done level survives a reload
    await page.reload()
    await page.locator('#card button[data-act="cont"]').click()
    check(await page.evaluate(f"[__nyilak.G.hearts, __nyilak.G.arrows[{aid}].gone, __nyilak.G.miss]") == [2, True, True], "the level survives a reload")
    # a hint marks a free arrow
    await page.locator("#hintBtn").click()
    check(await page.evaluate("__nyilak.G.hint >= 0 && __nyilak.G.hints === 2"), "the hint marks an arrow and is counted")
    # clear the board: the win window, 2 stars, level 2 unlocked
    for _ in range(80):
        i = await page.evaluate(FREE_ARROW)
        if i < 0:
            break
        await page.evaluate(f"__nyilak.tap({i})")
    await wait_js(page, "!document.getElementById('ov').hidden", timeout=3000)
    check(await page.evaluate("__nyilak.G.phase") == "won", "an empty board wins the level")
    check(await page.evaluate("JSON.parse(localStorage.getItem('nyilak-prog'))") == {"max": 2, "stars": {"1": 2}}, "progress and stars are saved")
    check(await page.evaluate("localStorage.getItem('nyilak-save')") is None, "the level save is cleared after a win")
    await page.locator('#card button[data-act="nextlvl"]').click()
    # three blocked taps lose the level, Again restarts it
    for _ in range(3):
        await page.evaluate(f"__nyilak.tap({await page.evaluate(BLOCKED_ARROW)})")
    await wait_js(page, "!document.getElementById('ov').hidden", timeout=3000)
    check(await page.evaluate("[__nyilak.G.phase, __nyilak.G.lvl]") == ["lost", 2], "the third mistake loses the level")
    await page.locator('#card button[data-act="retry"]').click()
    check(await page.evaluate("[__nyilak.G.hearts, __nyilak.G.arrows.some(a => a.gone)]") == [3, False], "Again restarts the level with three hearts")


async def sc_arrows_keys(page):
    await page.locator('#card button[data-act="play"]').click()
    await page.keyboard.press("ArrowRight")     # the first key puts the cursor on an arrow head
    await page.keyboard.press(" ")
    check(await page.evaluate("__nyilak.G.arrows.some(a => a.gone) || __nyilak.G.hearts === 2"), "Space taps the arrow under the cursor")
    await page.keyboard.press("Escape")
    check(await page.evaluate("__nyilak.G.phase") == "pause", "Escape pauses")
    await page.keyboard.press("Escape")
    check(await page.evaluate("__nyilak.G.phase") == "play" and await page.locator("#ov").is_hidden(), "Escape resumes")

async def sc_pinball(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.locator('#card button[data-act="go"]').click()
    check(await page.locator("#ov").is_hidden(), "Start closes the window")
    await hold(page, "Space", 600)
    await wait_js(page, "__flipper.G.ball.state === 'play'", timeout=3000)
    for balls in (2, 1, 0):
        # the ball is sent below the flippers, the real drain check has to notice it
        await page.evaluate("__flipper.drain()")
        await wait_js(page, f"__flipper.G.balls === {balls}", timeout=3000)
        if balls:
            check((await txt(page, "#balls")).count("●") == balls, f"the ball counter shows {balls}")
            check(await page.evaluate("__flipper.G.ball.state") == "plunger", "the next ball waits in the shooter lane")
    await page.locator("#ov h2", has_text="Vége").wait_for(timeout=3000)
    check(await page.evaluate("localStorage.getItem('flipper-save')") is None, "the save is cleared at game over")
    await page.locator('#card button[data-act="new"]').click()
    await page.locator('#card button[data-act="go"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await txt(page, "#balls") == "●●●", "a new game starts with three balls")


async def sc_pinball_tables(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.locator('#card button[data-act="go"]').click()
    await page.evaluate("__flipper.finish()")
    await page.locator("#ov h2", has_text="Asztal kész").wait_for(timeout=4000)
    check(await page.evaluate("localStorage.getItem('flipper-unlocked')") == "1", "the next table is unlocked")
    await page.locator('#card button[data-act="go"]').click()
    check(await page.evaluate("__flipper.T.i") == 1, "the second table is built")
    check(await page.evaluate("__flipper.G.balls") == 4, "a cleared table gives an extra ball")
    await page.reload()
    await page.locator('#card button[data-act="cont"]', has_text="Kristálybarlang").click()
    await page.locator('#card button[data-act="go"]').click()
    check(await page.evaluate("[__flipper.G.table, __flipper.G.balls]") == [1, 4], "the game continues on table 2 after a reload")


def solve_region_puzzle(n, reg):
    """Independent solver for Gyémántbánya and Kincsvadász: one per row, column and region,
    none touching. Returns every solution (stops at two)."""
    out = []

    def place(r, prev, cols, regs, sol):
        if len(out) > 1:
            return
        if r == n:
            out.append(sol[:])
            return
        for c in range(n):
            g = reg[r * n + c]
            if c in cols or g in regs or (r and abs(c - prev) <= 1):
                continue
            place(r + 1, c, cols | {c}, regs | {g}, sol + [c])
    place(0, -9, frozenset(), frozenset(), [])
    return out


async def sc_region_puzzle(page, win_text):
    # the board is generated behind a short "drawing the map" window; wait until it is ready
    await wait_js(page, "document.querySelectorAll('#board .cell').length > 0 && document.getElementById('overlay').hidden", 15000)
    labels = await page.locator("#board .cell").evaluate_all("cs => cs.map(c => c.getAttribute('aria-label'))")
    n = int(len(labels) ** .5)
    check(n * n == len(labels) and n >= 6, f"a square board: {len(labels)} cells")
    names = [lab.split(", ")[2] for lab in labels]
    ids = {nm: k for k, nm in enumerate(dict.fromkeys(names))}
    check(len(ids) == n, f"{n} regions on the board: {len(ids)}")
    sols = solve_region_puzzle(n, [ids[nm] for nm in names])
    check(len(sols) == 1, f"the board has exactly one solution: {len(sols)}")
    sol = sols[0]
    cells = page.locator("#board .cell")
    wrong = next(r * n + c for r in range(n) for c in range(n) if c != sol[r])
    await cells.nth(wrong).click()
    check(await page.locator("#hearts").get_attribute("aria-label") == "2 élet", "a wrong cell takes a heart")
    if await page.locator("#overlay").is_visible():
        await page.locator("#overlay button").first.click()
    for r, c in enumerate(sol):
        await cells.nth(r * n + c).click()
    await page.locator("#overlay", has_text=win_text).wait_for(timeout=4000)


async def sc_gems(page):
    await sc_region_puzzle(page, "Megvan mind!")


async def sc_treasure(page):
    await sc_region_puzzle(page, "TELJESÍTVE")


async def sc_letter_mine(page):
    await page.locator('[data-a="start"][data-v="r1"]').first.click()
    for _ in range(12):
        if await page.evaluate("view") != "play":
            break
        kind = await page.evaluate("P.task.type")
        if await page.locator('[data-a="pick"]').count():
            ok = await page.evaluate("P.opts.findIndex(o => o.ok)")
            await page.locator(f'[data-a="pick"][data-v="{ok}"]').click()
        elif await page.locator('[data-a="put"]').count():
            for k in range(await page.evaluate("P.task.s.length")):
                await page.locator(f'[data-a="put"][data-v="{k}"]').click()
            await page.locator('[data-a="check"]').click()
        elif await page.locator('[data-a="mword"]').count():
            for i in range(await page.evaluate("P.task.pairs.length")):
                await page.locator(f'[data-a="mword"][data-v="{i}"]').click()
                await page.locator(f'[data-a="mpic"][data-v="{i}"]').click()
        else:
            raise Fail(f"unknown task type on screen: {kind}")
        await page.locator('[data-a="next"]').click()
    check(await page.evaluate("view") == "sum", "the round ends on the summary screen")
    xp = json.loads(await page.evaluate("localStorage.getItem('betubanya_v1')"))["xp"]
    check(xp == 50, f"five right first answers give 50 XP: {xp}")
    await page.reload()
    check(json.loads(await page.evaluate("localStorage.getItem('betubanya_v1')"))["xp"] == 50, "XP kept after a reload")
    check(await page.evaluate("S.xp") == 50, "the game reads the saved XP back")
    # teacher PIN: set it twice, then it must be asked again and a wrong one refused
    for pin in ("2468", "2468"):
        if await page.evaluate("view") != "pin":
            await page.evaluate("ACT.go('pin')")
        for d in pin:
            await page.locator(f'[data-a="pin"][data-v="{d}"]').click()
        await page.wait_for_timeout(300)
    check(await page.evaluate("view") == "teacher", "the PIN is set after typing it twice")
    await page.reload()
    await page.evaluate("ACT.go('pin')")
    for d in "1111":
        await page.locator(f'[data-a="pin"][data-v="{d}"]').click()
    await page.wait_for_timeout(300)
    check(await page.evaluate("view") == "pin", "a wrong PIN is refused")
    for d in "2468":
        await page.locator(f'[data-a="pin"][data-v="{d}"]').click()
    await page.wait_for_timeout(300)
    check(await page.evaluate("view") == "teacher", "the saved PIN opens the teacher view")


async def sc_cornhole(page):
    await page.locator("#start-button").click()
    hole = page.locator('.bag-btn[data-team="0"][data-type="0"][data-delta="1"]')
    await hole.click()                                  # red: 1 in the hole = 3
    await page.locator('.bag-btn[data-team="1"][data-type="1"][data-delta="1"]').click()   # blue: 1 on board = 1
    await page.locator("#save-round-button").click()
    await hole.click()
    await page.locator("#save-round-button").click()
    scores = [await txt(page, "#g-score1"), await txt(page, "#g-score2")]
    check(scores == ["5", "0"], f"ACL scoring after two rounds: {scores}")
    await page.locator("#undo-button").click()
    await page.wait_for_timeout(200)
    check(await txt(page, "#g-score1") == "2", "undo takes back the last round")
    await page.reload()
    await page.wait_for_timeout(300)
    check(await txt(page, "#g-score1") == "2", "the match goes on after a reload")


async def sc_cornhole_broken(page):
    check(await page.locator("#screen-setup").is_visible(), "a broken save starts at the new match screen")
    await page.locator("#start-button").click()
    check(await txt(page, "#g-score1") == "0", "the new match starts from zero")


async def sc_rotate(page):
    # a phone held upright: start a battle, then turn the phone on its side and back
    ctx = await page.context.browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True, is_mobile=True)
    try:
        p = await ctx.new_page()
        await p.goto(page.url)
        hint = p.locator(".rotate-hint")
        check(await hint.count() == 1 and await hint.is_hidden(), "no turn-the-phone hint when the phone is upright")
        await p.locator("#go").click()
        await p.wait_for_timeout(600)
        await p.set_viewport_size({"width": 780, "height": 390})
        await hint.wait_for(state="visible", timeout=3000)
        check("Szünet" in await txt(p, "#ovc"), "the game pauses while the phone lies on its side")
        await p.set_viewport_size({"width": 390, "height": 780})
        await hint.wait_for(state="hidden", timeout=3000)
    finally:
        await ctx.close()
    # a wide desktop window never shows it
    await page.set_viewport_size({"width": 1280, "height": 400})
    await page.wait_for_timeout(200)
    check(await page.locator(".rotate-hint").is_hidden(), "no hint in a wide desktop window")


async def sc_horde(page):
    await page.locator("#go").click()
    await page.wait_for_timeout(3500)
    check(int(await txt(page, "#men")) >= 1, "the squad is alive")
    await page.locator("#pauseBtn").click()
    check("Szünet" in await txt(page, "#ovc"), "pause opens")


async def sc_horde_ultra(page):
    await page.locator('[data-df="ultra"]').click()
    check(await page.locator('[data-df="ultra"]').get_attribute("aria-pressed") == "true", "Ultra is selected")
    saved = json.loads(await page.evaluate("localStorage.getItem('horda:save')"))
    check(saved.get("diff") == "ultra", f"difficulty saved: {saved}")
    await page.reload()
    check(await page.locator('[data-df="ultra"]').get_attribute("aria-pressed") == "true", "Ultra kept after reload")
    await page.locator("#go").click()
    # game time follows the frame rate: on a busy CI machine the swarm needs more than a minute
    await page.locator("#ovc", has_text="ELESTETEK").wait_for(timeout=120000)
    check("Ultra" in await txt(page, "#ovc"), "game over shows the level")
    saved = json.loads(await page.evaluate("localStorage.getItem('horda:save')"))
    check(saved["rec"]["ultra"]["best"] > 0 and saved["best"] == 0, f"Ultra record kept apart from Alap: {saved}")


async def sc_trap_1(page):
    await page.locator("#go").click()
    await page.wait_for_timeout(200)
    await page.keyboard.down("ArrowRight")      # game time follows the frame rate, so wait for the result
    await page.locator("#ovc", has_text="PÁLYA 1 · KÉSZ").wait_for(timeout=15000)
    await page.keyboard.up("ArrowRight")
    saved = json.loads(await page.evaluate("localStorage.getItem('csapda:save')"))
    check(saved["done"].get("0") == 0, f"level 1 saved as done with 0 deaths: {saved}")


async def sc_trap_2(page):
    await page.locator('[data-l="1"]').click()
    await page.wait_for_timeout(200)
    await page.keyboard.down("ArrowRight")
    await wait_js(page, "document.querySelector('#deaths').textContent === '1'", timeout=15000)
    await page.keyboard.up("ArrowRight")


async def sc_arena(page):
    await page.locator('[data-m="0"]').click()
    await page.wait_for_timeout(300)
    await hold(page, "d", 1200)
    check(re.fullmatch(r"\d+", await txt(page, "#left")), "the robot counter shows")


async def sc_downhill(page):
    await page.locator('[data-t="0"]').click()
    await wait_js(page, "+document.querySelector('#time').textContent > 0", timeout=20000)
    await hold(page, "ArrowLeft", 100)


FARM = dict(money=20, xp=0, lvl=1, size=0, tiles=[], inv={}, orders=[], seed="repa", intro=True, seen={}, t=0)

async def sc_maze_timeout(page):
    await page.click("#bResume")
    await page.wait_for_timeout(1500)
    check(await txt(page, "#lives") == "♥♥", "running out of time does not take a life")
    check(await page.locator("#ovOver").is_hidden(), "the game ended with lives left")


async def sc_maze_over(page):
    await page.click("#bResume")
    await page.wait_for_timeout(1500)
    check(await page.locator("#ovOver").is_visible(), "no end window after the last life")
    await page.click("#bNew")
    await page.wait_for_timeout(300)
    check(await page.locator("#ovOver").is_hidden(), "New game does not close the end window")
    check(await txt(page, "#lives") == "♥♥♥", "a new game does not start with three lives")


async def sc_maze_walk(page):
    await page.click("#bStart")
    # stop at the first step that moved the player (a walk could lead back to the start in some mazes);
    # a busy test machine drops frames, so the keys are held longer on each round
    moved = "(()=>{const s=JSON.parse(localStorage.getItem('e-utveszto-save')||'{}');return s.px!==1||s.py!==1})()"
    for ms in (260, 400, 600):
        for key in ["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"] * 2:
            await hold(page, key, ms)
            await page.wait_for_timeout(250)
            if await page.evaluate(moved):
                break
        if await page.evaluate(moved):
            break
    await page.wait_for_timeout(1300)
    before = json.loads(await page.evaluate("localStorage.getItem('e-utveszto-save')"))
    check((before["px"], before["py"]) != (1, 1), "the keys do not move the player")
    await page.reload()
    await page.wait_for_timeout(400)
    after = json.loads(await page.evaluate("localStorage.getItem('e-utveszto-save')"))
    check(await page.locator("#ovPause").is_visible(), "a saved game does not come back paused")
    check((after["px"], after["py"], after["seed"]) == (before["px"], before["py"], before["seed"]),
          "the saved position or maze is not restored")


MAZE = {"v": 1, "lvl": 1, "lives": 3, "score": 0, "seed": 12345, "px": 1, "py": 1, "time": 0.5, "got": [], "map": 0}


def solitaire_save(game, **kv):
    return save(**{"pasziansz:save": {"v": 1, "sound": False, "variant": "k1", **kv, "game": game}})


def ksave(path):
    return json.loads(path or "null")


async def sc_solitaire_draw(page):
    await page.locator('[data-v="k1"]').click()
    await page.locator("#ov").wait_for(state="hidden", timeout=15000)
    await page.wait_for_timeout(700)
    g = (await page.evaluate("JSON.parse(localStorage.getItem('pasziansz:save'))"))["game"]
    check(g and g["vid"] == "k1" and len(g["st"]["t"]) == 7 and g["ver"], f"a checked Klondike deal starts: {g and g['vid']}")
    stock = len(g["st"]["s"])
    await page.locator(".slot.stock").click(force=True)
    await page.wait_for_timeout(400)
    g2 = (await page.evaluate("JSON.parse(localStorage.getItem('pasziansz:save'))"))["game"]
    check(len(g2["st"]["s"]) == stock - 1 and g2["mv"] == 1, f"a tap on the stock draws one card: {stock} -> {len(g2['st']['s'])}")
    await page.locator("#undo").click()
    await page.wait_for_timeout(300)
    g3 = (await page.evaluate("JSON.parse(localStorage.getItem('pasziansz:save'))"))["game"]
    check(len(g3["st"]["s"]) == stock and g3["mv"] == 0, "undo puts the card back")
    await page.locator(".slot.stock").click(force=True)
    await page.wait_for_timeout(300)
    await page.reload()
    await page.wait_for_timeout(500)
    g4 = (await page.evaluate("JSON.parse(localStorage.getItem('pasziansz:save'))"))["game"]
    check(await page.locator("#ov").is_hidden() and g4["seed"] == g["seed"] and len(g4["st"]["s"]) == stock - 1,
          "the game comes back after a reload")
    await page.keyboard.press("t")
    await page.locator(".cd.hl, .slot.hl").first.wait_for(timeout=5000)


# Klondike, one move from the end: the ♥ queen has to be dragged onto the ♣ king (automatic moves are off)
NEAR_WIN = {"vid": "k1", "seed": 7, "ver": True, "mv": 40, "time": 95, "started": True, "hist": [],
            "st": {"t": [[51], [24], [25], [], [], [], []], "d": [0] * 7,
                   "f": [list(range(13)), list(range(13, 24)), list(range(26, 39)), list(range(39, 51))],
                   "s": [], "w": [], "c": []}}


async def sc_solitaire_win(page):
    q = page.locator('.cd[data-id="24"]')
    k = page.locator('.cd[data-id="51"]')
    a, b = await q.bounding_box(), await k.bounding_box()
    await page.mouse.move(a["x"] + a["width"] / 2, a["y"] + 10)
    await page.mouse.down()
    for i in range(1, 9):
        await page.mouse.move(a["x"] + a["width"] / 2 + (b["x"] - a["x"]) * i / 8, a["y"] + 10 + (b["y"] + 25 - a["y"]) * i / 8)
        await page.wait_for_timeout(20)
    await page.mouse.up()
    await page.locator("#ovc", has_text="Nyertél").wait_for(timeout=6000)
    s = json.loads(await page.evaluate("localStorage.getItem('pasziansz:save')"))
    check(s["stats"]["k1"]["w"] == 1 and s["game"] is None, f"the win is counted: {s['stats']}")
    await page.locator('#ovc [data-a="again"]').click()
    await page.locator("#ov").wait_for(state="hidden", timeout=15000)
    s = json.loads(await page.evaluate("localStorage.getItem('pasziansz:save')"))
    check(s["game"] and s["game"]["mv"] == 0, "New game deals a fresh game")


async def sc_solitaire_stuck(page):
    await page.locator('.cd[data-id="16"]').click()
    await page.locator("#ovc", has_text="Elakadtál").wait_for(timeout=4000)
    await page.locator('#ovc [data-a="undo"]').click()
    await page.locator("#ov").wait_for(state="hidden", timeout=3000)
    g = json.loads(await page.evaluate("localStorage.getItem('pasziansz:save')"))["game"]
    check(g["st"]["t"][6][-1] == 16 and g["st"]["t"][0][-1] == 4, "undo in the stuck window takes the move back")


def _stuck_deal():
    """Klondike, stock empty: after the ♥4 goes onto the ♠5 only black cards are on top and nothing can move."""
    tops = [4, 43, 8, 47, 10, 49]  # ♠5 ♣5 ♠9 ♣9 ♠J ♣J
    rest = [c for c in range(52) if c not in tops + [16, 45]]
    cols = [rest[k::7] for k in range(7)]
    for k in range(6):
        cols[k].append(tops[k])
    cols[6] += [45, 16]  # ♣7 face down under the ♥4
    return {"vid": "k1", "seed": 3, "ver": True, "mv": 5, "time": 20, "started": True, "hist": [],
            "st": {"t": cols, "d": [len(c) - 1 for c in cols], "f": [[], [], [], []], "s": [], "w": [], "c": []}}


async def sc_rocks(page):
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    check(await page.evaluate("__kozapor.G.rocks.length") == 4, "the first wave has four big rocks")
    # one rock right in front of the nose: holding Space has to split it
    await page.evaluate("""(() => { const G = __kozapor.G, s = G.ship; G.rocks.length = 1;
        Object.assign(G.rocks[0], {x: s.x, y: s.y - 70, vx: 0, vy: 0}); })()""")
    # Space stays down only until the first split; the bullets still in flight are cleared, otherwise they can
    # shoot the two halves to dust as well (on a slow runner this made the test flaky)
    await page.keyboard.down("Space")
    try:
        await wait_js(page, "(G => G.score >= 20 && (G.bullets.length = 0, true))(__kozapor.G)", timeout=3000)
    finally:
        await page.keyboard.up("Space")
    check(await page.evaluate("__kozapor.G.rocks.length") >= 2, "the big rock splits in two")
    check(await txt(page, "#score") != "0", "the score shows the hit")
    # a rock on the ship (after the start-up shield) takes a life
    await page.evaluate("""(() => { const G = __kozapor.G, s = G.ship; s.inv = 0;
        Object.assign(G.rocks[0], {x: s.x, y: s.y, vx: 0, vy: 0}); })()""")
    await wait_js(page, "__kozapor.G.lives === 2", timeout=2000)
    check(await txt(page, "#lives") == "♥♥", "the life counter shows two hearts")
    await page.keyboard.press("Escape")
    await page.locator("#ov h2", has_text="Szünet").wait_for(timeout=2000)
    score = await page.evaluate("__kozapor.G.score")
    await page.reload()
    await page.locator('#card button[data-act="cont"]').click()
    check(await page.evaluate("[__kozapor.G.score, __kozapor.G.lives, __kozapor.G.wave]") == [score, 2, 1],
          "the game continues after a reload with the same score and lives")
    await page.evaluate("(() => { __kozapor.G.lives = 1; __kozapor.G.ship.inv = 0; __kozapor.killShip(); })()")
    await page.locator("#ov h2", has_text="Vége").wait_for(timeout=4000)
    check(await page.evaluate("localStorage.getItem('kozapor-save')") is None, "the save is cleared at game over")
    check(int(await page.evaluate("localStorage.getItem('kozapor-best')")) == score, "the record is saved")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await page.evaluate("[__kozapor.G.score, __kozapor.G.lives]") == [0, 3], "a new game starts from zero")


async def sc_rocks_touch(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate("__kozapor.G.ship.inv = 9")
    a0 = await page.evaluate("__kozapor.G.ship.a")
    await page.evaluate("document.querySelector('.pad').style.display = 'flex'")  # the pad only shows on touch screens
    btn = page.locator('.pad button[data-k="right"]')
    box = await btn.bounding_box()
    await page.mouse.move(box["x"] + 20, box["y"] + 20)
    await page.mouse.down()
    await page.wait_for_timeout(400)
    await page.mouse.up()
    check(await page.evaluate("__kozapor.G.ship.a") > a0 + 0.8, "holding the turn button turns the ship")
    check(await page.evaluate("__kozapor.keys.right") is False, "letting go stops the turn")


async def sc_fleet(page):
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    check(await page.evaluate("__urflotta.G.aliens.length") == 40, "the fleet has 40 aliens")
    # an alien of the bottom row right above the cannon
    await page.evaluate("(() => { const G = __urflotta.G; G.aliens.forEach(a => a.x = 30); G.aliens[39].x = G.px; G.dir = 0; })()")
    await hold(page, "Space", 1500)
    await wait_js(page, "__urflotta.G.score >= 10", timeout=3000)
    check(await page.evaluate("__urflotta.G.aliens.length") < 40, "the shot removes an alien")
    # an alien bullet on the cannon takes a life
    await page.evaluate("(() => { const G = __urflotta.G; G.eb.push({x: G.px, y: __urflotta.playerY() - 30, v: 200, z: false}); })()")
    await wait_js(page, "__urflotta.G.lives === 2", timeout=2000)
    await page.keyboard.press("Escape")
    await page.locator("#ov h2", has_text="Szünet").wait_for(timeout=2000)
    score = await page.evaluate("__urflotta.G.score")
    await page.reload()
    await page.locator('#card button[data-act="cont"]').click()
    check(await page.evaluate("[__urflotta.G.score, __urflotta.G.lives]") == [score, 2],
          "the game continues after a reload with the same score and lives")
    # the fleet reaches the ground: game over
    await page.evaluate("(() => { const G = __urflotta.G; G.aliens.forEach(a => a.y = __urflotta.playerY() - 10); })()")
    await page.locator("#ov h2", has_text="Leszálltak").wait_for(timeout=4000)
    check(await page.evaluate("localStorage.getItem('urflotta-save')") is None, "the save is cleared at game over")
    check(int(await page.evaluate("localStorage.getItem('urflotta-best')")) == score, "the record is saved")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await page.evaluate("[__urflotta.G.score, __urflotta.G.lives, __urflotta.G.aliens.length]") == [0, 3, 40],
          "a new game starts from zero")


async def sc_flap(page):
    await page.locator('#card button[data-act="new"]').click()
    check(await page.evaluate("__szarny.G.phase") == "ready", "the bird waits for the first tap")
    await page.keyboard.press("Space")
    check(await page.evaluate("__szarny.G.phase") == "play", "the first tap starts the flight")
    # autopilot: flap whenever the bird sinks below the middle of the next gap
    t0 = time.time()
    while time.time() - t0 < 15 and await page.evaluate("__szarny.G.score") < 2:
        st = await page.evaluate("""(() => { const G = __szarny.G, p = G.pipes.find(p => p.x + p.w > __szarny.BX - 14);
            return {y: G.y, vy: G.vy, target: p ? p.top + p.gap * 0.62 : __szarny.floorY() * 0.5, phase: G.phase}; })()""")
        check(st["phase"] == "play", "the autopilot keeps the bird in the air")
        if st["y"] > st["target"] and st["vy"] > -60:
            await page.keyboard.press("Space")
        await page.wait_for_timeout(30)
    check(await page.evaluate("__szarny.G.score") >= 2, "flying through gaps scores")
    check(int(await txt(page, "#score")) >= 2, "the score is shown")
    await page.keyboard.press("Escape")
    await page.locator("#ov h2", has_text="Szünet").wait_for(timeout=2000)
    y = await page.evaluate("__szarny.G.y")
    await page.locator('#card button[data-act="resume"]').click()
    await page.wait_for_timeout(300)
    check(await page.evaluate("[__szarny.G.phase, __szarny.G.y]") == ["ready", y], "after a pause the bird waits in place")
    await page.keyboard.press("Space")
    await page.locator("#ov h2", has_text="Vége").wait_for(timeout=6000)
    check(json.loads(await page.evaluate("localStorage.getItem('szarnycsapas-best')"))["n"] >= 2, "the record is saved")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await page.evaluate("[__szarny.G.score, __szarny.G.phase]") == [0, "ready"], "a new game starts from zero")


DOUBLER_SET = "(vals => { __duplazo.G.g = vals.map(v => v ? {id: Math.random(), v} : null); __duplazo.G.phase = 'play'; })"


async def sc_doubler(page):
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    check(sum(1 for v in await page.evaluate("__duplazo.vals()") if v) == 2, "a new board starts with two tiles")
    await page.evaluate(DOUBLER_SET + "([2,2,0,0, 0,0,0,0, 0,0,0,0, 0,0,0,0])")
    await page.keyboard.press("ArrowLeft")
    v = await page.evaluate("__duplazo.vals()")  # after the move one new tile (2 or 4) lands on a random empty cell
    check(v[0] == 4 and sum(v) - 4 in (2, 4) and len([x for x in v if x]) == 2, "two equal tiles merge into their double")
    check(await txt(page, "#score") == "4", "the merge scores")
    await page.locator("#undoBtn").click()
    check((await page.evaluate("__duplazo.vals()"))[:2] == [2, 2], "undo brings the last position back")
    await page.keyboard.press("ArrowLeft")
    board = await page.evaluate("__duplazo.vals()")
    await page.reload()
    await page.wait_for_timeout(300)
    check(await page.evaluate("__duplazo.vals()") == board, "the board is restored after a reload")
    check(await page.locator("#ov").is_hidden(), "a saved game continues right away")
    # reaching 2048
    await page.evaluate(DOUBLER_SET + "([1024,1024,0,0, 0,0,0,0, 0,0,0,0, 0,0,0,0])")
    await page.keyboard.press("ArrowLeft")
    await page.locator("#ov h2", has_text="2048").wait_for(timeout=2000)
    await page.locator('#card button[data-act="keep"]').click()
    check(await page.locator("#ov").is_hidden(), "Keep going closes the win window")
    # no move left: the stuck window, the save is cleared
    await page.evaluate("Math.random = () => 0")
    await page.evaluate(DOUBLER_SET + "([4,2,4,2, 2,4,2,4, 4,2,4,2, 4,2,4,0])")
    await page.keyboard.press("ArrowRight")
    await page.locator("#ov h2", has_text="Elakadtál").wait_for(timeout=2000)
    check(await page.evaluate("localStorage.getItem('duplazo-save')") is None, "the save is cleared when stuck")
    check(json.loads(await page.evaluate("localStorage.getItem('duplazo-best')"))["4"] >= 2048, "the record is saved")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the stuck window")
    check(await page.evaluate("__duplazo.G.score") == 0, "a new game starts from zero")


async def sc_doubler_swipe(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate(DOUBLER_SET + "([0,0,0,0, 0,0,0,0, 0,0,0,0, 8,0,0,8])")
    box = await page.locator("#cv").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    await page.mouse.move(x - 60, y)
    await page.mouse.down()
    await page.mouse.move(x, y, steps=4)
    await page.mouse.move(x + 60, y, steps=4)
    await page.mouse.up()
    check((await page.evaluate("__duplazo.vals()"))[15] == 16, "a swipe to the right merges the row")



async def sc_blade_haptics(page):
    await page.add_init_script(CAPS_MOCK + "('ok')")
    await page.reload()
    check(await page.locator(".hap-btn").is_visible(), "the vibration switch shows when a controller can rumble")
    await page.locator('#card button[data-act="new"]').click()
    hit = "__caps.rumble = []; __caps.vibrate = []; __kardvihar.G.pl.inv = 0; __kardvihar.hurtPlayer(1, 0, 0); __caps"
    c = await page.evaluate(hit)
    check(c["rumble"] == [45] and c["vibrate"] == [], f"a hit on the knight rumbles the controller once, no phone buzz on a desktop: {c}")
    await page.locator(".hap-btn").click()
    await page.wait_for_timeout(150)
    c = await page.evaluate(hit)
    check(c["rumble"] == [] and await page.evaluate("Kepesseg.hapticsOn()") is False, f"switched off: no rumble: {c}")
    await page.reload()
    await page.locator('#card button[data-act="new"]').click()
    c = await page.evaluate(hit)
    check(c["rumble"] == [], f"the switch is remembered after a reload: {c}")


async def sc_blade_wakelock(page):
    await page.add_init_script(CAPS_MOCK + "('ok')")
    await page.reload()
    held = lambda: page.evaluate("Kepesseg.wakeLockHeld()")
    await page.wait_for_timeout(200)
    check((await page.evaluate("__caps"))["wlRequest"] == 0, "the menu does not ask to keep the screen on")
    await page.locator('#card button[data-act="new"]').click()
    await page.wait_for_timeout(100)
    check(await held(), "a started game keeps the screen on")
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(100)
    check(not await held(), "pause lets the screen sleep")
    await page.locator('#card button[data-act="resume"]').click()
    await page.wait_for_timeout(100)
    check(await held(), "going on keeps it on again")
    await page.evaluate("__visible(false)")
    check(not await held(), "a hidden tab gives the lock back (and the game pauses)")
    await page.evaluate("__visible(true)")
    await page.wait_for_timeout(100)
    check(not await held(), "back to a paused game: no lock until the player goes on")
    await page.locator('#card button[data-act="resume"]').click()
    await page.wait_for_timeout(100)
    check(await held(), "going on after the tab came back: locked again")
    await page.evaluate("(() => { const G = __kardvihar.G; G.pl.inv = 0; G.pl.dash = 0; G.pl.spin = 0; G.hp = 1; __kardvihar.hurtPlayer(1, 0, 0); })()")
    await page.wait_for_timeout(100)
    check(await page.evaluate("__kardvihar.G.phase") == "over" and not await held(), "game over lets the screen sleep")

async def sc_blade(page):
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    # one slime right in front of the knight, held in place: two sword hits defeat it
    await page.evaluate("""(() => { const K = __kardvihar, G = K.G, p = G.pl; G.toSpawn = []; G.en = []; K.spawn('slime');
        Object.assign(G.en[0], {x: p.x + 28, y: p.y, born: 0, stun: 99}); p.face = 0; p.inv = 99; })()""")
    # On a slow machine the game clock runs slower (at most 40 ms per frame): each swing waits until the
    # sword is ready again, and the knocked-back slime is put back in front of the knight.
    for _ in range(6):
        if await page.evaluate("__kardvihar.G.score === 10"):
            break
        await wait_js(page, "__kardvihar.G.pl.atkT <= 0", timeout=2000)
        await page.evaluate("""(() => { const G = __kardvihar.G, p = G.pl, e = G.en[0];
            if (e && !e.dead) Object.assign(e, {x: p.x + 28, y: p.y, vx: 0, vy: 0, stun: 99}); p.face = 0; })()""")
        await page.keyboard.press("Space")
        await page.wait_for_timeout(100)
    await wait_js(page, "__kardvihar.G.score === 10 && __kardvihar.G.en.length === 0", timeout=2000)
    check(await txt(page, "#score") == "10", "the score shows the defeated slime")
    await wait_js(page, "__kardvihar.G.wave === 2", timeout=4000)
    # a level-up offers three skills, picking one closes the window
    await page.evaluate("__kardvihar.G.perkQ = 1")
    await page.locator("#ov h2", has_text="szint").wait_for(timeout=2000)
    check(await page.locator("#card button[data-act='perk']").count() == 3, "three skills are offered")
    # not the extra heart: it would change the heart count checked below
    await page.locator("#card button[data-act='perk']").filter(has_not_text="Erős szív").first.click()
    check(await page.locator("#ov").is_hidden(), "picking a skill closes the window")
    perks = await page.evaluate("__kardvihar.G.P")
    check(sum(perks.values()) == 1, "the skill is counted")
    # a hit takes a heart, the dodge roll moves the knight
    await page.evaluate("(() => { const G = __kardvihar.G; G.en = []; G.toSpawn = ['slime']; G.pl.inv = 0; G.pl.dash = 0; G.pl.spin = 0; __kardvihar.hurtPlayer(1, G.pl.x + 10, G.pl.y); })()")
    check(await page.evaluate("__kardvihar.G.hp") == 4, "a hit takes one heart")
    await page.evaluate("__kardvihar.G.pl.inv = 0")
    x0 = await page.evaluate("__kardvihar.G.pl.x")
    await page.keyboard.down("ArrowLeft")
    await page.keyboard.press("KeyK")
    await page.wait_for_timeout(250)
    await page.keyboard.up("ArrowLeft")
    check(await page.evaluate("__kardvihar.G.pl.x") < x0 - 60, "the roll moves the knight far")
    await page.keyboard.press("Escape")
    await page.locator("#ov h2", has_text="Szünet").wait_for(timeout=2000)
    # wave 2 is already running: on a slow machine the knight may slash a slime (or take a hit) between the steps,
    # so the reload is compared with the state at the pause, not with fixed numbers
    state = "[__kardvihar.G.wave, __kardvihar.G.hp, __kardvihar.G.score, __kardvihar.G.P]"
    paused = await page.evaluate(state)
    check(paused[0] == 2 and paused[2] >= 10 and sum(paused[3].values()) >= 1, f"the paused game is in wave 2 with the skill: {paused}")
    await page.reload()
    await page.locator('#card button[data-act="cont"]').click()
    got = await page.evaluate(state)
    check(got == paused, f"the game continues after a reload: {got} (paused: {paused})")
    # the fifth wave brings the golem
    await page.evaluate("__kardvihar.startWave(5)")
    check("golem" in await page.evaluate("__kardvihar.G.toSpawn"), "the fifth wave has the golem")
    await page.evaluate("(() => { const G = __kardvihar.G; G.hp = 1; G.pl.inv = 0; G.pl.dash = 0; __kardvihar.hurtPlayer(1, G.pl.x, G.pl.y + 10); })()")
    await page.locator("#ov h2", has_text="Elestél").wait_for(timeout=3000)
    check(await page.evaluate("localStorage.getItem('kardvihar-save')") is None, "the save is cleared at game over")
    final = await page.evaluate("__kardvihar.G.score")
    best = json.loads(await page.evaluate("localStorage.getItem('kardvihar-best')"))
    check(final >= 10 and best == {"score": final, "wave": 5}, f"the record is saved: {best} (score {final})")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await page.evaluate("[__kardvihar.G.score, __kardvihar.G.hp, __kardvihar.G.wave]") == [0, 5, 1], "a new game starts from zero")


async def sc_blade_touch(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate("(() => { const G = __kardvihar.G; G.toSpawn = []; G.en = []; G.pl.inv = 99; })()")
    box = await page.locator("#cv").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    x0 = await page.evaluate("__kardvihar.G.pl.x")
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x + 50, y, steps=3)
    await page.wait_for_timeout(500)
    await page.mouse.up()
    check(await page.evaluate("__kardvihar.G.pl.x") > x0 + 30, "dragging on the arena moves the knight")
    await page.mouse.click(x, y)
    check(await page.evaluate("__kardvihar.G.pl.combo") >= 0, "a short tap on the arena swings the sword")


async def sc_island(page):
    T = "__szigetrepulo"
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    # a ring straight ahead at the plane's height, high above the land: flying on collects it
    await page.evaluate(f"""(() => {{ const T = {T}, G = T.G; T.setView(1); Object.assign(G, {{x: 500, y: 500, yaw: 0, camYaw: 0, pitch: 0, alt: 150, inv: 99, fuel: 50}});
        G.rings = [{{x: 530, y: 500, alt: 150, ang: 0}}]; }})()""")
    await wait_js(page, f"{T}.G.score === 10", timeout=4000)
    check(await page.evaluate(f"{T}.G.fuel") > 60, "a ring gives fuel")
    check(await page.evaluate(f"{T}.G.rings.length") >= 1, "a new ring appears after one is collected")
    # a roll through a ring is worth double
    await page.evaluate(f"""(() => {{ const T = {T}, G = T.G; Object.assign(G, {{x: 500, y: 500, yaw: 0, pitch: 0, alt: 150}});
        G.rings = [{{x: 520, y: 500, alt: 150, ang: 0}}]; T.doRoll(); }})()""")
    await wait_js(page, f"{T}.G.score === 30", timeout=3000)
    # flying into the sea costs a life
    await page.evaluate(f"(() => {{ const G = {T}.G; G.inv = 0; G.alt = 0.5; }})()")
    await wait_js(page, f"{T}.G.lives === 2", timeout=2000)
    check(await page.evaluate(f"{T}.G.alt") > 30, "after a crash the plane starts again high up")
    # reload during the game: the save comes back
    await page.evaluate(f"{T}.save()")
    await page.reload()
    await page.locator('#card button[data-act="resume"]').click()
    got = await page.evaluate(f"[{T}.G.score, {T}.G.lives]")
    check(got == [30, 2], f"the save is restored: {got}")
    # a broken save starts a new game (pause first: leaving the page while flying saves the game again)
    await page.locator("#pauseBtn").click()
    await page.evaluate("localStorage.setItem('szigetrepulo-save', '{\"v\":1,\"seed\":\"x\"}')")
    await page.reload()
    check(await page.locator('#card button[data-act="resume"]').count() == 0, "a broken save offers no Continue")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.evaluate(f"[{T}.G.score, {T}.G.lives]") == [0, 3], "a broken save starts a new game")
    # the last life: game over, record saved, New game starts from zero
    await page.evaluate(f"(() => {{ const T = {T}, G = T.G; G.score = 40; G.lives = 1; G.inv = 0; T.crash(); }})()")
    check(await page.locator("#ov").is_visible(), "the end window appears")
    check(await page.evaluate("localStorage.getItem('szigetrepulo-save')") is None, "the save is cleared at game over")
    check(json.loads(await page.evaluate("localStorage.getItem('szigetrepulo-best')")) == {"score": 40}, "the record is saved")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await page.evaluate(f"[{T}.G.score, {T}.G.lives, {T}.G.over]") == [0, 3, False], "a new game starts from zero")
    # running out of fuel also ends the game
    await page.evaluate(f"(() => {{ const G = {T}.G; G.fuel = 0.01; G.inv = 99; G.alt = 150; }})()")
    await wait_js(page, f"{T}.G.over === true", timeout=2000)
    check("Kifogyott" in await page.locator("#card h2").inner_text(), "the fuel end window says so")


async def sc_sunwind(page):
    T = "__napszel"
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    await page.wait_for_timeout(300)
    check(await page.evaluate(f"[{T}.G.hearts, {T}.G.stage]") == [3, 1], "a new race has three hearts, stage 1")
    # pedalling speeds up and uses energy
    await page.evaluate(f"(() => {{ const G = {T}.G; G.speed = {T}.MAXV * .6; G.energy = 100; }})()")
    await hold(page, "ArrowUp", 900)
    check(await page.evaluate(f"{T}.G.speed > {T}.MAXV * .7 && {T}.G.energy < 95"), "holding up pedals faster and uses energy")
    # a deer right in front of the bike: a crash costs a heart
    await page.evaluate(f"""(() => {{ const N = {T}, G = N.G; G.inv = 0; G.x = 0; G.animals = [];
        G.animals.push({{k: 'deer', z: G.pos + N.PLZ + 40, x: 0, dir: 1, v: 0, run: true, t: 0, trig: 1, warned: true, minD: 9, gone: false, first: true}}); }})()""")
    await wait_js(page, f"{T}.G.hearts === 2", timeout=2000)
    await wait_js(page, f"{T}.G.crash === 0", timeout=3000)
    check(await page.evaluate(f"{T}.G.inv") > 0, "after a crash the rider gets up and is safe for a moment")
    # a rabbit can be hopped over
    await page.evaluate(f"""(() => {{ const N = {T}, G = N.G; G.inv = 0; G.x = 0; G.animals = []; G.hop = 0; N.hop();
        G.animals.push({{k: 'rabbit', z: G.pos + N.PLZ + 30, x: 0, dir: 1, v: 0, run: true, t: 0, trig: 1, warned: true, minD: 9, gone: false, first: true}}); }})()""")
    await page.wait_for_timeout(400)
    check(await page.evaluate(f"[{T}.G.hearts, {T}.G.crash]") == [2, 0], "hopping over a rabbit is safe")
    # a pothole slows the bike, a bottle refills energy
    await page.evaluate(f"""(() => {{ const N = {T}, G = N.G; G.animals = []; G.hop = 0; G.inv = 0; G.x = 0; G.speed = N.MAXV * .6; G.energy = 20;
        const i = Math.floor((G.pos + N.PLZ) / N.SEG) + 2; N.TR.segs[i].items.push({{k: 'hole', x: 0}}); N.TR.segs[i + 6].items.push({{k: 'bottle', x: 0}}); }})()""")
    await wait_js(page, f"{T}.G.energy > 40", timeout=3000)
    check(await page.evaluate(f"{T}.G.hearts") == 2, "a pothole at normal speed does not cost a heart")
    # overtaking a rider scores 50
    s0 = await page.evaluate(f"{T}.G.overt")
    await page.evaluate(f"(() => {{ const N = {T}, G = N.G; G.ents = [{{k: 'bike', z: G.pos + N.PLZ - 10, x: .6, tx: .6, v: N.MAXV * .3, c: 0, f: 0, passed: false}}]; G.x = 0; G.speed = N.MAXV * .7; }})()")
    await wait_js(page, f"{T}.G.overt === {s0 + 1}", timeout=2000)
    # reaching the checkpoint: next stage, more time
    t0 = await page.evaluate(f"{T}.G.time")
    await page.evaluate(f"(() => {{ const N = {T}, G = N.G; G.ents = []; G.pos = N.TR.finish * N.SEG - N.PLZ - 30; G.speed = N.MAXV * .6; }})()")
    await wait_js(page, f"{T}.G.stage === 2", timeout=2000)
    check(await page.evaluate(f"{T}.G.time") > t0 + 40, "the checkpoint adds time")
    # reload during the race: the save comes back
    await page.evaluate(f"{T}.G.pos = 30000")
    await page.locator("#pauseBtn").click()              # the pause saves and stops the clock
    want = await page.evaluate(f"[{T}.G.stage, {T}.G.hearts, {T}.G.score]")
    await page.reload()
    check(await page.locator('#card button[data-act="cont"]').count() == 1, "the menu offers Continue")
    await page.locator('#card button[data-act="cont"]').click()
    got = await page.evaluate(f"[{T}.G.stage, {T}.G.hearts, {T}.G.score]")
    check(got == want, f"the save is restored: {got} != {want}")
    check(abs(await page.evaluate(f"{T}.G.pos") - 30000) < 8000, "the position is restored")
    # a broken save starts a new game
    await page.locator("#pauseBtn").click()
    await page.evaluate("localStorage.setItem('napszel-save', '{\"v\":1,\"seed\":\"x\",\"stage\":-3}')")
    await page.reload()
    check(await page.locator('#card button[data-act="cont"]').count() == 0, "a broken save offers no Continue")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.evaluate(f"[{T}.G.score < 20, {T}.G.hearts, {T}.G.stage]") == [True, 3, 1], "a broken save starts a new game")
    # the last heart: game over, record saved, New game starts from zero
    await page.evaluate(f"(() => {{ const G = {T}.G; G.score = 777; G.hearts = 1; G.inv = 0; {T}.crash('teszt'); }})()")
    await wait_js(page, f"{T}.G.over === true", timeout=3000)
    await page.locator("#ov").wait_for(state="visible", timeout=2000)
    check(await page.evaluate("localStorage.getItem('napszel-save')") is None, "the save is cleared at game over")
    check(json.loads(await page.evaluate("localStorage.getItem('napszel-best')"))["score"] >= 777, "the record is saved")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await page.evaluate(f"[{T}.G.hearts, {T}.G.stage, {T}.G.over]") == [3, 1, False], "a new game starts from zero")
    # running out of time also ends the race
    await page.evaluate(f"(() => {{ const G = {T}.G; G.time = .05; G.inv = 99; }})()")
    await wait_js(page, f"{T}.G.over === true", timeout=2000)
    await page.locator("#ov").wait_for(state="visible", timeout=2000)
    check("idő" in await page.locator("#card h2").inner_text(), "the time-out end window says so")


async def sc_sunwind_touch(page):
    T = "__napszel"
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate(f"(() => {{ const G = {T}.G; G.inv = 99; G.x = 0; G.speed = {T}.MAXV * .5; G.nextAnimal = 99; }})()")
    box = await page.locator("#stage").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] * .7
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x + box["width"] * 0.3, y, steps=3)
    await page.wait_for_timeout(400)
    check(await page.evaluate(f"{T}.G.x") > 0.2, "dragging right steers right")
    await page.mouse.up()
    await page.mouse.click(x, y)
    check(await page.evaluate(f"{T}.G.hop") > 0, "a tap on the road hops")


async def sc_sunwind_gamepad(page):
    T = "__napszel"
    await page.add_init_script(PAD)
    await page.reload()
    await page.evaluate("dispatchEvent(new Event('gamepadconnected'))")
    await page.wait_for_timeout(200)
    await pad(page, 0)                                   # A in the menu presses the highlighted button
    check(await page.locator("#ov").is_hidden(), "the A button starts the race from the menu")
    await page.evaluate(f"(() => {{ const G = {T}.G; G.inv = 99; G.x = 0; G.speed = {T}.MAXV * .6; G.nextAnimal = 99; G.energy = 100; }})()")
    await pad(page, 15, 500)                             # d-pad right steers
    check(await page.evaluate(f"{T}.G.x") > 0.1, "the d-pad steers")
    await pad(page, 0, 700)                              # A pedals
    check(await page.evaluate(f"{T}.G.energy") < 100, "the A button pedals")
    await pad(page, 1, 60)                               # B hops
    check(await page.evaluate(f"{T}.G.hop") > 0, "the B button hops")
    await pad(page, 9)                                   # Start pauses
    check(await page.evaluate(f"{T}.G.phase") == "pause", "Start pauses")


async def sc_sunwind_tv(page):
    """The keys the Android TV wrapper sends: Enter pedals, Escape pauses; a wide screen has no rotate hint."""
    T = "__napszel"
    await page.set_viewport_size({"width": 1280, "height": 720})
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate(f"(() => {{ const G = {T}.G; G.inv = 99; G.energy = 100; G.nextAnimal = 99; }})()")
    await hold(page, "Enter", 600)
    check(await page.evaluate(f"{T}.G.energy") < 100, "Enter pedals")
    await page.keyboard.press("Escape")
    check(await page.evaluate(f"{T}.G.phase") == "pause", "Escape pauses")
    check(await page.locator(".rotate-hint").count() == 0, "no rotate hint: the game works in both orientations")
    w = await page.evaluate("document.getElementById('cv').getBoundingClientRect().width")
    check(w > 1100, f"the road fills a wide screen: {w}")


async def sc_sunwind3d(page):
    T = "__napszel3d"
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    await page.wait_for_timeout(500)
    check(await page.evaluate(f"[{T}.G.hearts, {T}.G.stage]") == [3, 1], "a new race has three hearts, stage 1")
    check(await page.evaluate(f"{T}.chunks.size") >= 4, "the 3D landscape is built around the rider")
    await page.evaluate(f"(() => {{ const G = {T}.G; G.v = {T}.MAXV * .6; G.energy = 100; G.nextAnimal = 99; G.items = []; G.ents = []; }})()")
    await hold(page, "ArrowUp", 2000)
    check(await page.evaluate(f"{T}.G.v > {T}.MAXV * .66 && {T}.G.energy < 95"), "holding up pedals faster and uses energy")
    # a deer right in front of the bike: a crash costs a heart
    await page.evaluate(f"""(() => {{ const G = {T}.G; G.inv = 0; G.x = 0; G.animals = [];
        G.animals.push({{k: 'deer', s: G.s + .3, x: 0, dir: 1, v: 0, run: true, t: 0, trig: 1, warned: true, minD: 9, gone: false, first: true}}); }})()""")
    await wait_js(page, f"{T}.G.hearts === 2", timeout=8000)
    await wait_js(page, f"{T}.G.crash === 0", timeout=8000)
    check(await page.evaluate(f"{T}.G.inv") > 0, "after a crash the rider gets up and is safe for a moment")
    # a rabbit can be hopped over
    await page.evaluate(f"""(() => {{ const N = {T}, G = N.G; G.inv = 0; G.x = 0; G.animals = []; G.hop = 0; G.v = N.MAXV * .6; N.hop();
        G.animals.push({{k: 'rabbit', s: G.s + .5, x: 0, dir: 1, v: 0, run: true, t: 0, trig: 1, warned: true, minD: 9, gone: false, first: true}}); }})()""")
    await page.wait_for_timeout(500)
    check(await page.evaluate(f"[{T}.G.hearts, {T}.G.crash]") == [2, 0], "hopping over a rabbit is safe")
    # a pothole slows the bike, a bottle refills energy
    await page.evaluate(f"""(() => {{ const N = {T}, G = N.G; G.animals = []; G.hop = 0; G.inv = 0; G.x = 0; G.v = N.MAXV * .6; G.energy = 20;
        G.items.push({{k: 'hole', s: G.s + 1.5, x: 0}}, {{k: 'bottle', s: G.s + 5, x: 0}}); G.items.sort((a, b) => a.s - b.s); }})()""")
    await wait_js(page, f"{T}.G.energy > 40", timeout=8000)
    check(await page.evaluate(f"{T}.G.hearts") == 2, "a pothole at normal speed does not cost a heart")
    # overtaking a rider scores 50, cruise control holds the speed
    o0 = await page.evaluate(f"{T}.G.overt")
    await page.evaluate(f"(() => {{ const N = {T}, G = N.G; G.ents = [{{k: 'bike', s: G.s - .2, x: .6, tx: .6, v: N.MAXV * .3, f: 0, passed: false}}]; G.x = 0; G.v = N.MAXV * .7; }})()")
    await wait_js(page, f"{T}.G.overt === {o0 + 1}", timeout=8000)
    await page.keyboard.press("j")
    check(await page.evaluate(f"{T}.G.cruise") > 0, "J turns on cruise control")
    await page.keyboard.press("j")
    check(await page.evaluate(f"{T}.G.cruise") == 0, "J turns it off again")
    await page.keyboard.press("c")
    check(await page.evaluate(f"{T}.camMode") == 1, "C changes the camera")
    # reaching the checkpoint: next stage, more time, the landscape keeps going
    t0 = await page.evaluate(f"{T}.G.time")
    await page.evaluate(f"(() => {{ const N = {T}, G = N.G; G.ents = []; G.s = N.stageStart(2) - 1.5; G.v = N.MAXV * .6; }})()")
    await wait_js(page, f"{T}.G.stage === 2", timeout=8000)
    check(await page.evaluate(f"{T}.G.time") > t0 + 40, "the checkpoint adds time")
    # reload during the race: the save comes back
    await page.evaluate(f"{T}.G.s = {T}.stageStart(2) + 200")
    await page.locator("#pauseBtn").click()              # the pause saves and stops the clock
    want = await page.evaluate(f"[{T}.G.stage, {T}.G.hearts, {T}.G.score]")
    await page.reload()
    check(await page.locator('#card button[data-act="cont"]').count() == 1, "the menu offers Continue")
    await page.locator('#card button[data-act="cont"]').click()
    got = await page.evaluate(f"[{T}.G.stage, {T}.G.hearts, {T}.G.score]")
    check(got == want, f"the save is restored: {got} != {want}")
    check(await page.evaluate(f"Math.abs({T}.G.s - ({T}.stageStart(2) + 200)) < 30"), "the position is restored")
    check(await page.evaluate(f"{T}.camMode") == 1, "the camera choice is remembered")
    # a broken save starts a new game
    await page.locator("#pauseBtn").click()
    await page.evaluate("localStorage.setItem('napszel3d-save', '{\"v\":1,\"seed\":\"x\",\"stage\":-3}')")
    await page.reload()
    check(await page.locator('#card button[data-act="cont"]').count() == 0, "a broken save offers no Continue")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.evaluate(f"[{T}.G.score < 30, {T}.G.hearts, {T}.G.stage]") == [True, 3, 1], "a broken save starts a new game")
    # the last heart: game over, record saved, New game starts from zero
    await page.evaluate(f"(() => {{ const G = {T}.G; G.score = 777; G.hearts = 1; G.inv = 0; {T}.crash('teszt'); }})()")
    await wait_js(page, f"{T}.G.over === true", timeout=8000)
    await page.locator("#ov").wait_for(state="visible", timeout=8000)
    check(await page.evaluate("localStorage.getItem('napszel3d-save')") is None, "the save is cleared at game over")
    check(json.loads(await page.evaluate("localStorage.getItem('napszel3d-best')"))["score"] >= 777, "the record is saved")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await page.evaluate(f"[{T}.G.hearts, {T}.G.stage, {T}.G.over]") == [3, 1, False], "a new game starts from zero")
    await page.evaluate(f"(() => {{ const G = {T}.G; G.time = .05; G.inv = 99; }})()")
    await wait_js(page, f"{T}.G.over === true", timeout=8000)
    await page.locator("#ov").wait_for(state="visible", timeout=8000)
    check("idő" in await page.locator("#card h2").inner_text(), "the time-out end window says so")


async def sc_sunwind3d_touch(page):
    T = "__napszel3d"
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate(f"(() => {{ const G = {T}.G; G.inv = 99; G.x = 0; G.v = {T}.MAXV * .5; G.nextAnimal = 99; }})()")
    box = await page.locator("#cv").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] * .5
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x + box["width"] * 0.3, y, steps=3)
    await page.wait_for_timeout(1500)
    check(await page.evaluate(f"{T}.G.x") > 0.2, "dragging right steers right")
    await page.mouse.up()
    await page.mouse.click(x, y)
    check(await page.evaluate(f"{T}.G.hop") > 0, "a click on the picture hops")


async def sc_sunwind3d_gamepad(page):
    T = "__napszel3d"
    await page.add_init_script(PAD)
    await page.reload()
    await page.evaluate("dispatchEvent(new Event('gamepadconnected'))")
    await page.wait_for_timeout(200)
    await pad(page, 0, 500)
    check(await page.locator("#ov").is_hidden(), "the A button starts the race from the menu")
    await wait_js(page, f"{T}.chunks.size >= 4", timeout=8000)
    await page.wait_for_timeout(800)
    await page.evaluate(f"""(() => {{ const G = {T}.G; G.inv = 99; G.x = 0; G.v = {T}.MAXV * .6; G.nextAnimal = 99; G.energy = 100; G.items = []; G.ents = [];
        Object.assign(G.wind, {{al: 0, sd: 0, tal: 0, tsd: 0, t: 99}}); }})()""")
    await pad(page, 15, 1200)
    check(await page.evaluate(f"{T}.G.x") > 0.1, "the d-pad steers")
    await pad(page, 0, 1200)
    check(await page.evaluate(f"{T}.G.energy") < 100, "the A button pedals")
    await pad(page, 1, 300)
    check(await page.evaluate(f"{T}.G.hops || 0") >= 1, "the B button hops")
    await pad(page, 2, 400)
    check(await page.evaluate(f"{T}.G.cruise") > 0, "the X button turns on cruise control")
    await pad(page, 9, 400)
    check(await page.evaluate(f"{T}.G.phase") == "pause", "Start pauses")


async def sc_sunwind3d_tv(page):
    """The keys the Android TV wrapper sends (Enter pedals, Escape pauses) and a wide screen."""
    T = "__napszel3d"
    await page.set_viewport_size({"width": 1280, "height": 720})
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate(f"(() => {{ const G = {T}.G; G.inv = 99; G.energy = 100; G.nextAnimal = 99; }})()")
    await hold(page, "Enter", 1500)
    check(await page.evaluate(f"{T}.G.energy") < 100, "Enter pedals")
    await page.keyboard.press("Escape")
    check(await page.evaluate(f"{T}.G.phase") == "pause", "Escape pauses")
    check(await page.locator(".rotate-hint").count() == 0, "no rotate hint: the game works in both orientations")
    w = await page.evaluate("document.getElementById('cv').getBoundingClientRect().width")
    check(w >= 1280, f"the 3D picture fills the screen: {w}")


async def sc_sunwind3d_nogl(page):
    """Without WebGL the page says so and links the 2D game instead of breaking."""
    await page.add_init_script("HTMLCanvasElement.prototype.getContext = function() { return null; };")
    await page.reload()
    await page.wait_for_timeout(300)
    check(await page.locator("#nogl").is_visible(), "the no-3D notice shows")
    check(await page.locator('#nogl a[href="../napszel/"]').count() == 1, "it links the 2D Napszél")


async def sc_island_touch(page):
    T = "__szigetrepulo"
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate(f"(() => {{ const T = {T}, G = T.G; T.setView(1); Object.assign(G, {{alt: 150, inv: 99, yaw: 0, camYaw: 0}}); }})()")
    box = await page.locator("#stage").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x + box["width"] * 0.35, y, steps=3)
    await page.wait_for_timeout(500)
    check(await page.evaluate(f"{T}.G.yaw") > 0.3, "holding the mouse to the right turns the plane right")
    check(await page.evaluate(f"{T}.G.boost"), "holding the mouse button fires the afterburner")
    await page.mouse.up()
    await page.mouse.move(x, y)
    await page.mouse.click(x, y)
    check(await page.evaluate(f"{T}.G.spin") > 0, "a click starts a barrel roll")
    await page.keyboard.press("k")
    check(await page.evaluate(f"{T}.S.view") == 2, "K switches the view")


async def sc_island_calm(page):
    T = "__szigetrepulo"
    await page.emulate_media(reduced_motion="reduce")
    await page.locator('#card button[data-act="new"]').click()
    # reduced motion: the cockpit does not spin with a barrel roll, only the instruments show it
    await page.evaluate(f"(() => {{ const T = {T}, G = T.G; T.setView(2); Object.assign(G, {{alt: 150, inv: 99}}); T.doRoll(); }})()")
    await page.wait_for_timeout(250)
    got = await page.evaluate(f"[{T}.G.spin > 0, Math.abs({T}.camera().roll - {T}.G.roll) < 1e-9]")
    check(got == [True, True], f"with reduced motion the cockpit view does not spin: {got}")
    # a slow device: after two seconds below 40 frames per second the picture gets coarser, at most twice
    w0 = await page.evaluate("document.getElementById('cv').width")
    widths = []
    for _ in range(3):
        await page.evaluate(f"(() => {{ for (let i = 0; i < 70; i++) {T}.watchSpeed(0.05); }})()")
        widths.append(await page.evaluate(f"[{T}.lowRes, document.getElementById('cv').width]"))
    check([w[0] for w in widths] == [1, 2, 2], f"the resolution steps down twice, then stays: {widths}")
    check(w0 > widths[0][1] > widths[1][1], f"each step makes the picture coarser: {w0}, {widths}")
    await page.evaluate(f"(() => {{ for (let i = 0; i < 200; i++) {T}.watchSpeed(1 / 60); }})()")
    check(await page.evaluate(f"{T}.lowRes") == 2, "a fast moment does not switch back")


# ---------------------------------------------------------------- reduced motion (prefers-reduced-motion: reduce)
# Each scenario measures the same thing twice: with normal motion and, after a reload, with reduced motion.

async def calm_twice(page, expr, start=None):
    """Evaluates expr with normal motion, then again with reduced motion after a reload; start() runs first each time."""
    got = []
    for mode in ("no-preference", "reduce"):
        if mode == "reduce":
            await page.emulate_media(reduced_motion="reduce")
            await page.reload()
        calm = "window.Kepesseg ? Kepesseg.calm() : matchMedia('(prefers-reduced-motion: reduce)').matches"
        check(await page.evaluate(calm) == (mode == "reduce"), f"the game sees the motion setting ({mode})")
        if start:
            await start(page)
        got.append(await page.evaluate(expr))
    return got


FLASH_PROBE = """(() => { const c = document.createElement('canvas'); c.width = c.height = 100; const x = c.getContext('2d');
  Kepesseg.flash(x, 100, 100, '#ff0000', .5); const a = (X, Y) => x.getImageData(X, Y, 1, 1).data[3];
  return [a(50, 50), a(1, 1)]; })()"""
FLASH_SPY = """(() => { window.__flashes = []; const f = Kepesseg.flash;
  Kepesseg.flash = (...a) => { window.__flashes.push(a[3]); return f(...a); }; })()"""


async def check_flash(page, what):
    """The shared flash: a full-screen tint with normal motion, only a frame at the edge with reduced motion."""
    centre, edge = await page.evaluate(FLASH_PROBE)
    if await page.evaluate("Kepesseg.calm()"):
        check(centre == 0 and edge > 200, f"reduced motion: {what} is a frame, not a full-screen flash ({centre}, {edge})")
    else:
        check(centre > 100 and edge > 100, f"{what} tints the whole screen with normal motion ({centre}, {edge})")


async def sc_brawl_calm(page):
    async def start(page):
        await page.locator('[data-d="0"]').click()
        await page.locator("#go").click()
        await wait_js(page, "__bunyo.M && __bunyo.M.state !== undefined")
    got = await calm_twice(page, "(() => { __bunyo.M.shake = 0; __bunyo.shake(.4); return __bunyo.M.shake; })()", start)
    check(got[0] > 0 and got[1] == 0, f"a hit shakes the screen, except with reduced motion: {got}")


async def sc_trap_calm(page):
    got = await calm_twice(page, "(() => { __csapda.L.dead = 0; __csapda.L.parts = []; __csapda.die(); return __csapda.L.parts.length; })()")
    check(got == [18, 6], f"a death throws fewer pieces with reduced motion: {got}")


async def sc_sokoban_calm(page):
    got = await calm_twice(page, "workerBob({}, .5)")
    check(got[0] < 0 and got[1] == 0, f"the worker hops on a step, except with reduced motion: {got}")


async def sc_maze_calm(page):
    got = await calm_twice(page, "[0, .3, .6, .8].map(b => (__eutveszto.blink = b, __eutveszto.blinkOn()))")
    check(len(set(got[0])) == 2 and got[1] == [True] * 4, f"the shadows and the player blink, except with reduced motion: {got}")


async def sc_dungeon_calm(page):
    got = await calm_twice(page, "[100, 450, 900].map(t => __kalandor.bobAt(t))")
    check(any(v != 0 for v in got[0]) and got[1] == [0, 0, 0], f"items bob, except with reduced motion: {got}")


async def sc_snake_calm(page):
    async def start(page):
        await page.locator('#card button[data-act="new"]').click()
    for mode in ("normal", "reduce"):
        if mode == "reduce":
            await page.emulate_media(reduced_motion="reduce")
            await page.reload()
        await start(page)
        await page.evaluate(FLASH_SPY)
        await page.evaluate("__kigyo.over(false); __kigyo.draw()")
        check(await page.evaluate("window.__flashes.length") > 0, f"a crash flashes through the shared flash ({mode})")
        await check_flash(page, "the crash")


async def sc_rocks_calm(page):
    expr = "[__kozapor.shipAlpha({inv: 0}), ...[.1, .2, .3].map(i => __kozapor.shipAlpha({inv: i})), ...[.1, .25].map(t => __kozapor.pickupAlpha({t}))]"
    got = await calm_twice(page, expr)
    check(got[0][0] == 1 and len(set(got[0][1:4])) == 2 and 0 in got[0][4:],
          f"the safe ship and an old bonus blink with normal motion: {got[0]}")
    check(got[1] == [1, .5, .5, .5, .45, .45], f"reduced motion: no blinking, only see-through: {got[1]}")


async def sc_arrows_calm(page):
    got = await calm_twice(page, "[0, 150, 250, 350].map(d => __nyilak.flashOn({t0: 1000}, 1000 + d))")
    check(len(set(got[0])) == 2 and got[1] == [True] * 4, f"crashed arrows blink red, except with reduced motion: {got}")


async def sc_flap_calm(page):
    for mode in ("normal", "reduce"):
        if mode == "reduce":
            await page.emulate_media(reduced_motion="reduce")
            await page.reload()
        await page.locator('#card button[data-act="new"]').click()
        await page.evaluate(FLASH_SPY)
        await page.keyboard.press("Space")
        await page.evaluate("__szarny.G.y = __szarny.floorY() + 50")   # the bird hits the ground
        await wait_js(page, "window.__flashes.length > 0", timeout=3000)
        await check_flash(page, "the crash")


async def sc_tank_calm(page):
    async def start(page):
        await page.locator("#go").click()
        await page.evaluate("__tank.S.fort = 170")      # the last three seconds of the steel wall around the flag
    got = await calm_twice(page, """(async () => { const S = __tank.S, seen = new Set();
        for (let i = 0; i < 12; i++) { seen.add(__tank.BASE_RING.map(([x, y]) => S.cells[y * 26 + x]).join()); await new Promise(r => setTimeout(r, 60)); }
        return seen.size; })()""", start)
    check(got[0] > 1 and got[1] == 1, f"the ending steel wall blinks, except with reduced motion: {got}")


async def sc_fleet_calm(page):
    async def start(page):
        await page.locator('#card button[data-act="new"]').click()
    got = await calm_twice(page, "(() => { __urflotta.G.parts = []; __urflotta.killPlayer(); return __urflotta.G.parts.length; })()", start)
    check(got[0] == 42 and got[1] == 14, f"a hit throws fewer sparks with reduced motion: {got}")


async def sc_viewer_calm(page):
    """The Minecraft plan viewer draws only on a click (no animation loop), and reduced motion keeps it that way."""
    await page.emulate_media(reduced_motion="reduce")
    await page.reload()
    await page.locator("#rot").click()
    await page.wait_for_timeout(100)
    shot = "document.getElementById('isocv').toDataURL()"
    a = await page.evaluate(shot)
    await page.wait_for_timeout(600)
    check(await page.evaluate(shot) == a, "the 3D view stands still between clicks")
    check(await page.evaluate("document.getAnimations().filter(x => x.playState === 'running').length") == 0,
          "no running CSS animation with reduced motion")


async def sc_bomber(page):
    B = "__bombasz"
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the menu")
    await wait_js(page, f"{B}.G.phase === 'play'", timeout=4000)
    # own bomb with a bigger flame: it burns a crate, catches a monster and the player standing on it
    await page.evaluate(f"""(() => {{ const b = {B}, G = b.G; G.pw.fire = 3; G.map[b.idx(1, 4)] = 2;
        G.enemies = [{{t: 'potty', x: 3, y: 1, fx: 3, fy: 1, tx: 3, ty: 1, dx: 0, dy: 0, dying: 0, ph: 0}},
                     {{t: 'potty', x: 11, y: 13, fx: 11, fy: 13, tx: 11, ty: 13, dx: 0, dy: 0, dying: 0, ph: 0}}];
        G.p.x = G.p.tx = 1; G.p.y = G.p.ty = 1; b.placeBomb(); b.explode(G.bombs[0]); }})()""")
    check(await page.evaluate(f"{B}.G.burning.has({B}.idx(1, 4))"), "the flame sets the crate on fire")
    await wait_js(page, f"{B}.G.phase === 'dying'", timeout=2000)
    check(await page.evaluate(f"{B}.G.enemies[0].dying > 0"), "the flame catches the monster")
    await wait_js(page, f"{B}.G.lives === 2 && {B}.G.phase !== 'dying'", timeout=4000)
    check(await txt(page, "#lives") == "♥♥", "the lives counter shows two hearts")
    saved = json.loads(await page.evaluate("localStorage.getItem('bombasz-save')"))
    check(saved and saved["lives"] == 2 and saved["lv"] == 1 and saved["fire"] == 3, f"the level restart is saved: {saved}")
    await page.reload()
    await page.locator('#card button[data-act="cont"]').click()
    check(await page.evaluate(f"[{B}.G.lv, {B}.G.lives, {B}.G.pw.fire]") == [1, 2, 3], "the game continues after a reload")
    # pause and resume with Escape
    await wait_js(page, f"{B}.G.phase === 'play'", timeout=4000)
    await page.keyboard.press("Escape")
    await page.locator("#ov h2", has_text="Szünet").wait_for(timeout=2000)
    await page.keyboard.press("Escape")
    check(await page.locator("#ov").is_hidden(), "Escape resumes the game")
    # walking: one press is exactly one square, holding the key keeps walking square by square.
    # The game slows its clock down on a slow machine (at most 50 ms per frame), so the test waits
    # for the player to stand still on a square instead of waiting a fixed time.
    async def settled():
        await page.wait_for_timeout(150)
        await wait_js(page, f"(p => p.x === p.tx && p.y === p.ty)({B}.G.p)", timeout=4000)
    x0 = await page.evaluate(f"{B}.G.p.x")
    await page.keyboard.press("ArrowRight")
    await settled()
    check(await page.evaluate(f"[{B}.G.p.x, {B}.G.p.y]") == [x0 + 1, 1], "one arrow press moves exactly one square")
    await page.keyboard.press("ArrowLeft")
    await page.keyboard.press("ArrowRight")
    await page.wait_for_timeout(300)
    await settled()
    check(await page.evaluate(f"{B}.G.p.x") == x0 + 1, "two quick presses are two squares, there and back")
    await hold(page, "ArrowDown", 700)
    await settled()
    y1 = await page.evaluate(f"{B}.G.p.y")
    check(y1 == 1, f"a wall stops the step and the player stays on a square: {y1}")
    await page.evaluate(f"(() => {{ const G = {B}.G; G.p.x = G.p.tx = 1; G.p.y = G.p.ty = 1; }})()")
    # hold until the player is past the second square, then let go
    await page.keyboard.down("ArrowRight")
    try:
        await wait_js(page, f"{B}.G.p.x >= 2.5", timeout=4000)
    finally:
        await page.keyboard.up("ArrowRight")
    await settled()
    x1 = await page.evaluate(f"{B}.G.p.x")
    check(x1 >= 3 and x1 == int(x1), f"holding the key walks several squares and stops on a square: {x1}")
    # every monster gone, the player on the open exit: the level is cleared
    await page.evaluate(f"""(() => {{ const b = {B}, G = b.G; G.enemies = []; G.p.x = G.p.tx = Math.round(G.p.x); G.p.y = G.p.ty = 1;
        G.exit = b.idx(G.p.x, 1); G.map[G.exit] = 0; G.exitShown = true; }})()""")
    await wait_js(page, f"{B}.G.lv === 2 && {B}.G.phase !== 'clear'", timeout=5000)
    check(json.loads(await page.evaluate("localStorage.getItem('bombasz-save')"))["lv"] == 2, "the next level is saved")
    # the last life ends the game
    await wait_js(page, f"{B}.G.phase === 'play'", timeout=4000)
    await page.evaluate(f"""(() => {{ const G = {B}.G; G.lives = 1;
        G.enemies.push({{t: 'potty', x: G.p.x, y: G.p.y, fx: 1, fy: 1, tx: 1, ty: 1, dx: 0, dy: 0, dying: 0, ph: 0}}); }})()""")
    await page.locator("#ov h2", has_text="Vége").wait_for(timeout=5000)
    check(await page.evaluate("localStorage.getItem('bombasz-save')") is None, "the save is cleared at game over")
    check(json.loads(await page.evaluate("localStorage.getItem('bombasz-best')"))["score"] > 0, "the record is saved")
    await page.locator('#card button[data-act="new"]').click()
    check(await page.locator("#ov").is_hidden(), "New game closes the end window")
    check(await page.evaluate(f"[{B}.G.lv, {B}.G.lives, {B}.G.score, {B}.G.pw.bombs]") == [1, 3, 0, 1], "a new game starts from zero")


async def sc_bomber_levels(page):
    res = await page.evaluate("""(() => { const b = __bombasz, bad = []; let slow = 0;
        for (let lv = 1; lv <= 60; lv++) for (let s = 1; s <= 10; s++) {
            const t = performance.now(), L = b.genLevel(lv, s * 7919 + lv); slow = Math.max(slow, performance.now() - t);
            const e = L ? b.checkLevel(L) : 'no level'; if (e) bad.push(lv + '/' + s + ': ' + e); }
        return {bad: bad.slice(0, 5), slow}; })()""")
    check(not res["bad"], f"every generated level passes the check: {res['bad']}")
    check(res["slow"] < 250, f"one level is generated quickly: {res['slow']:.0f} ms")


async def sc_bomber_gamepad(page):
    await page.add_init_script(PAD)
    await page.reload()
    await page.evaluate("dispatchEvent(new Event('gamepadconnected'))")
    await page.wait_for_timeout(200)
    await pad(page, 0)                                   # A in the menu presses the highlighted button
    check(await page.locator("#ov").is_hidden(), "the A button starts the game from the menu")
    await wait_js(page, "__bombasz.G.phase === 'play'", timeout=4000)
    x0 = await page.evaluate("__bombasz.G.p.x")
    await pad(page, 15, 60)                              # a short d-pad press is one square
    await page.wait_for_timeout(500)
    check(await page.evaluate("__bombasz.G.p.x") == x0 + 1, "one d-pad press moves exactly one square")
    await pad(page, 0)                                   # A drops a bomb
    check(await page.evaluate("__bombasz.G.bombs.length") == 1, "the A button drops a bomb")
    await pad(page, 9)                                   # Start pauses
    await page.locator("#ov h2", has_text="Szünet").wait_for(timeout=2000)



# ---------------------------------------------------------------- Mahjong

def mj_save(page):
    return page.evaluate("JSON.parse(localStorage.getItem('mahjong-save'))")


async def mj_tap(page, i, touch=False):
    x, y = await page.evaluate(
        "i => { const R = __mahjong.tileRect(i), c = document.getElementById('cv').getBoundingClientRect(); "
        "return [c.left + R.x + R.w / 2, c.top + R.y + R.h / 2]; }", i)
    await (page.touchscreen.tap(x, y) if touch else page.mouse.click(x, y))


# The pair to take next. On a stacked board a small solver (depth-first, remembers dead positions) finds a way to
# clear what is left. It counts positions, not milliseconds, so a slow machine plays exactly like a fast one (a full
# Small Tower needs at most ~100 000); past the budget, or on a board that cannot be cleared, the pair that leaves
# the most free pairs is taken.
# `back` (steps taken back after a dead end) varies the choice. Connect boards take the offered pairs in turn.
MJ_PICK = """back => { const M = __mahjong, G = M.G, ps = M.pairsNow(); if (!ps.length) return null;
  if (G.kind !== 's') return ps[back % ps.length];
  const seen = new Set(); let budget = 400000;
  const dfs = left => { if (!left) return true; if (--budget < 0) return false;
    const key = Array.prototype.join.call(G.on, ''); if (seen.has(key)) return false; seen.add(key);
    for (const [a, b] of M.pairsNow()) { G.on[a] = G.on[b] = 0; const ok = dfs(left - 2); G.on[a] = G.on[b] = 1; if (ok) return true; }
    return false; };
  const left = Array.prototype.reduce.call(G.on, (s, x) => s + (x ? 1 : 0), 0);
  for (const [a, b] of ps) { G.on[a] = G.on[b] = 0; const ok = dfs(left - 2); G.on[a] = G.on[b] = 1; if (ok) return [a, b]; }
  const score = ps.map(([a, b]) => { G.on[a] = G.on[b] = 0; const n = M.pairsNow().length; G.on[a] = G.on[b] = 1; return n; });
  const order = ps.map((p, i) => i).sort((x, y) => score[y] - score[x]);
  return ps[order[back % order.length]]; }"""


async def mj_play(page, touch=False, limit=300):
    """Takes the first pair the game offers until a window comes; the stuck window is answered with a shuffle."""
    back = 0
    for _ in range(limit):
        if await page.locator("#ov").is_visible():
            t = await page.locator("#ovc").inner_text()
            if "Elakadtál" in t:
                mix, undo = page.locator('#ovc [data-a="mix"]'), page.locator('#ovc [data-a="undo"]:not(:disabled)')
                if await mix.count():
                    await mix.click()
                    continue
                if await undo.count():        # shuffling cannot help (two tiles on each other): step back to the last checked shuffle, try another way
                    await undo.click()
                    await page.evaluate("(() => { const M = __mahjong, G = M.G;"
                                        " while (G.h.length > G.lk) M.undo(); })()")
                    back += 1
                    continue
            return t
        pairs = await page.evaluate(MJ_PICK, back)
        if not pairs:
            await page.wait_for_timeout(450)
            continue
        a, b = pairs
        await mj_tap(page, a, touch)
        await mj_tap(page, b, touch)
    return ""


async def sc_mahjong(page):
    await page.locator('#ovc [data-m="c"]').click()
    await page.locator('#ovc [data-l="kicsi"]').click()
    check(await page.locator("#ov").is_hidden(), "the Small Tower layout starts")
    blocked = await page.evaluate("(() => { const G = __mahjong.G; for (let i = 0; i < G.T.n; i++) "
                                  "if (G.on[i] && !__mahjong.isFree(G.T, G.on, i) && !G.T.A[i].some(j => G.on[j])) return i; return -1; })()")
    check(blocked >= 0, "the layout has a tile closed in from both sides")
    await mj_tap(page, blocked)
    check("be van zárva" in await page.locator("#msg").inner_text(), "a closed-in tile is refused with a message")
    a, b = await page.evaluate(MJ_PICK, 0)    # a pair on the way to a clear board (any pair can leave it unclearable)
    await mj_tap(page, a)
    await mj_tap(page, b)
    check(len((await mj_save(page))["game"]["h"]) == 1, "two matching free tiles go away and the move is saved")
    await page.locator("#undo").click()
    check(len((await mj_save(page))["game"]["h"]) == 0, "undo puts them back")
    await mj_tap(page, a)
    await mj_tap(page, b)
    await page.reload()
    await page.wait_for_timeout(400)
    check(await page.locator("#ov").is_hidden() and await page.evaluate("__mahjong.G.h.length") == 1, "the game comes back after a reload")
    await page.locator("#hint").click()
    check(await page.evaluate("!!__mahjong.G.hint"), "the hint marks a pair")
    t = await mj_play(page)
    check("Kiraktad" in t, f"clearing the board brings the win window: {t[:40]!r}")
    s = await mj_save(page)
    check(s["game"] is None and s["stats"]["c-kicsi"]["w"] == 1, f"the win is counted: {s['stats']}")
    await page.locator('#ovc [data-a="again"]').click()
    check(await page.locator("#ov").is_hidden() and await page.evaluate("__mahjong.G.h.length") == 0, "New game deals again")


async def sc_mahjong_time(page):
    await page.locator('#ovc [data-m="t"]').click()
    await page.locator('#ovc [data-l="piramis"]').click()
    tl = await page.evaluate("__mahjong.G.tl")
    a, b = (await page.evaluate("__mahjong.pairsNow()"))[0]
    await mj_tap(page, a)
    await mj_tap(page, b)
    check(await page.evaluate("__mahjong.G.tl") == tl + 3, "a pair gives three seconds")
    await page.evaluate("__mahjong.G.tl = 2")
    await page.locator("#ovc", has_text="Lejárt az idő").wait_for(timeout=5000)
    check((await mj_save(page))["game"] is None, "running out of time ends the game")
    await page.locator('#ovc [data-a="again"]').click()
    check(await page.locator("#ov").is_hidden() and await page.evaluate("__mahjong.G.m") == "t", "New game starts another time rush")


async def sc_mahjong_connect(page):
    await page.locator('#ovc [data-m="k"]').click()
    await page.locator('#ovc [data-l="e"]').click()
    g = await page.evaluate("__mahjong.G")
    far = await page.evaluate("(() => { const G = __mahjong.G; for (let i = 0; i < G.g.length; i++) for (let j = i + 1; j < G.g.length; j++) "
                              "if (G.g[i] === G.g[j] && !__mahjong.connPath(G.g, G.W, G.H, i, j)) return [i, j]; return null; })()")
    if far:
        await mj_tap(page, far[0])
        await mj_tap(page, far[1])
        check("összekötni" in await page.locator("#msg").inner_text() and await page.evaluate("__mahjong.G.h.length") == 0,
              "two matching tiles that cannot be linked stay")
    t = await mj_play(page)
    check("Kiraktad" in t, f"Connect: clearing the board wins: {t[:40]!r}")
    check((await mj_save(page))["stats"]["k-e"]["w"] == 1, "the Connect win is counted")


async def sc_mahjong_keys(page):
    await page.locator('#ovc [data-m="d"]').click()
    check(await page.locator("#ov").is_hidden() and await page.evaluate("__mahjong.G.m") == "d", "the daily puzzle starts")
    for k in ["ArrowRight", "ArrowDown", "ArrowLeft"]:
        await page.keyboard.press(k)
    cur = await page.evaluate("__mahjong.G.cur")
    await page.keyboard.press("Space")
    sel = await page.evaluate("__mahjong.G.sel")
    check(sel == cur or await page.locator("#msg.warn").count() == 1, "Space picks the tile under the cursor")
    await page.keyboard.press("k")
    check(await page.evaluate("__mahjong.G.sh") == 1, "K shuffles")
    await page.keyboard.press("j")
    check(await page.evaluate("__mahjong.G.hi") == 1, "J gives a hint")
    await page.keyboard.press("Escape")
    await page.locator("#ovc", has_text="Folytatás").wait_for(timeout=2000)
    await page.keyboard.press("Escape")
    check(await page.locator("#ov").is_hidden(), "Escape opens and closes the menu")



VT_SPY = ("(() => { const real = document.startViewTransition; window.__vt = 0; if (real) document.startViewTransition ="
          " function (cb) { window.__vt++; return real.call(document, cb); }; })()")


async def sc_mahjong_transition(page):
    await page.evaluate(VT_SPY)
    await page.locator('#ovc [data-m="c"]').click()
    await page.locator('#ovc [data-l="kicsi"]').click()
    check(await page.locator("#ov").is_hidden(), "going to the board is instant (no transition that would eat a tap)")
    n = await page.evaluate("window.__vt")
    check(n >= 1, f"the level picker opened with a View Transition: {n}")
    await page.keyboard.press("Escape")
    check(await page.evaluate("window.__vt") == n + 1, "the menu opens with a View Transition")
    await page.locator("#ovc", has_text="Folytatás").wait_for(timeout=1000)
    await page.keyboard.press("Escape")
    a, b = (await page.evaluate("__mahjong.pairsNow()"))[0]
    await mj_tap(page, a)
    await mj_tap(page, b)
    check(await page.evaluate("__mahjong.G.h.length") == 1, "a pair can be taken right after the menu closes")
    await page.emulate_media(reduced_motion="reduce")
    await page.keyboard.press("Escape")
    check(await page.evaluate("[window.__vt, document.getElementById('ov').hidden]") == [n + 1, False],
          "reduced motion: the menu opens at once, without a transition")


async def sc_mahjong_dead(page):
    await page.locator('#ovc [data-m="c"]').click()
    await page.locator('#ovc [data-l="kicsi"]').click()
    a, b = (await page.evaluate("__mahjong.pairsNow()"))[0]
    await mj_tap(page, a)
    await mj_tap(page, b)
    # leave only two matching tiles, one on top of the other: no shuffle can ever free the lower one
    ok = await page.evaluate("""(() => { const M = __mahjong, G = M.G, n = G.T.n, live = [];
      for (let i = 0; i < n; i++) if (G.on[i]) live.push(i);
      for (const i of live) for (const j of live) { if (i === j) continue;
        const on = G.on.slice(); on.fill(0); on[i] = on[j] = 1;
        if (!M.isFree(G.T, on, i) && M.isFree(G.T, on, j)) { for (let k = 0; k < n; k++) G.on[k] = on[k]; G.f[j] = G.f[i]; M.draw(); return true; } }
      return false; })()""")
    check(ok, "the small tower has two tiles on top of each other")
    check(await page.evaluate("__mahjong.pairsNow().length") == 0, "the stacked pair cannot be taken")
    await page.locator("#mix").click()
    await page.locator("#ovc", has_text="keveréssel sem").wait_for(timeout=5000)
    check(await page.locator('#ovc [data-a="mix"]').count() == 0, "a shuffle that cannot help is not offered again")
    undo = page.locator('#ovc [data-a="undo"]')
    check(await undo.is_enabled(), "stepping back stays possible after the useless shuffle")
    await undo.click()
    check(await page.locator("#ov").is_hidden() and await page.evaluate("__mahjong.G.h.length") == 0, "stepping back closes the window")
    # a column of three and one more tile: no shuffle can clear it, but a random one may still leave a pair.
    # Such a shuffle must not lock the steps before it, or that pair leads into a dead end with no way back.
    a, b = await page.evaluate(MJ_PICK, 0)
    await mj_tap(page, a)
    await mj_tap(page, b)
    ok = await page.evaluate("""(() => { const M = __mahjong, G = M.G, n = G.T.n;
      for (let i = 0; i < n; i++) for (const j of G.T.A[i]) for (const k of G.T.A[j]) for (let m = 0; m < n; m++) {
        if ([i, j, k].includes(m) || G.T.A[m].length || G.T.B[m].length) continue;
        for (let q = 0; q < n; q++) G.on[q] = 0; G.on[i] = G.on[j] = G.on[k] = G.on[m] = 1;
        G.f[i] = G.f[j] = G.f[k] = G.f[m] = 0; M.draw(); return true; }
      return false; })()""")
    check(ok, "the small tower has a column of three tiles and a tile beside it")
    await page.locator("#mix").click()
    await page.wait_for_timeout(200)
    check(await page.evaluate("__mahjong.G.lk") == 0 and await page.locator("#undo").is_enabled(),
          "a shuffle that cannot make the board clearable keeps the earlier steps undoable")
    check("nem rakható ki" in await page.locator("#msg").inner_text() or await page.locator("#ovc", has_text="keveréssel sem").is_visible(),
          "the player is told the shuffle did not help")

async def sc_mahjong_broken(page):
    check(await page.locator("#ovc", has_text="Klasszikus").is_visible(), "a broken save starts at the menu")
    check(await page.evaluate("({}).polluted") is None, "the broken save did not reach the object prototype")


# Forces the lowest decorative quality from the first line of the page on (also after a reload).
LOW_QUALITY = ("Object.defineProperty(window, 'Kepesseg', {configurable: true, get() { return this.__k; },"
               " set(v) { v.setQuality(0); this.__k = v; }})")


def low_quality(fn):
    """The same play-through with the fewest effects: the game logic must not depend on the visual quality."""
    async def run(page):
        await page.add_init_script(LOW_QUALITY)
        await page.reload()
        check(await page.evaluate("Kepesseg.quality()") == 0, "the lowest quality is in effect")
        await fn(page)
        check(await page.evaluate("Kepesseg.quality()") == 0, "the lowest quality stayed in effect")
    return run


def with_caps(mode, fn):
    """The same play-through while the modern APIs are missing, refuse, or throw (see CAPS_MOCK)."""
    async def run(page):
        await page.add_init_script(CAPS_MOCK + f"({json.dumps(mode)})")
        await page.reload()
        await fn(page)
    return run


CAPS_GAMES = [("kardvihar", "Blade Storm", sc_blade), ("tankorseg", "Tank Guard", sc_tank_over),
              ("flipper", "Pinball", sc_pinball), ("horda", "Horde", sc_horde),
              ("mahjong", "Mahjong", sc_mahjong), ("gyemantbanya", "Diamond Mine", sc_gems)]
CAPS_MODES = {"missing": "missing", "reject": "refused", "throw": "throwing"}


SCENARIOS = [
    ("horda", "reading kit repairs broken shared saves and splits long words", sc_kit,
     save(**{"olvaso:xp": -50, "olvaso:settings": {"split": "<img src=x>"}, "olvaso:sound": "igen",
             "olvaso:mastery": {"fék": 3, "rossz": "x", "negatív": -2, "x" * 80: 1}})),
    ("bunyo", "reading kit: a rarely read word comes more often, never twice in a row", sc_kit_weighting,
     save(**{"olvaso:mastery": {"fék": 8, "lánc": 8, "nyereg": 8}})),
    ("bringa-muhely", "Bike Shop: a full repair job pays", sc_bike_shop,
     save(**{"bringa-muhely:save": {"intro": True}, "bringa:penz": 0})),
    ("kocka-kert", "Farm Empire: an exact delivery pays double", sc_farm_delivery,
     save(**{"kocka-kert:save": {**FARM, "money": 0, "inv": {"repa": 3},
                                 "orders": [{"who": "Piac", "items": [{"c": "repa", "n": 2}], "pay": 12}]}})),
    ("kocka-kert", "Farm Empire: dig, sow and water", sc_farm_tile, save(**{"kocka-kert:save": FARM})),
    ("kalandor", "Dungeon: the right picture turns on the compass", sc_dungeon,
     save(**{"kalandor:save": dict(v=1, x=16, y=14, hp=20, lvl=1, xp=0, gold=0, pot=1, sword=0, shield=0, q=0, qs="new",
                                   prog=0, compass=False, got=[], dead=[], intro=True)})),
    ("kertvedo", "Invasion: planting costs sun", sc_invasion, None),
    ("bunyo", "Brawl: hits take health", sc_brawl, None),
    ("horda", "Horde: the squad fights, pause works", sc_horde, None),
    ("horda", "Horde: turning the phone on its side shows a hint and pauses the game", sc_rotate, None),
    ("dobozmester", "Sokoban: push the crate onto the target and save the level", sc_sokoban, None),
    ("tankorseg", "Tank Guard: start a battle and fire a shot", sc_tank, None),
    ("tankorseg", "Tank Guard: losing the last tank ends the game, New game closes the window", sc_tank_over, None),
    ("tankorseg", "Tank Guard: a game controller starts the battle, drives and fires", sc_tank_gamepad, None),
    ("kokori-kaland", "Stone Age Quest: the caveman walks and the run is saved", sc_caveman, None),
    ("kokori-kaland", "Stone Age Quest: reduced motion turns off the screen shake", sc_caveman_calm, None),
    ("flipper", "Pinball: a drained ball is counted, the last one ends the game, New game restarts", sc_pinball, None),
    ("flipper", "Pinball: a finished mission unlocks the next table, the game survives a reload", sc_pinball_tables, None),
    ("pici-gyumolcsvago", "Tiny Fruit Slicer: tap, swipe and key cut, the tenth fruit parties, the lock, reload, reset", sc_baby, None),
    ("pici-gyumolcsvago", "Tiny Fruit Slicer: the controller's Start opens the menu only when held", sc_baby_gamepad, None),
    ("pici-gyumolcsvago", "Tiny Fruit Slicer: a broken save starts with the defaults", sc_baby_broken,
     {"pici-gyumolcsvago-save": '{"speed":"__proto__","sound":"igen","total":-5}'}),
    ("kigyo", "Snake: an apple makes it longer, the game survives a reload, the wall ends it, New game restarts", sc_snake, None),
    ("kigyo", "Snake: a swipe turns it, the wrap-around wall lets it through", sc_snake_swipe, None),
    ("nyilak", "Arrows: a free arrow slides out, a blocked one costs a heart, reload, hint, win, losing, Again", sc_arrows, None),
    ("nyilak", "Arrows: the keyboard cursor taps arrows, Escape pauses and resumes", sc_arrows_keys, None),
    ("falbonto", "Breakout: a lost ball takes a life, the last one ends the game, New game restarts", sc_breakout, None),
    ("gyemantbanya", "Diamond Mine: a wrong cell costs a heart, the solver's solution wins", sc_gems, None),
    ("kincsvadasz", "Treasure Hunter: a wrong cell costs a heart, the solver's solution wins", sc_treasure, None),
    ("betubanya", "Letter Mine: a reading round gives XP that survives a reload, the teacher PIN works", sc_letter_mine, None),
    ("cornholescore", "Cornhole: two ACL rounds, undo, the match survives a reload", sc_cornhole, None),
    ("cornholescore", "Cornhole: a broken save starts a new match", sc_cornhole_broken,
     {"cornhole-score-state-v1": '{"rounds":[[99,"x"],null],"gameActive":true,"targetScore":"<b>","gameMode":"zz"}'}),
    ("teglatoro", "Bricks: a swipe shoots, the round counter grows, the save survives a reload", sc_bricks_swipe, None),
    ("teglatoro", "Bricks: arrow keys aim, Space shoots, muting is kept after a reload", sc_bricks_keys, None),
    ("horda", "Horde: Ultra level is saved, swarms the squad, keeps its own record", sc_horde_ultra, None),
    ("csapda", "Trap: level 1 cleared and saved", sc_trap_1, None),
    ("csapda", "Trap: the weak floor kills and the death is counted", sc_trap_2,
     save(**{"csapda:save": {"done": {"0": 0}, "deaths": {}, "total": 0, "intro": True}})),
    ("betu-csata", "Arena: a casual round runs", sc_arena, None),
    ("bringa-futam", "Downhill: the race clock starts after the countdown", sc_downhill, None),
    ("e-utveszto", "E-Maze: running out of time takes a life", sc_maze_timeout, save(**{"e-utveszto-save": MAZE})),
    ("e-utveszto", "E-Maze: the last life ends the game, New game restarts", sc_maze_over,
     save(**{"e-utveszto-save": {**MAZE, "lives": 1}})),
    ("e-utveszto", "E-Maze: the player moves and the save survives a reload", sc_maze_walk, None),
    ("pasziansz", "Solitaire: a checked deal, drawing, undo, the game survives a reload, a hint", sc_solitaire_draw, None),
    ("pasziansz", "Solitaire: dragging the last card wins, the win is counted, New game deals again", sc_solitaire_win,
     solitaire_save(NEAR_WIN, auto=False)),
    ("pasziansz", "Solitaire: when no move is left the stuck window comes, its undo takes the move back", sc_solitaire_stuck,
     solitaire_save(_stuck_deal())),
    ("kozapor", "Rock Storm: a shot splits a rock, a rock takes a life, reload, the last life ends it, New game", sc_rocks, None),
    ("kozapor", "Rock Storm: holding a touch button turns the ship, letting go stops it", sc_rocks_touch, None),
    ("urflotta", "Space Fleet: a shot downs an alien, a bullet takes a life, reload, landing ends it, New game", sc_fleet, None),
    ("szarnycsapas", "Wing Flap: tap to fly through gaps, pause keeps the bird in place, the ground ends it", sc_flap, None),
    ("bunyo", "Brawl: reduced motion turns off the screen shake", sc_brawl_calm, None),
    ("csapda", "Trap: reduced motion throws fewer pieces and the falling block does not shake", sc_trap_calm, None),
    ("dobozmester", "Sokoban: reduced motion keeps the worker from hopping", sc_sokoban_calm, None),
    ("e-utveszto", "E-Maze: reduced motion stops the blinking", sc_maze_calm, None),
    ("kalandor", "Dungeon: reduced motion stops the bobbing", sc_dungeon_calm, None),
    ("kigyo", "Snake: reduced motion turns the crash flash into a frame", sc_snake_calm, None),
    ("kozapor", "Rock Storm: reduced motion draws see-through instead of blinking", sc_rocks_calm, None),
    ("nyilak", "Arrows: reduced motion keeps crashed arrows red instead of blinking", sc_arrows_calm, None),
    ("szarnycsapas", "Wing Flap: reduced motion turns the crash flash into a frame", sc_flap_calm, None),
    ("tankorseg", "Tank Guard: reduced motion stops the blinking", sc_tank_calm, None),
    ("urflotta", "Space Fleet: reduced motion throws fewer sparks", sc_fleet_calm, None),
    ("hegyormi-var", "Minecraft plan viewer: no animation, also with reduced motion", sc_viewer_calm, None),
    ("duplazo", "Doubler: merge, undo, reload, 2048 win window, stuck window, New game", sc_doubler, None),
    ("duplazo", "Doubler: a mouse swipe moves the tiles", sc_doubler_swipe, None),
    ("kardvihar", "Blade Storm: slash a slime, next wave, a skill, a hit, a roll, reload, golem wave, death, New game", sc_blade, None),
    ("kardvihar", "Blade Storm: dragging on the arena moves, a tap slashes", sc_blade_touch, None),
    *[(g, f"{name}: plays the same with {word} browser APIs (vibration, Wake Lock, View Transitions, orientation)",
       with_caps(mode, fn), None) for g, name, fn in CAPS_GAMES for mode, word in CAPS_MODES.items()],
    ("kardvihar", "Blade Storm, fewest effects (adaptive quality 0): the same play-through passes", low_quality(sc_blade), None),
    ("kozapor", "Rock Storm, fewest effects (adaptive quality 0): the same play-through passes", low_quality(sc_rocks), None),
    ("kokori-kaland", "Stone Age Quest, fewest effects (adaptive quality 0): walking and saving work", low_quality(sc_caveman), None),
    ("horda", "Horde, fewest effects (adaptive quality 0): the squad fights, pause works", low_quality(sc_horde), None),
    ("flipper", "Pinball, fewest effects (adaptive quality 0, no glow): drains and game over work", low_quality(sc_pinball), None),
    ("kardvihar", "Blade Storm: the screen stays on only while playing (pause, hidden tab, game over)", sc_blade_wakelock, None),
    ("kardvihar", "Blade Storm: a hit rumbles the controller, the switch turns it off and is remembered", sc_blade_haptics, None),
    ("szigetrepulo", "Island Flyer: a ring, a roll bonus, a crash, reload, broken save, game over, New game, out of fuel", sc_island, None),
    ("szigetrepulo", "Island Flyer: the mouse steers, holding it boosts, a click rolls, K changes the view", sc_island_touch, None),
    ("napszel", "Sunwind: pedal, deer crash, rabbit hop, pothole, bottle, overtake, checkpoint, reload, broken save, game over, time out", sc_sunwind, None),
    ("napszel", "Sunwind: dragging on the road steers, a tap hops", sc_sunwind_touch, None),
    ("napszel", "Sunwind: a game controller starts, steers, pedals, hops and pauses", sc_sunwind_gamepad, None),
    ("napszel", "Sunwind: TV keys (Enter pedals, Escape pauses) on a wide screen", sc_sunwind_tv, None),
    ("napszel", "Sunwind, fewest effects (adaptive quality 0): the same play-through passes", low_quality(sc_sunwind), None),
    ("napszel-3d", "Sunwind 3D: pedal, deer crash, rabbit hop, pothole, bottle, overtake, cruise, camera, checkpoint, reload, broken save, game over, time out", sc_sunwind3d, None),
    ("napszel-3d", "Sunwind 3D: dragging on the picture steers, a click hops", sc_sunwind3d_touch, None),
    ("napszel-3d", "Sunwind 3D: a game controller starts, steers, pedals, hops, cruises and pauses", sc_sunwind3d_gamepad, None),
    ("napszel-3d", "Sunwind 3D: TV keys (Enter pedals, Escape pauses) on a wide screen", sc_sunwind3d_tv, None),
    ("napszel-3d", "Sunwind 3D: without WebGL a notice links the 2D game", sc_sunwind3d_nogl, None),
    ("napszel-3d", "Sunwind 3D, fewest effects (adaptive quality 0): the same play-through passes", low_quality(sc_sunwind3d), None),
    ("bombasz", "Bomb Maze: a bomb burns a crate and a monster, costs a life, reload, pause, one press one square, exit, game over, New game", sc_bomber, None),
    ("bombasz", "Bomb Maze: 600 generated levels pass the check", sc_bomber_levels, None),
    ("bombasz", "Bomb Maze: a game controller starts, walks, drops a bomb and pauses", sc_bomber_gamepad, None),
    ("szigetrepulo", "Island Flyer: reduced motion keeps the cockpit still, a slow device gets a coarser picture", sc_island_calm, None),
    ("mahjong", "Mahjong: a closed tile is refused, a pair, undo, reload, hint, clearing wins, New game", sc_mahjong, None),
    ("mahjong", "Mahjong: Time Rush adds time for a pair, running out ends it, New game", sc_mahjong_time, None),
    ("mahjong", "Mahjong: Connect refuses a pair that cannot be linked and is cleared", sc_mahjong_connect, None),
    ("mahjong", "Mahjong: the daily puzzle with the keyboard: cursor, pick, shuffle, hint, Escape", sc_mahjong_keys, None),
    ("mahjong", "Mahjong: the menu fades in (View Transition), the board takes taps at once, reduced motion skips it", sc_mahjong_transition, None),
    ("mahjong", "Mahjong: two tiles left on each other: no useless shuffle offered, stepping back still works", sc_mahjong_dead, None),
    ("mahjong", "Mahjong: a broken save starts at the menu", sc_mahjong_broken,
     {"mahjong-save": '{"game":{"m":"c","lay":"__proto__","f":[1],"h":[[0,0]],"lk":0},"stats":{"__proto__":{"polluted":1}}}'}),
]


async def run_scenario(browser, base, game, fn, seed):
    async with Run(browser, base, seed=seed) as r:
        await r.goto(f"{game}/index.html")
        try:
            await fn(r.page)
        except Fail as e:
            return [str(e)] + r.errors
        except Exception as e:
            return [f"{type(e).__name__}: {str(e).splitlines()[0]}"] + r.errors
        return r.errors


# ---------------------------------------------------------------- browser capabilities (tools/shared/kepesseg.js)

# Mocks for the modern browser APIs, one mode per page: 'ok' (works), 'missing' (the browser does not have it),
# 'reject' (the promise is refused) and 'throw' (the call throws). Everything the module asks for is logged in
# window.__caps. __fs(on) and __visible(on) fake entering fullscreen and hiding the tab.
CAPS_MOCK = r"""
(mode => {
  const log = window.__caps = {vibrate: [], rumble: [], wlRequest: 0, wlRelease: 0, vt: 0, lock: [], unlock: 0};
  const def = (o, k, v) => { try { Object.defineProperty(o, k, {value: v, configurable: true, writable: true}); } catch (e) {} };
  const fail = what => { if (mode === 'throw') throw new Error(what + ' throws');
    return Promise.reject(new DOMException(what + ' refused', 'NotAllowedError')); };
  window.__fs = on => { def(document, 'fullscreenElement', on ? document.documentElement : null);
    document.dispatchEvent(new Event('fullscreenchange')); };
  window.__visible = on => { def(document, 'visibilityState', on ? 'visible' : 'hidden'); def(document, 'hidden', !on);
    if (!on && window.__sentinel) window.__sentinel.release();
    document.dispatchEvent(new Event('visibilitychange')); };
  if (mode === 'missing') {
    def(navigator, 'vibrate', undefined); def(navigator, 'wakeLock', undefined); def(document, 'startViewTransition', undefined);
    if (screen.orientation) { def(screen.orientation, 'lock', undefined); def(screen.orientation, 'unlock', undefined); }
    def(window, 'PressureObserver', undefined);
    return;
  }
  def(navigator, 'vibrate', p => { if (mode === 'throw') throw new Error('vibrate throws'); log.vibrate.push(p); return mode === 'ok'; });
  const actuator = {effects: ['dual-rumble'], reset: () => Promise.resolve('complete'),
    playEffect: (t, o) => { log.rumble.push(o.duration); return mode === 'ok' ? Promise.resolve('complete') : fail('playEffect'); }};
  window.__pad = {id: 'test pad', index: 0, connected: true, mapping: 'standard', axes: [0, 0, 0, 0],
    buttons: Array.from({length: 17}, () => ({pressed: false, value: 0})), vibrationActuator: actuator};
  def(navigator, 'getGamepads', () => [window.__pad]);
  def(navigator, 'wakeLock', {request: () => { log.wlRequest++; if (mode !== 'ok') return fail('wakeLock');
    const s = new EventTarget(); s.released = false;
    s.release = () => { if (!s.released) { s.released = true; log.wlRelease++; s.dispatchEvent(new Event('release')); } return Promise.resolve(); };
    window.__sentinel = s; return Promise.resolve(s); }});
  def(document, 'startViewTransition', cb => { log.vt++; if (mode === 'throw') throw new Error('startViewTransition throws');
    const done = new Promise(r => requestAnimationFrame(() => { cb(); r(); }));
    const no = () => Promise.reject(new DOMException('skipped', 'AbortError'));
    return {ready: mode === 'ok' ? done : no(), updateCallbackDone: done, finished: mode === 'ok' ? done : no(), skipTransition() {}}; });
  if (screen.orientation) {
    def(screen.orientation, 'lock', o => { log.lock.push(o); return mode === 'ok' ? Promise.resolve() : fail('lock'); });
    def(screen.orientation, 'unlock', () => { log.unlock++; if (mode === 'throw') throw new Error('unlock throws'); });
  }
  def(window, 'PressureObserver', mode === 'throw' ? function () { throw new Error('PressureObserver throws'); }
    : function (cb) { this.observe = () => { window.__pressure = cb; return mode === 'ok' ? Promise.resolve() : Promise.reject(new Error('no')); }; });
})"""

CAPS_PAGE = ('<!doctype html><html lang="hu"><head><meta charset="utf-8">'
             '<meta name="games:orientation" content="portrait"></head><body>'
             '<div class="top-bar"><button type="button" class="hap-btn" style="display:none">R</button></div>'
             '<p id="screen">menu</p><script>{module}</script>'
             '<script>window.__early = Kepesseg.haptic("hurt")</script></body></html>')

# Feeds the quality meter fake frame times: ms per frame, for how long.
FEED = "([ms, total]) => { let l; for (let t = 0; t < total; t += ms) l = Kepesseg.quality(window.__qt = (window.__qt || 1000) + ms); return l; }"


async def caps_case(browser, base, mode, reduced=False):
    module = (ROOT / "tools" / "shared" / "kepesseg.js").read_text(encoding="utf-8")
    async with Run(browser, base, mobile=True, hooks=False) as r:
        await r.ctx.add_init_script(CAPS_MOCK + f"({json.dumps(mode)})")
        await r.ctx.route(f"{base}/__caps.html", lambda rt: rt.fulfill(
            status=200, content_type="text/html", body=CAPS_PAGE.replace("{module}", module)))
        if reduced:
            await r.page.emulate_media(reduced_motion="reduce")
        await r.goto("__caps.html")
        p, ev = r.page, r.page.evaluate
        log = lambda: ev("window.__caps")
        try:
            check(await ev("window.__early") is False, "no vibration before the first tap (page load)")
            await p.touchscreen.tap(50, 200)                      # the first user gesture
            shown = await ev("getComputedStyle(document.querySelector('.hap-btn')).display")
            n = await ev("(async () => { let n = 0; Kepesseg.transition(() => n++); const now = n;"
                         " await new Promise(r => setTimeout(r, 120)); return [now, n]; })()")
            await ev("Kepesseg.wakeLock(true)")
            await p.wait_for_timeout(50)
            await ev("__fs(true)")
            await ev("__fs(false)")
            hit = await ev("Kepesseg.haptic('hurt')")
            check(await ev("Kepesseg.haptic('nonsense') === false && Kepesseg.haptic(-5) === false"),
                  "an unknown or negative pattern is ignored")
            check(await ev(FEED, [16, 2000]) in (0, 1, 2), "the quality meter answers")
            if mode == "missing":
                check(shown == "none" and not hit, f"missing APIs: no vibration button, nothing vibrates ({shown}, {hit})")
                check(n == [1, 1], f"missing View Transitions: the screen changes at once, once: {n}")
                check(not await ev("Kepesseg.wakeLockHeld()"), "missing Wake Lock: nothing is held")
            elif mode in ("reject", "throw"):
                check(n[1] == 1, f"{mode}: the screen change still happens exactly once: {n}")
                check(not await ev("Kepesseg.wakeLockHeld()"), f"{mode}: a refused Wake Lock is not counted as held")
                c = await log()
                check(c["wlRequest"] == 1, f"{mode}: Wake Lock was asked once: {c}")
            elif reduced:
                c = await log()
                check(n == [1, 1] and c["vt"] == 0, f"reduced motion: no View Transition, instant change: {n} {c}")
                check(await ev("Kepesseg.quality()") <= 1, "reduced motion: decorative effects are cut")
            else:
                c = await log()
                check(n == [0, 1] and c["vt"] == 1, f"View Transition is used, the change runs once: {n} {c}")
                check(c["lock"] == ["portrait"] and c["unlock"] == 1, f"orientation locks in fullscreen, unlocks after: {c}")
                await ev("Object.defineProperty(screen.orientation, 'type', {value: 'landscape-primary', configurable: true}); __fs(true); __fs(false)")
                c = await log()
                check(c["lock"] == ["portrait"] and c["unlock"] == 1, f"held sideways: no lock, never turns the picture: {c}")
                check(c["vibrate"] == [45] and c["rumble"] == [45], f"'hurt' vibrates the phone and the pad: {c}")
                check(shown == "inline-flex", f"the vibration button shows on a touch screen: {shown}")
                await p.wait_for_timeout(150)
                many = await ev("[...Array(10)].map(() => Kepesseg.haptic('hit')).filter(Boolean).length")
                check(many == 1, f"ten quick hits vibrate once: {many}")
                await p.wait_for_timeout(150)
                await ev("__caps.vibrate = []; __caps.rumble = []; Kepesseg.haptic('reward')")
                await p.wait_for_timeout(200)
                c = await log()
                check(c["vibrate"] == [[25, 50, 25]] and c["rumble"] == [25, 25], f"a pattern reaches both outputs: {c}")
                await p.wait_for_timeout(150)
                await ev("__caps.vibrate = []; Kepesseg.haptic([5000])")
                check((await log())["vibrate"] == [200], "a long pattern is cut to 200 ms")
                # the switch: off stops everything and is remembered
                await p.locator(".hap-btn").click()
                await p.wait_for_timeout(150)
                await ev("__caps.vibrate = []; __caps.rumble = []")
                check(await ev("Kepesseg.haptic('boom')") is False, "switched off: nothing vibrates")
                c = await log()
                check(c["vibrate"] == [] and c["rumble"] == [], f"switched off: neither output is used: {c}")
                check(await ev("localStorage.getItem('kepesseg:rezges')") == "0", "the switch is saved")
                check(await p.locator(".hap-btn").get_attribute("aria-pressed") == "false", "the button shows off")
                await ev("localStorage.setItem('kepesseg:rezges', '1')")
                # Wake Lock: held while playing, given back when hidden, asked again when visible, released at the end
                check(await ev("Kepesseg.wakeLockHeld()"), "Wake Lock is held while the game runs")
                await ev("__visible(false)")
                check(not await ev("Kepesseg.wakeLockHeld()"), "a hidden tab loses the lock")
                await ev("__visible(true)")
                await p.wait_for_timeout(50)
                check(await ev("Kepesseg.wakeLockHeld()") and (await log())["wlRequest"] == 2, "visible again: asked again")
                await ev("Kepesseg.wakeLock(false)")
                await p.wait_for_timeout(50)
                c = await log()
                check(not await ev("Kepesseg.wakeLockHeld()") and c["wlRelease"] == 2, f"the menu releases the lock: {c}")
                await ev("__visible(false); __visible(true)")
                await p.wait_for_timeout(50)
                check((await log())["wlRequest"] == 2, "after the game no lock is asked for")
                # quality: slow frames step down, fast frames step back up slowly, a forced level wins
                await ev("window.__qt = 1000")
                check(await ev(FEED, [16, 3000]) == 2, "smooth frames keep full quality")
                check(await ev(FEED, [40, 1500]) == 2, "a short slow spell (1.5 s) changes nothing")
                slow = await ev(FEED, [40, 3000])
                check(slow == 1, f"slow frames (25 fps) for a few seconds lower the quality one step: {slow}")
                check(await ev(FEED, [40, 2000]) == 1, "no second step down within the cooldown")
                check(await ev(FEED, [40, 4000]) == 0, "still slow after the cooldown: one more step")
                check(await ev(FEED, [16, 8000]) == 0, "a short good spell does not raise it (no flicker)")
                check(await ev(FEED, [16, 12000]) == 1, "a long good spell raises it one step")
                check(await ev(FEED, [5000, 20000]) == 1, "a long pause is not measured")
                await ev("__pressure([{state: 'critical'}])")
                check(await ev(FEED, [16, 7000]) == 0, "high CPU pressure lowers it even at good frame rates")
                check(await ev("Kepesseg.setQuality(2), Kepesseg.quality()") == 2, "a forced level wins")
        except Fail as e:
            return [f"{mode}{' reduced' if reduced else ''}: {e}"] + r.errors
        return [f"{mode}: {e}" for e in r.errors + r.external]


async def test_capabilities(browser, base):
    problems = []
    for mode, reduced in [("ok", False), ("ok", True), ("missing", False), ("reject", False), ("throw", False)]:
        problems += await caps_case(browser, base, mode, reduced)
    return problems



# ---------------------------------------------------------------- compatibility (issue #53)

# name, width, height, touch screen
DEVICES = [("phone upright", 390, 780, True), ("phone on its side", 780, 390, True),
           ("640×480 handheld (Anbernic-like)", 640, 480, True), ("720×720 square handheld", 720, 720, True),
           ("desktop", 1280, 800, False)]
DEVICE_GAMES = ["kardvihar", "horda", "flipper", "tankorseg", "mahjong", "pasziansz"]
DEVICE_CHECK = """() => {
  const vw = innerWidth, vh = innerHeight, out = [];
  if (document.documentElement.scrollWidth > vw + 1) out.push('sideways scrolling');
  for (const b of document.querySelectorAll('.top-bar a, .top-bar button')) {
    const r = b.getBoundingClientRect();
    if (r.width && getComputedStyle(b).display !== 'none' && (r.left < -1 || r.right > vw + 1 || r.top < -1 || r.bottom > vh + 1))
      out.push('top bar button off screen: ' + (b.getAttribute('aria-label') || b.textContent).trim());
  }
  const h = document.querySelector('.rotate-hint'), meta = document.querySelector('meta[name="games:orientation"]');
  return {problems: out, hint: !!h && !h.hidden, portrait: !!meta && meta.content === 'portrait',
          type: screen.orientation ? screen.orientation.type : ''};
}"""


async def test_devices(browser, base):
    problems = []
    for game in DEVICE_GAMES:
        for name, w, h, touch in DEVICES:
            ctx = await browser.new_context(viewport={"width": w, "height": h}, screen={"width": w, "height": h},
                                            has_touch=touch, is_mobile=touch)
            await ctx.add_init_script(CAPS_MOCK + "('ok')")
            page, errors = await ctx.new_page(), []
            page.on("pageerror", lambda e: errors.append(f"JS error: {e}"))
            try:
                await page.goto(f"{base}/{game}/index.html", wait_until="load", timeout=20000)
                await page.wait_for_timeout(300)
                r = await page.evaluate(DEVICE_CHECK)
                bad = list(r["problems"])
                want_hint = r["portrait"] and touch and w > h and h <= 500
                if r["hint"] != want_hint:
                    bad.append(f"turn-the-phone hint {'shows' if r['hint'] else 'missing'} (portrait game: {r['portrait']})")
                await page.evaluate("__fs(true); __fs(false)")       # into fullscreen and out again
                lock = await page.evaluate("__caps.lock")
                want = ["portrait"] if r["portrait"] and r["type"].startswith("portrait") else []
                if lock != want:
                    bad.append(f"orientation lock {lock}, expected {want} (screen: {r['type']})")
                problems += [f"{game} on {name}: {x}" for x in bad + errors]
            except Exception as e:
                problems.append(f"{game} on {name}: {type(e).__name__}: {str(e).splitlines()[0]}")
            await ctx.close()
    return problems


async def test_offline(browser):
    """Builds the published site, lets the offline cache fill, then plays a game with the network off."""
    import subprocess
    out = subprocess.run([sys.executable, str(ROOT / "tools" / "build_site.py"), "--out", "_site"],
                         cwd=ROOT, capture_output=True, text=True)
    if out.returncode:
        return ["building _site failed: " + (out.stdout + out.stderr).strip().splitlines()[-1]]
    httpd, base = start_server(ROOT / "_site")
    ctx = await browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True, is_mobile=True)
    page, problems = await ctx.new_page(), []
    page.on("pageerror", lambda e: problems.append(f"JS error: {e}"))
    try:
        await page.goto(f"{base}/index.html", wait_until="load")
        await page.wait_for_function("""async () => { for (const k of await caches.keys()) {
            const c = await caches.open(k); if (await c.match('kardvihar/index.html') && await c.match('mahjong/index.html')) return true; }
            return false; }""", timeout=60000, polling=500)
        await page.evaluate("navigator.serviceWorker.ready.then(r => new Promise(ok => { const w = r.active;"
                            " if (w.state === 'activated') ok(); else w.addEventListener('statechange', () => w.state === 'activated' && ok()); }))")
        await ctx.set_offline(True)
        await page.goto(f"{base}/kardvihar/index.html", wait_until="load")
        await page.locator('#card button[data-act="new"]').click()
        await page.wait_for_timeout(800)
        ok = await page.evaluate("typeof Kepesseg === 'object' && (Kepesseg.haptic('hit'), Kepesseg.wakeLock(false), true)")
        check(ok, "offline: the game runs and the capability module answers")
        await page.goto(f"{base}/mahjong/index.html", wait_until="load")
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(300)
        check(await page.locator("#ov").is_visible(), "offline: Mahjong opens with its menu")
    except Fail as e:
        problems.append(str(e))
    except Exception as e:
        problems.append(f"{type(e).__name__}: {str(e).splitlines()[0]}")
    await ctx.close()
    httpd.shutdown()
    return problems


# ---------------------------------------------------------------- generators

GEN_CHECK = r"""
({n, runs}) => {
  const generate = window.__generate;
  function validate(reg, sol) {
    if (reg.length !== n*n || !reg.every(g => Number.isInteger(g) && g >= 0 && g < n)) return 'bad region map';
    for (let k = 0; k < n; k++) {
      const cells = reg.flatMap((g, i) => g === k ? [i] : []);
      if (!cells.length) return `region ${k} is empty`;
      const seen = new Set([cells[0]]), st = [cells[0]];
      while (st.length) { const i = st.pop(), r = Math.floor(i/n), c = i % n;
        for (const [dr, dc] of [[1,0],[-1,0],[0,1],[0,-1]]) { const rr = r+dr, cc = c+dc, j = rr*n+cc;
          if (rr>=0 && rr<n && cc>=0 && cc<n && reg[j]===k && !seen.has(j)) { seen.add(j); st.push(j); } } }
      if (seen.size !== cells.length) return `region ${k} is not one piece`;
    }
    if (new Set(sol).size !== n) return 'two in one column';
    if (new Set(sol.map((c, r) => reg[r*n+c])).size !== n) return 'two in one region';
    for (let r = 1; r < n; r++) if (Math.abs(sol[r]-sol[r-1]) <= 1) return 'two touching';
    let count = 0; const cols = Array(n).fill(false), regs = Array(n).fill(false);
    (function place(r, prev) { if (count >= 2) return; if (r === n) { count++; return; }
      for (let c = 0; c < n; c++) { const g = reg[r*n+c]; if (cols[c] || regs[g] || (r && Math.abs(c-prev) <= 1)) continue;
        cols[c] = regs[g] = true; place(r+1, c); cols[c] = regs[g] = false; } })(0, -9);
    return count === 1 ? null : `${count} solutions`;
  }
  let total = 0, slowest = 0;
  for (let i = 0; i < runs; i++) {
    const t0 = performance.now(), pz = generate(n), ms = performance.now() - t0;
    total += ms; slowest = Math.max(slowest, ms);
    if (!pz) return {error: `run ${i+1}: no level within the time budget`};
    const bad = validate(pz.reg, pz.sol);
    if (bad) return {error: `run ${i+1}: ${bad}`};
  }
  return {avg: total/runs, slowest};
}
"""


async def test_generators(browser, quick):
    runs = {6: 50, 8: 50, 10: 10} if quick else {6: 300, 8: 300, 10: 60}
    problems = []
    page = await browser.new_page()
    for game in ["gyemantbanya", "kincsvadasz"]:
        html = (ROOT / game / "index.html").read_text(encoding="utf-8")
        start = html.find("// ---------- Pálya-generátor ----------")
        if start < 0:
            problems.append(f"{game}: generator section not found")
            continue
        src = html[start:html.find("// ----------", start + 10)]
        budget = int(re.search(r"GEN_BUDGET_MS=(\d+)", src).group(1))
        await page.set_content("<!doctype html><title>gen</title>")
        await page.add_script_tag(content=src + "\nwindow.__generate = generate;")
        for n, k in runs.items():
            res = await page.evaluate(GEN_CHECK, {"n": n, "runs": k})
            if "error" in res:
                problems.append(f"{game} {n}×{n}: {res['error']}")
            elif res["avg"] > budget / 4:
                problems.append(f"{game} {n}×{n}: average {res['avg']:.0f} ms is too close to the {budget} ms budget")
            else:
                print(f"     {game} {n}×{n}: {k} levels OK, average {res['avg']:.1f} ms, slowest {res['slowest']:.0f} ms")
    await page.close()
    return problems


MAZE_CHECK = r"""
({lvl, runs}) => {
  let total = 0, slowest = 0;
  for (let i = 0; i < runs; i++) {
    const seed = (i * 2654435761 + lvl * 97) >>> 0, t0 = performance.now(), m = window.__generate(lvl, seed), ms = performance.now() - t0;
    total += ms; slowest = Math.max(slowest, ms);
    if (!m) return {error: `run ${i+1}: no maze within the time budget`};
    const {w, h, g} = m, open = (x, y) => x >= 0 && y >= 0 && x < w && y < h && !g[y*w+x];
    for (let x = 0; x < w; x++) if (!g[x] || !g[(h-1)*w+x]) return {error: `run ${i+1}: hole in the outer wall`};
    for (let y = 0; y < h; y++) if (!g[y*w] || !g[y*w+w-1]) return {error: `run ${i+1}: hole in the outer wall`};
    const seen = new Set(['1,1']), st = [[1, 1]];
    while (st.length) { const [x, y] = st.pop();
      for (const [dx, dy] of [[1,0],[-1,0],[0,1],[0,-1]]) { const k = (x+dx)+','+(y+dy);
        if (open(x+dx, y+dy) && !seen.has(k)) { seen.add(k); st.push([x+dx, y+dy]); } } }
    const targets = [[m.ex, m.ey], ...m.coins];
    if (!targets.every(([x, y]) => seen.has(x+','+y))) return {error: `run ${i+1}: exit or a coin cannot be reached`};
    if (m.enemies.some(([x, y]) => (x === 1 && y === 1) || !open(x, y))) return {error: `run ${i+1}: a shadow starts in a wall or on the player`};
    const again = window.__generate(lvl, m.seed);
    if (!again || again.seed !== m.seed || again.ex !== m.ex) return {error: `run ${i+1}: a saved maze does not come back the same`};
  }
  return {avg: total/runs, slowest};
}
"""


async def test_maze_generator(browser, quick):
    problems = []
    page = await browser.new_page()
    html = (ROOT / "e-utveszto" / "index.html").read_text(encoding="utf-8")
    start = html.find("// ---------- Pálya-generátor ----------")
    if start < 0:
        return ["e-utveszto: generator section not found"]
    src = html[start:html.find("// ----------", start + 10)]
    budget = int(re.search(r"GEN_BUDGET_MS=(\d+)", src).group(1))
    await page.set_content("<!doctype html><title>gen</title>")
    await page.add_script_tag(content=src + "\nwindow.__generate = generate;")
    for lvl in (1, 3, 6, 9, 20):
        k = 40 if quick else 200
        res = await page.evaluate(MAZE_CHECK, {"lvl": lvl, "runs": k})
        if "error" in res:
            problems.append(f"e-utveszto level {lvl}: {res['error']}")
        elif res["avg"] > budget / 4:
            problems.append(f"e-utveszto level {lvl}: average {res['avg']:.0f} ms is too close to the {budget} ms budget")
        else:
            print(f"     e-utveszto level {lvl}: {k} mazes OK, average {res['avg']:.1f} ms, slowest {res['slowest']:.0f} ms")
    await page.close()
    return problems


# ---------------------------------------------------------------- solitaire deals

DEAL_CHECK = r"""
({vid, runs}) => {
  const E = engine(vid), S = E.S, R = E.R, red = c => S[c] === 1 || S[c] === 2;
  const count = st => [...st.t.flat(), ...st.f.flat(), ...st.s, ...st.w, ...st.c.filter(c => c >= 0)];
  let total = 0, slowest = 0, tries = 0;
  for (let i = 0; i < runs; i++) {
    const seed = (i * 2654435761 + 12345) >>> 0, t0 = performance.now(), g = generate(vid, seed), ms = performance.now() - t0;
    total += ms; slowest = Math.max(slowest, ms);
    if (!g) return {error: `run ${i+1}: no checked deal within the time budget`};
    tries += g.tries;
    let st = E.deal(g.seed), steps = 0;
    const deal = count(st).sort((a, b) => a - b);
    if (deal.length !== E.N || deal.some((c, k) => c !== k)) return {error: `run ${i+1}: the deal is not a full deck`};
    // every step is checked here with the plain rules, not only by the game's own legal()
    const step = m => {
      steps++;
      if (m.k === 'draw') { if (!E.canDraw(st)) throw 'a draw that is not allowed'; st = E.apply(st, m); return; }
      if (!E.legal(st, m)) throw 'an illegal move';
      const cards = E.cardsAt(st, m.src), base = cards[0];
      if (m.src.p === 't' && m.src.j < st.d[m.src.i]) throw 'moved a face-down card';
      if (m.to.p === 't') { const col = st.t[m.to.i], top = col[col.length - 1];
        if (col.length ? R[top] !== R[base] + 1 || (E.type !== 'p' && red(top) === red(base)) : E.type === 'k' && R[base] !== 13) throw 'a wrong card on a column'; }
      if (m.to.p === 'f' && (cards.length !== 1 || S[base] !== m.to.i || st.f[m.to.i].length !== R[base] - 1)) throw 'a wrong card on a foundation';
      st = E.apply(st, m);
      if (count(st).length !== E.N) throw 'a card was lost or doubled';
    };
    const safe = () => { let m; while ((m = E.safeMove(st))) step(m); };
    try {
      safe();
      for (const mm of g.macro) { for (const m of E.expand(mm)) step(m); safe(); }
      for (const m of E.finishMoves(st)) step(m);
    } catch (e) { return {error: `run ${i+1} (seed ${g.seed}), step ${steps}: ${e}`}; }
    if (!E.won(st)) return {error: `run ${i+1} (seed ${g.seed}): the solution does not win`};
  }
  return {avg: total/runs, slowest, tries: tries/runs};
}
"""


async def test_card_deals(browser, quick):
    problems = []
    page = await browser.new_page()
    html = (ROOT / "pasziansz" / "index.html").read_text(encoding="utf-8")
    start = html.find("// ---------- Leosztás-generátor ----------")
    if start < 0:
        return ["pasziansz: generator section not found"]
    src = html[start:html.find("// ----------", start + 10)]
    budget = int(re.search(r"GEN_BUDGET_MS=(\d+)", src).group(1))
    await page.set_content("<!doctype html><title>gen</title>")
    await page.add_script_tag(content=src)
    for vid in ["k1", "k3", "p1", "p2", "fc"]:
        k = 6 if quick else 30
        res = await page.evaluate(DEAL_CHECK, {"vid": vid, "runs": k})
        if "error" in res:
            problems.append(f"pasziansz {vid}: {res['error']}")
        elif res["avg"] > budget / 4:
            problems.append(f"pasziansz {vid}: average {res['avg']:.0f} ms is too close to the {budget} ms budget")
        else:
            print(f"     pasziansz {vid}: {k} deals won by the solver, average {res['avg']:.0f} ms, slowest {res['slowest']:.0f} ms, "
                  f"{res['tries']:.1f} deals tried each")
    await page.close()
    return problems


MJ_CHECK = r"""
({kind, id, runs}) => {
  let total = 0, slowest = 0, tries = 0;
  for (let k = 0; k < runs; k++) {
    const t0 = performance.now(), seed = 1 + k * 7919;
    if (kind === 's') {
      const d = dealSolitaire(id, k % 2, seed), ms = performance.now() - t0;
      total += ms; slowest = Math.max(slowest, ms); tries += d.tries;
      if (!d.ver) return {error: `deal ${k+1}: no checked deal within the time budget`};
      const on = new Uint8Array(d.P.length).fill(1);
      for (const [a, b] of d.order) {
        if (!on[a] || !on[b] || !isFree(d.T, on, a) || !isFree(d.T, on, b) || !same(d.f[a], d.f[b])) return {error: `deal ${k+1}: the solution breaks`};
        on[a] = on[b] = 0;
        if (k === 0 && on.some(v => v) && on.reduce((s, v) => s + v, 0) === Math.floor(d.P.length / 2)) {
          const r = reshuffle(d.T, on, d.f, seed + 1), on2 = on.slice();
          if (!r.ver) return {error: 'a shuffle half way gave no checked deal'};
          for (const [x, y] of r.order) { if (!isFree(d.T, on2, x) || !isFree(d.T, on2, y) || !same(r.f[x], r.f[y])) return {error: 'the shuffled deal breaks'}; on2[x] = on2[y] = 0; }
        }
      }
      if (on.some(v => v)) return {error: `deal ${k+1}: tiles left`};
    } else {
      const d = dealConnect(id, seed), ms = performance.now() - t0;
      total += ms; slowest = Math.max(slowest, ms); tries += d.tries;
      if (!d.ver) return {error: `board ${k+1}: no checked board within the time budget`};
      const {W, H} = CONNECT[id], g = d.g.slice();
      let left = g.length;
      while (left) { const p = connPairs(g, W, H); if (!p.length) break; const [a, b] = p[0]; g[a] = g[b] = -1; left -= 2; }
      if (left && !connSolvable(d.g, W, H, mkRng(seed), 30)) return {error: `board ${k+1}: could not be cleared`};
    }
  }
  return {avg: total / runs, slowest, tries: tries / runs};
}
"""


async def test_mahjong_deals(browser, quick):
    problems = []
    page = await browser.new_page()
    html = (ROOT / "mahjong" / "index.html").read_text(encoding="utf-8")
    start = html.find("// ---------- Pályagenerátor ----------")
    if start < 0:
        return ["mahjong: generator section not found"]
    src = html[start:html.find("// ----------", start + 10)]
    budget = int(re.search(r"GEN_BUDGET_MS=(\d+)", src).group(1))
    await page.set_content("<!doctype html><title>gen</title>")
    await page.add_script_tag(content=src + "\nwindow.__mj = 1;")
    jobs = [("s", lid) for lid in ["kicsi", "piramis", "kereszt", "var", "teknos"]] + [("k", lv) for lv in ["e", "m", "h"]]
    for kind, lid in jobs:
        k = 8 if quick else 60
        res = await page.evaluate(MJ_CHECK, {"kind": kind, "id": lid, "runs": k})
        if "error" in res:
            problems.append(f"mahjong {lid}: {res['error']}")
        elif res["avg"] > budget / 4:
            problems.append(f"mahjong {lid}: average {res['avg']:.0f} ms is too close to the {budget} ms budget")
        else:
            print(f"     mahjong {lid}: {k} boards checked, average {res['avg']:.0f} ms, slowest {res['slowest']:.0f} ms, "
                  f"{res['tries']:.1f} tried each")
    await page.close()
    return problems


# ---------------------------------------------------------------- Sokoban levels

SOKO_MAX_STATES = 400_000
SOKO_MAX_SECONDS = 20


def solve_sokoban(rows):
    """Push-level breadth-first search. Returns the number of pushes of a shortest solution,
    None when the level has no solution, or 'limit' when the state or time limit is reached."""
    walls, goals, boxes, player = set(), set(), set(), None
    for y, row in enumerate(rows):
        for x, ch in enumerate(row):
            if ch == "#":
                walls.add((x, y))
            if ch in ".*+":
                goals.add((x, y))
            if ch in "$*":
                boxes.add((x, y))
            if ch in "@+":
                player = (x, y)
    if player is None or not boxes or len(boxes) != len(goals):
        return None
    dirs = [(1, 0), (-1, 0), (0, 1), (0, -1)]
    # Live squares: a box can only reach a goal from squares it can be pulled to from a goal.
    live, todo = set(goals), list(goals)
    while todo:
        x, y = todo.pop()
        for dx, dy in dirs:
            b, p = (x + dx, y + dy), (x + 2 * dx, y + 2 * dy)
            if b not in walls and p not in walls and b not in live:
                live.add(b)
                todo.append(b)

    def reach(start, bx):
        seen, st = {start}, [start]
        while st:
            x, y = st.pop()
            for dx, dy in dirs:
                n = (x + dx, y + dy)
                if n not in walls and n not in bx and n not in seen:
                    seen.add(n)
                    st.append(n)
        return seen

    def frozen_square(bx):
        # four boxes/walls in a 2×2 block with a box off its goal can never move again
        for (x, y) in bx:
            sq = [(x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)]
            if all(c in walls or c in bx for c in sq) and any(c in bx and c not in goals for c in sq):
                return True
        return False

    start_boxes = frozenset(boxes)
    r0 = reach(player, start_boxes)
    seen = {(min(r0), start_boxes)}
    frontier, pushes, t0 = [(r0, start_boxes)], 0, time.time()
    while frontier:
        if start_boxes and all(b in goals for b in frontier[0][1]):
            return pushes
        nxt = []
        for region, bx in frontier:
            if bx <= goals:
                return pushes
            for (x, y) in bx:
                for dx, dy in dirs:
                    to = (x + dx, y + dy)
                    if (x - dx, y - dy) not in region or to in walls or to in bx or to not in live:
                        continue
                    nb = (bx - {(x, y)}) | {to}
                    if frozen_square(nb):
                        continue
                    nr = reach((x, y), nb)
                    key = (min(nr), nb)
                    if key in seen:
                        continue
                    seen.add(key)
                    if nb <= goals:
                        return pushes + 1
                    nxt.append((nr, nb))
            if len(seen) > SOKO_MAX_STATES or time.time() - t0 > SOKO_MAX_SECONDS:
                return "limit"
        frontier, pushes = nxt, pushes + 1
    return None


ARROW_CHECK = r"""
({from, to}) => {
  let total = 0, slowest = 0;
  for (let lvl = from; lvl <= to; lvl++) {
    const t0 = performance.now(), p = generate(lvl), ms = performance.now() - t0;
    total += ms; slowest = Math.max(slowest, ms);
    if (!p || !p.arrows.length) return {error: `level ${lvl}: no arrows`};
    const seen = new Set();
    for (const a of p.arrows) {
      if (a.cells.length < 2) return {error: `level ${lvl}: an arrow shorter than 2`};
      for (let i = 0; i < a.cells.length; i++) {
        const [x, y] = a.cells[i], k = x + ',' + y;
        if (!(x >= 0 && y >= 0 && x < p.w && y < p.h) || seen.has(k)) return {error: `level ${lvl}: arrows overlap or leave the board`};
        seen.add(k);
        if (i && Math.abs(x - a.cells[i-1][0]) + Math.abs(y - a.cells[i-1][1]) !== 1) return {error: `level ${lvl}: a broken arrow`};
      }
    }
    // own copy of the rule: an arrow leaves when every cell ahead of its head is empty; greedy removal decides
    const occ = new Map(); p.arrows.forEach(a => a.cells.forEach(c => occ.set(c.join(), a.id)));
    const left = new Set(p.arrows.map(a => a.id)); let moved = true;
    while (moved) { moved = false;
      for (const id of [...left]) { const a = p.arrows[id], n = a.cells.length, [hx, hy] = a.cells[n-1];
        const dx = hx - a.cells[n-2][0], dy = hy - a.cells[n-2][1]; let x = hx + dx, y = hy + dy, free = true;
        while (x >= 0 && y >= 0 && x < p.w && y < p.h) { if (occ.has(x + ',' + y)) { free = false; break; } x += dx; y += dy; }
        if (free) { left.delete(id); a.cells.forEach(c => occ.delete(c.join())); moved = true; } } }
    if (left.size) return {error: `level ${lvl}: cannot be cleared (${left.size} arrows stuck)`};
    if (JSON.stringify(generate(lvl).arrows.map(a => a.cells)) !== JSON.stringify(generate(lvl).arrows.map(a => a.cells)))
      return {error: `level ${lvl}: not the same level twice`};
  }
  return {avg: total / (to - from + 1), slowest};
}
"""


async def test_arrow_levels(browser, quick):
    html = (ROOT / "nyilak" / "index.html").read_text(encoding="utf-8")
    start = html.find("// ---------- Pálya-generátor ----------")
    if start < 0:
        return ["nyilak: generator section not found"]
    src = html[start:html.find("// ---------- vége: generátor ----------", start)]
    page = await browser.new_page()
    await page.set_content("<!doctype html><title>gen</title>")
    await page.add_script_tag(content=src + "\nwindow.generate = generate;")
    res = await page.evaluate(ARROW_CHECK, {"from": 1, "to": 100 if quick else 600})
    await page.close()
    if "error" in res:
        return [f"nyilak: {res['error']}"]
    if res["slowest"] > 200:
        return [f"nyilak: the slowest level took {res['slowest']:.0f} ms"]
    print(f"     nyilak: levels OK, average {res['avg']:.1f} ms, slowest {res['slowest']:.0f} ms")
    return []


def test_sokoban_levels(quick):
    html = (ROOT / "dobozmester" / "index.html").read_text(encoding="utf-8")
    m = re.search(r"const LEVELS=(\[.*?\n\]);", html, re.S)
    if not m:
        return ["dobozmester: LEVELS not found"]
    levels = json.loads(m.group(1))
    problems = []
    chosen = levels[:10] if quick else levels
    t0 = time.time()
    for i, rows in enumerate(chosen):
        res = solve_sokoban(rows)
        if res is None:
            problems.append(f"dobozmester level {i + 1}: no solution")
        elif res == "limit":
            problems.append(f"dobozmester level {i + 1}: the solver hit its limit "
                            f"({SOKO_MAX_STATES} states or {SOKO_MAX_SECONDS} s), solvability not proven")
    print(f"     dobozmester: {len(chosen)} of {len(levels)} levels checked in {time.time() - t0:.1f} s")
    return problems


# ---------------------------------------------------------------- main

# ---------------------------------------------------------------- speed on a slow phone

PERF_RATE = 4        # the processor is slowed down this many times (DevTools: Emulation.setCPUThrottlingRate)
PERF_SECONDS = 10
PERF_MIN_FPS = 30    # below this the result is a warning, not a failure: the CI machine's speed varies too

# A second requestAnimationFrame loop next to the game's own: it only writes down how far apart the frames are.
FRAME_METER = """(() => { const m = window.__meter = {d: []}; let last = 0;
  const tick = t => { if (m.stop) return; if (last) m.d.push(t - last); last = t; requestAnimationFrame(tick); };
  requestAnimationFrame(tick); })()"""


async def perf_blade(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate("__kardvihar.startWave(9)")          # a late wave: many enemies at once


async def perf_horde(page):
    await page.locator("#go").click()


async def perf_island(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate("__szigetrepulo.setView(1)")         # the chase view: the 3D landscape


async def perf_pinball(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.locator('#card button[data-act="go"]').click()
    await hold(page, "Space", 600)


async def perf_rocks(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate("__kozapor.startWave(8)")            # the most rocks a wave can have



async def perf_sunwind3d(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate("(() => { const N = __napszel3d, G = N.G; G.s = N.feats(1).lakes[0].s - 60; })()")   # lake, sunflowers, fence

async def perf_sunwind(page):
    await page.locator('#card button[data-act="new"]').click()
    await page.evaluate("(() => { const N = __napszel, G = N.G; G.stage = 3; N.stageClear(); })()")   # stage 4: sea, most riders and tractors

# game, name, start, what keeps the round going for the whole measurement (run every half second), keys pressed
PERF_GAMES = [
    ("kardvihar", "Blade Storm", perf_blade, "__kardvihar.G.pl.inv = 99", ["ArrowRight", "ArrowLeft"]),
    ("horda", "Horde", perf_horde, "", ["ArrowLeft", "ArrowRight"]),
    ("szigetrepulo", "Island Flyer", perf_island,
     "(() => { const G = __szigetrepulo.G; G.inv = 99; G.fuel = 80; if (G.alt < 80) G.alt = 140; })()", ["ArrowLeft"]),
    ("flipper", "Pinball", perf_pinball, "__flipper.G.balls = 3", ["Space"]),
    ("kozapor", "Rock Storm", perf_rocks, "__kozapor.G.ship.inv = 99", ["Space", "ArrowLeft"]),
    ("napszel-3d", "Sunwind 3D", perf_sunwind3d, "(() => { const G = __napszel3d.G; G.inv = 99; G.time = 99; G.hearts = 3; })()", ["ArrowUp", "ArrowLeft"]),
    ("napszel", "Sunwind", perf_sunwind, "(() => { const G = __napszel.G; G.inv = 99; G.time = 99; G.hearts = 3; })()", ["ArrowUp", "ArrowLeft"]),
]


async def perf_case(browser, base, game, start, keep, keys):
    """One game at phone size (pixel ratio 2) on a 4x slower processor; returns (measurement, problems)."""
    async with Run(browser, base, mobile=True, scale=2) as r:
        page = r.page
        await r.goto(f"{game}/index.html")
        await start(page)
        cdp = await r.ctx.new_cdp_session(page)
        await cdp.send("Emulation.setCPUThrottlingRate", {"rate": PERF_RATE})
        await page.wait_for_timeout(1000)                      # settle in before measuring
        await page.evaluate(FRAME_METER)
        t0 = time.time()
        while time.time() - t0 < PERF_SECONDS:
            if keep:
                await page.evaluate(keep)
            for k in keys:
                await hold(page, k, 150)
            await page.wait_for_timeout(200)
        d = await page.evaluate("(() => { __meter.stop = true; return __meter.d; })()")
        info = await page.evaluate("""({q: window.Kepesseg ? Kepesseg.quality() : null,
            low: window.__szigetrepulo ? __szigetrepulo.lowRes : null})""")
        await cdp.send("Emulation.setCPUThrottlingRate", {"rate": 1})
        if len(d) < 10:
            return None, [f"only {len(d)} frames in {PERF_SECONDS} s: the game stopped drawing"] + r.errors
        d.sort()
        res = {"fps": 1000 * len(d) / sum(d), "avg": sum(d) / len(d), "p95": d[int(len(d) * .95)], "worst": d[-1],
               "half": 1000 * len(d[len(d) // 2:]) / sum(d[len(d) // 2:])}
        res.update(info)
        return res, r.errors


async def test_perf(browser, base, games):
    """Run one at a time: games measured side by side would slow each other down."""
    problems, slow = [], []
    print(f"   {PERF_RATE}x slower processor, 390x780 at pixel ratio 2, {PERF_SECONDS} s of play each")
    for game, name, start, keep, keys in PERF_GAMES:
        if games and game not in games:
            continue
        try:
            res, errs = await perf_case(browser, base, game, start, keep, keys)
        except Exception as e:
            res, errs = None, [f"{type(e).__name__}: {str(e).splitlines()[0]}"]
        problems += [f"{game}: {e}" for e in errs]
        if not res:
            continue
        extra = ("" if res["q"] is None else f", decoration level {res['q']}") + \
                ("" if res["low"] is None else f", lower resolution step {res['low']}")
        line = (f"{name:13} {res['fps']:5.1f} fps   average {res['avg']:5.1f} ms   95% under {res['p95']:5.1f} ms"
                f"   worst {res['worst']:6.1f} ms{extra}")
        bad = res["fps"] < PERF_MIN_FPS
        print(("   WARN " if bad else "   ok   ") + line, flush=True)
        if bad:
            slow.append(f"{name}: {res['fps']:.0f} fps")
    if slow and "GITHUB_ACTIONS" in os.environ:
        print(f"::warning title=Slow on a weak phone::below {PERF_MIN_FPS} fps at {PERF_RATE}x CPU slowdown: "
              + ", ".join(slow))
    return problems


async def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    quick = "--quick" in sys.argv
    only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else None
    if only:
        args = [a for a in args if a != only]
    games = list_games()
    chosen = [g for g in games if not args or g in args]
    httpd, base = start_server()
    failed = 0
    t0 = time.time()

    def report(name, problems):
        nonlocal failed
        failed += bool(problems)
        print(("OK   " if not problems else "FAIL ") + name + "".join(f"\n       {p}" for p in problems), flush=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        sem = asyncio.Semaphore(PARALLEL)

        async def limited(name, coro):
            async with sem:
                try:
                    report(name, await coro)
                except Exception as e:
                    report(name, [f"{type(e).__name__}: {str(e).splitlines()[0]}"])

        if only in (None, "games"):
            print("== every game: desktop, phone, broken saves")
            await asyncio.gather(*(limited(g, test_game(browser, base, g)) for g in chosen))
            if not args:
                report("start page", await test_start_page(browser, base, games))
        if only in (None, "scenarios"):
            print("== scenarios")
            await asyncio.gather(*(limited(name, run_scenario(browser, base, g, fn, seed))
                                   for g, name, fn, seed in SCENARIOS if not args or g in args))
        if only in (None, "capabilities") and not args:
            print("== browser capabilities (tools/shared/kepesseg.js)")
            report("capabilities", await test_capabilities(browser, base))
        if only in (None, "compat") and not args:
            print("== compatibility: phone, handheld and desktop screens; offline")
            report("screens", await test_devices(browser, base))
            report("offline", await test_offline(browser))
        if only in (None, "perf") and (not args or {g for g, *_ in PERF_GAMES} & set(args)):
            print("== speed on a slow phone (warning only)")
            report("speed", await test_perf(browser, base, args))
        if only in (None, "generators") and (not args or {"gyemantbanya", "kincsvadasz"} & set(args)):
            print("== level generators")
            report("generators", await test_generators(browser, quick))
        if only in (None, "generators") and (not args or "e-utveszto" in args):
            print("== maze generator")
            report("maze generator", await test_maze_generator(browser, quick))
        if only in (None, "generators") and (not args or "pasziansz" in args):
            print("== solitaire deals (solver)")
            report("solitaire deals", await test_card_deals(browser, quick))
        if only in (None, "generators") and (not args or "mahjong" in args):
            print("== Mahjong boards (every one can be cleared)")
            report("mahjong boards", await test_mahjong_deals(browser, quick))
        if only in (None, "generators") and (not args or "nyilak" in args):
            print("== arrow levels (every one can be cleared)")
            report("arrow levels", await test_arrow_levels(browser, quick))
        if only in (None, "generators") and (not args or "dobozmester" in args):
            print("== Sokoban levels (solver)")
            report("sokoban levels", test_sokoban_levels(quick))
        await browser.close()
    httpd.shutdown()
    print(f"\n{failed} failed ({time.time() - t0:.0f} s).")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    asyncio.run(main())
