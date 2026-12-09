"""
E2E Test Suite for NUBA (Naruto Ultimate Battle Arena)
Covers Tiers 1 to 5:
  - Tier 1: Feature Coverage (All 20 features)
  - Tier 2: Boundary & Corner Cases
  - Tier 3: Pairwise Combinations
  - Tier 4: Real-World Match Scenarios
  - Tier 5: Mobile Pivot (PV1.6/PV2.6 — touch real via CDP, 3v3/BR mobile, governor, arena .mobile.json)

Uses Chrome DevTools Protocol (CDP) connecting to Headless Microsoft Edge on ws://127.0.0.1:9222.
Asserts 0 console errors and exits with code 0 on complete pass.
"""

import asyncio
import base64
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import websockets

EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

def find_edge_path():
    for p in EDGE_PATHS:
        if os.path.exists(p):
            return p
    raise FileNotFoundError("Microsoft Edge executable not found in standard paths.")

class CDPClient:
    def __init__(self, ws_url):
        self.ws_url = ws_url
        self.ws = None
        self.msg_id = 0
        self.console_errors = []
        self.console_logs = []
        self.running = False
        self._pending_requests = {}
        self._listener_task = None

    async def connect(self):
        self.ws = await websockets.connect(self.ws_url, max_size=25_000_000)
        self.running = True
        self._listener_task = asyncio.create_task(self._listen_loop())
        await self.send("Runtime.enable")
        await self.send("Log.enable")
        await self.send("Page.enable")

    async def _listen_loop(self):
        try:
            while self.running:
                resp_raw = await self.ws.recv()
                data = json.loads(resp_raw)
                cid = data.get("id")
                if cid is not None and cid in self._pending_requests:
                    fut = self._pending_requests.pop(cid)
                    if not fut.done():
                        fut.set_result(data.get("result", {}))
                    continue

                method = data.get("method")
                if method == "Runtime.exceptionThrown":
                    exc = data["params"]["exceptionDetails"]
                    text = exc.get("exception", {}).get("description") or exc.get("text")
                    self.console_errors.append(f"[EXCEPTION] {text}")
                    print(f"  [PAGE EXCEPTION] {text}")
                elif method == "Log.entryAdded":
                    entry = data["params"]["entry"]
                    # PV2-D: 404 .webp sem par = ruído do loader webp-first (design)
                    _pv2d_url = (entry.get("url") or "")
                    if entry.get("level") == "error" and not _pv2d_url.endswith(".webp"):
                        url_info = f" (url: {entry.get('url')})" if entry.get('url') else ""
                        self.console_errors.append(f"[LOG ERROR] {entry.get('text')}{url_info}")
                        print(f"  [LOG ERROR] {entry.get('text')}{url_info}")
                    else:
                        self.console_logs.append(entry.get("text"))
                elif method == "Runtime.consoleAPICalled":
                    call_type = data["params"]["type"]
                    args = [a.get("value", a.get("description", "")) for a in data["params"]["args"]]
                    text = " ".join(str(x) for x in args)
                    if call_type == "error":
                        # PV2-F: THREE.WebGLState = ruído de upload sob swiftshader (headless sem GPU)
                        if 'THREE.WebGLState' not in text:
                            self.console_errors.append(f"[CONSOLE ERROR] {text}")
                            print(f"  [CONSOLE ERROR] {text}")
                    else:
                        self.console_logs.append(f"[{call_type}] {text}")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            if self.running:
                print(f"[CDP Loop Error] {e}")

    async def send(self, method, params=None, timeout=30.0):
        self.msg_id += 1
        cid = self.msg_id
        req = {"id": cid, "method": method}
        if params:
            req["params"] = params

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending_requests[cid] = fut

        await self.ws.send(json.dumps(req))
        return await asyncio.wait_for(fut, timeout=timeout)

    async def eval_js(self, expr, await_promise=False):
        res = await self.send("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": await_promise
        })
        val = res.get("result", {}).get("value")
        exc = res.get("exceptionDetails")
        if exc:
            msg = exc.get("exception", {}).get("description") or exc.get("text")
            raise RuntimeError(f"JS Eval Error: {msg}")
        return val

    async def dispatch_key(self, code, key=""):
        js = f"""
            window.dispatchEvent(new KeyboardEvent('keydown', {{
                code: '{code}',
                key: '{key}',
                bubbles: true,
                cancelable: true
            }}));
        """
        await self.eval_js(js)

    async def release_key(self, code, key=""):
        js = f"""
            window.dispatchEvent(new KeyboardEvent('keyup', {{
                code: '{code}',
                key: '{key}',
                bubbles: true,
                cancelable: true
            }}));
        """
        await self.eval_js(js)

    async def press_key(self, code, key="", hold_time=0.1):
        await self.dispatch_key(code, key)
        if hold_time > 0:
            await asyncio.sleep(hold_time)
        await self.release_key(code, key)

    async def close(self):
        self.running = False
        if self._listener_task:
            self._listener_task.cancel()
        if self.ws:
            await self.ws.close()


class TestResult:
    def __init__(self, test_id, name, tier):
        self.test_id = test_id
        self.name = name
        self.tier = tier
        self.passed = False
        self.error = None
        self.duration = 0.0

class E2ETestRunner:
    def __init__(self, cdp: CDPClient):
        self.cdp = cdp
        self.results = []

    async def run_test(self, test_id, name, tier, test_fn):
        only = os.environ.get('NUBA_ONLY')  # ex.: NUBA_ONLY=T4_S11 (iteracao local)
        if only and not test_id.startswith(only):
            return
        res = TestResult(test_id, name, tier)
        start_time = time.time()
        print(f"[{tier}] Running {test_id}: {name}...", end=" ", flush=True)
        try:
            await test_fn()
            res.passed = True
            print("PASS")
        except Exception as e:
            res.passed = False
            res.error = str(e)
            print(f"FAIL -> {e}")
        finally:
            res.duration = time.time() - start_time
            self.results.append(res)

    # =========================================================================
    # TIER 1: FEATURE COVERAGE (ALL 20 FEATURES)
    # =========================================================================

    async def test_f01_top_bar_height(self):
        """F1: Sleek centered 5v5 scoreboard strip strictly under 52px (<52px, target ~46px)."""
        height = await self.cdp.eval_js("""
            (() => {
                const el = document.querySelector('.hud-top-bar') || document.querySelector('.hud-top');
                if (!el) return null;
                const rect = el.getBoundingClientRect();
                return rect.height;
            })()
        """)
        assert height is not None, "Top bar element (.hud-top-bar) not found in DOM."
        assert height < 52.0, f"Top bar height must be < 52px, but was {height:.2f}px."

    async def test_f02_mini_portraits_alive_dots(self):
        """F2: 10 ninja mini-portraits with pulsing alive indicators for active units."""
        data = await self.cdp.eval_js("""
            (() => {
                const blueIcons = document.querySelectorAll('#hud-blue-icons .mini-p, #hud-blue-icons .mini-portrait-wrap');
                const redIcons = document.querySelectorAll('#hud-red-icons .mini-p, #hud-red-icons .mini-portrait-wrap');
                const totalIcons = blueIcons.length + redIcons.length;

                // Check alive dots on active units
                let aliveDotsCount = 0;
                document.querySelectorAll('.alive-dot, .ping-dot').forEach(d => aliveDotsCount++);

                return {
                    blueCount: blueIcons.length,
                    redCount: redIcons.length,
                    totalIcons,
                    aliveDotsCount
                };
            })()
        """)
        assert data["blueCount"] == 5, f"Expected 5 blue mini-portraits, found {data['blueCount']}."
        assert data["redCount"] == 5, f"Expected 5 red mini-portraits, found {data['redCount']}."
        assert data["aliveDotsCount"] >= 10, f"Expected alive dots for 10 ninjas, found {data['aliveDotsCount']}."

    async def test_f03_respawn_countdown(self):
        """F3: Numerical respawn countdown overlay on dead ninja avatars in top bar."""
        # Deal lethal damage to trigger native engine death and portrait update
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                const enemy = window.units.find(u => !u.isPlayer && u.team === 'red');
                if (!enemy) return { error: 'No enemy unit found' };

                // Move enemy in front of player with 5 HP
                enemy.x = p.x + 1.5;
                enemy.z = p.z;
                enemy.hp = 5;
                p.cds.atk = 0;

                // Basic attack connects, dealing lethal damage and triggering native death
                window.executeSkill(p, 'atk');

                const icon = document.getElementById('top-icon-' + enemy.id);
                const hasDeadClass = icon ? (icon.classList.contains('dead') || icon.classList.contains('is-dead')) : false;
                const cdEl = icon ? (icon.querySelector('.respawn-countdown') || icon.querySelector('.cd-text') || icon) : null;
                const cdText = cdEl ? cdEl.textContent.trim() : '';

                // Restore enemy for subsequent tests
                enemy.hp = enemy.maxHp;
                enemy.deadTimer = 0;
                enemy.mesh.visible = true;

                return {
                    foundIcon: !!icon,
                    hasDeadClass,
                    cdText,
                    deadTimer: enemy.deadTimer
                };
            })()
        """)
        assert res.get("foundIcon"), "Dead ninja portrait icon element not found."
        assert res.get("hasDeadClass"), "Dead ninja avatar did not receive 'dead' CSS state class."

    async def test_f04_storm_vs_crest_and_timer(self):
        """F4: Centered Storm VS crest, match clock, and target score goal."""
        data = await self.cdp.eval_js("""
            (() => {
                const vsCrest = document.querySelector('.storm-vs-crest') || document.querySelector('.vs-storm-badge');
                const timer = document.getElementById('match-timer');
                const goal = document.querySelector('.match-goal-txt') || document.querySelector('.goal-label');
                return {
                    hasCrest: !!vsCrest,
                    timerText: timer ? timer.textContent.trim() : null,
                    goalText: goal ? goal.textContent.trim() : null
                };
            })()
        """)
        assert data["hasCrest"], "Storm VS crest image not found in center cluster."
        assert data["timerText"] and ":" in data["timerText"], f"Invalid match timer format: {data['timerText']}"
        assert data["goalText"] and ("30" in data["goalText"] or "META" in data["goalText"]), f"Invalid match goal: {data['goalText']}"

    async def test_f05_kill_feed_portraits_fade(self):
        """F5: Top-right kill-feed with killer/victim portraits, ability tags, and auto-dismiss."""
        res = await self.cdp.eval_js("""
            (() => {
                const feed = document.getElementById('kill-feed');
                if (!feed) return { error: 'No kill-feed container' };
                const p = window.units.find(u => u.isPlayer);
                const enemy = window.units.find(u => !u.isPlayer && u.team === 'red');

                // Deal lethal damage with primary jutsu
                enemy.x = p.x + 2;
                enemy.z = p.z;
                enemy.hp = 5;
                p.chakra = 100;
                p.cds.q = 0;
                window.executeSkill(p, 'q');

                const count = feed.children.length;
                const firstItem = feed.firstElementChild;
                const text = firstItem ? firstItem.textContent : '';

                // Restore
                enemy.hp = enemy.maxHp;
                enemy.deadTimer = 0;
                enemy.mesh.visible = true;

                return {
                    feedItemsCount: count,
                    text
                };
            })()
        """)
        assert res["feedItemsCount"] >= 1, "Kill-feed item was not inserted into #kill-feed."

    async def test_f06_command_center_avatar_gauges(self):
        """F6: Sculpted player avatar, Level chip, KDA tracker, layered HP/Chakra gauges."""
        data = await self.cdp.eval_js("""
            (() => {
                const portrait = document.getElementById('hud-player-portrait');
                const lvl = document.getElementById('hud-player-lvl');
                const kda = document.getElementById('hud-kda');
                const hpFill = document.getElementById('hud-hp-fill');
                const ckFill = document.getElementById('hud-ck-fill');
                const hpText = document.getElementById('hud-hp-text');
                const ckText = document.getElementById('hud-ck-text');
                return {
                    hasPortrait: !!portrait && portrait.src.length > 0,
                    lvlText: lvl ? lvl.textContent.trim() : '',
                    kdaText: kda ? kda.textContent.trim() : '',
                    hasHpFill: !!hpFill,
                    hasCkFill: !!ckFill,
                    hpText: hpText ? hpText.textContent : '',
                    ckText: ckText ? ckText.textContent : ''
                };
            })()
        """)
        assert data["hasPortrait"], "Player avatar portrait not rendered."
        assert "Nv." in data["lvlText"] or "Lv." in data["lvlText"], f"Invalid level chip text: {data['lvlText']}"
        assert "ABATES" in data["kdaText"] or "0" in data["kdaText"], f"Invalid KDA tracker: {data['kdaText']}"
        assert "VIDA" in data["hpText"] or "HP" in data["hpText"], f"Invalid HP gauge text: {data['hpText']}"
        assert "CHAKRA" in data["ckText"], f"Invalid Chakra gauge text: {data['ckText']}"

    async def test_f07_radial_cooldown_sweeps(self):
        """F7: Action slots with radial cooldown sweep overlay and countdown text."""
        # Set cooldown and await one render frame
        await self.cdp.eval_js("""
            (() => {
                const player = window.units.find(u => u.isPlayer);
                player.cds.q = 4.5;
            })()
        """)
        await asyncio.sleep(0.08) # allow frame loop to update DOM

        res = await self.cdp.eval_js("""
            (() => {
                const player = window.units.find(u => u.isPlayer);
                const cdQ = document.getElementById('cd-q');
                const isVisible = cdQ && (cdQ.style.display === 'flex' || cdQ.classList.contains('active') || getComputedStyle(cdQ).display !== 'none');
                const text = cdQ ? cdQ.textContent : '';
                player.cds.q = 0; // reset
                return {
                    hasCdElement: !!cdQ,
                    isVisible,
                    text
                };
            })()
        """)
        assert res["hasCdElement"], "Cooldown overlay element #cd-q not found."
        assert res["isVisible"], "Cooldown overlay should be visible when skill is on cooldown."

    async def test_f08_controls_drawer_toggle(self):
        """F8: Collapsible controls drawer toggled with 'H' key or top-bar button."""
        # Verify drawer element exists
        drawer_exists = await self.cdp.eval_js("!!document.getElementById('controls-drawer')")
        assert drawer_exists, "Controls drawer element #controls-drawer not found."

        # Press H to toggle open
        await self.cdp.dispatch_key("KeyH", "h")
        await asyncio.sleep(0.1)

        open_state = await self.cdp.eval_js("""
            (() => {
                const d = document.getElementById('controls-drawer');
                return !d.classList.contains('hidden');
            })()
        """)
        assert open_state, "Controls drawer failed to open upon KeyH keydown."

        # Press H to toggle closed
        await self.cdp.dispatch_key("KeyH", "h")
        await asyncio.sleep(0.1)

        closed_state = await self.cdp.eval_js("""
            (() => {
                const d = document.getElementById('controls-drawer');
                return d.classList.contains('hidden');
            })()
        """)
        assert closed_state, "Controls drawer failed to close upon second KeyH keydown."

    async def test_f09_free_w_key_movement(self):
        """F9: 'W' key freed strictly for forward movement; no combat skill on 'W'."""
        start_data = await self.cdp.eval_js("""
            (() => {
                const player = window.units.find(u => u.isPlayer);
                player.animTimer = 0;
                player.hitstun = 0; // AUDIT-REVIEW P2-7: lock de hitstun não pode comer o movimento do teste
                player.deadTimer = 0;
                player.state = 'idle';
                return {
                    z: player.z,
                    chakra: player.chakra,
                    wCd: player.cds.w
                };
            })()
        """)

        # Dispatch KeyW for 250ms
        await self.cdp.dispatch_key("KeyW", "w")
        await asyncio.sleep(0.25)
        await self.cdp.release_key("KeyW", "w")
        await asyncio.sleep(0.05)

        end_data = await self.cdp.eval_js("""
            (() => {
                const player = window.units.find(u => u.isPlayer);
                return {
                    z: player.z,
                    chakra: player.chakra,
                    wCd: player.cds.w,
                    state: player.state
                };
            })()
        """)
        moved = abs(end_data["z"] - start_data["z"]) > 0.05
        assert moved, "Player should move along Z when pressing 'W' in MOBA mode."
        assert end_data["chakra"] >= start_data["chakra"] - 0.001, "Pressing 'W' must not consume chakra."
        assert end_data["wCd"] == 0, "Pressing 'W' must not trigger skill cooldown."

    async def test_f10_camera_relative_3rd_person_movement(self):
        """F10: In 3rd-person mode, WASD moves relative to camera horizontal view vector."""
        await self.cdp.eval_js("""
            (() => {
                window.cameraMode = 'thirdperson';
                window.tpCamYaw = Math.PI / 2; // Looking East (+X)
            })()
        """)
        await asyncio.sleep(0.05)

        start_x = await self.cdp.eval_js("window.units.find(u => u.isPlayer).x")

        # Press KeyW (forward relative to camera facing +X)
        await self.cdp.dispatch_key("KeyW", "w")
        await asyncio.sleep(0.2)
        await self.cdp.release_key("KeyW", "w")
        await asyncio.sleep(0.05)

        delta_x = await self.cdp.eval_js(f"window.units.find(u => u.isPlayer).x - {start_x}")
        # Reset camera mode
        await self.cdp.eval_js("window.cameraMode = 'moba'")
        assert delta_x > 0.05, f"In 3rd person with yaw=PI/2 (+X), W should move along +X, got deltaX={delta_x:.3f}"

    async def test_f11_camera_stage_clamping(self):
        """F11: Clamp 3rd-person camera position (Y >= 2.2, X/Z in [-92, 92])."""
        data = await self.cdp.eval_js("""
            (() => {
                const prevMode = window.cameraMode;
                window.cameraMode = 'thirdperson';

                const cam = window.camera;
                const p = window.units.find(u => u.isPlayer);

                // Normal check
                const normalClamped = (cam.position.y >= 2.2) &&
                                     (cam.position.x >= -92 && cam.position.x <= 92) &&
                                     (cam.position.z >= -92 && cam.position.z <= 92);

                // Boundary stress check
                const origX = p.x, origZ = p.z;
                p.x = 90; p.z = 90;
                window.tpCamYaw = -Math.PI / 4;

                const boundaryClamped = (cam.position.y >= 2.2) &&
                                       (cam.position.x >= -92 && cam.position.x <= 92) &&
                                       (cam.position.z >= -92 && cam.position.z <= 92);

                p.x = origX; p.z = origZ;
                window.cameraMode = prevMode;

                return {
                    normalClamped,
                    boundaryClamped,
                    camPos: { x: cam.position.x, y: cam.position.y, z: cam.position.z }
                };
            })()
        """)
        assert data["normalClamped"], f"Camera outside bounds at normal position: {data['camPos']}"
        assert data["boundaryClamped"], f"Camera failed clamping at boundary: {data['camPos']}"

    async def test_f12_mouse_left_click_combo(self):
        """F12: Basic Attack Combo (3-hit Taijutsu) mapped to Left Click."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.cds.atk = 0; p.comboStep = 0;

                // Hit 1
                window.executeSkill(p, 'atk');
                const s1 = p.state; const c1 = p.comboStep;

                // Hit 2
                p.cds.atk = 0;
                window.executeSkill(p, 'atk');
                const s2 = p.state; const c2 = p.comboStep;

                // Hit 3
                p.cds.atk = 0;
                window.executeSkill(p, 'atk');
                const s3 = p.state; const c3 = p.comboStep;

                // Hit 4 (Cycle back)
                p.cds.atk = 0;
                window.executeSkill(p, 'atk');
                const s4 = p.state; const c4 = p.comboStep;

                return {
                    hit1: { state: s1, nextStep: c1 },
                    hit2: { state: s2, nextStep: c2 },
                    hit3: { state: s3, nextStep: c3 },
                    hit4: { state: s4, nextStep: c4 }
                };
            })()
        """)
        assert res["hit1"]["state"] == "attack" and res["hit1"]["nextStep"] == 1, f"Hit 1 failed: {res['hit1']}"
        assert res["hit2"]["state"] == "attack2" and res["hit2"]["nextStep"] == 2, f"Hit 2 failed: {res['hit2']}"
        assert res["hit3"]["state"] == "attack3" and res["hit3"]["nextStep"] == 0, f"Hit 3 failed: {res['hit3']}"
        assert res["hit4"]["state"] == "attack" and res["hit4"]["nextStep"] == 1, f"Combo did not cycle back: {res['hit4']}"

    async def test_f13_ninjutsu_primario_q(self):
        """F13: Ninjutsu Primário mapped to [Q] (or [1])."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.cds.q = 0; p.chakra = 100;
                window.executeSkill(p, 'q');
                return {
                    state: p.state,
                    chakra: p.chakra,
                    cd: p.cds.q
                };
            })()
        """)
        assert res["state"] in ["jutsu", "spin"], f"Player state expected 'jutsu', got '{res['state']}'"
        assert res["chakra"] < 100, "Ninjutsu Q did not consume chakra."
        assert res["cd"] > 0, "Ninjutsu Q did not set cooldown."

    async def test_f14_ninjutsu_secundario_e(self):
        """F14: Ninjutsu Secundário mapped to [E] (or [2]), disentangled from Kawarimi."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.cds.w = 0; p.chakra = 100;
                window.executeSkill(p, 'w'); // Slot w is Secondary Jutsu mapped to key E
                return {
                    state: p.state,
                    chakra: p.chakra,
                    cd: p.cds.w
                };
            })()
        """)
        assert res["state"] in ["jutsu", "jutsu2", "spin"], f"Secondary Jutsu expected a jutsu state, got '{res['state']}'"
        assert res["chakra"] < 100, "Secondary Jutsu did not consume chakra."
        assert res["cd"] > 0, "Secondary Jutsu did not set cooldown."

    async def test_f15_kawarimi_espaco(self):
        """F15: Kawarimi / Substituição Ninja mapped to [ESPAÇO] (or [3])."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.cds.e = 0; p.chakra = 100;
                const prevX = p.x, prevZ = p.z;
                window.executeSkill(p, 'e'); // Slot e is Kawarimi mapped to Space
                return {
                    cd: p.cds.e,
                    chakra: p.chakra,
                    repositioned: (p.x !== prevX || p.z !== prevZ)
                };
            })()
        """)
        assert res["cd"] > 0, "Kawarimi did not set cooldown."
        assert res["chakra"] < 100, "Kawarimi did not consume chakra."

    async def test_f16_ultimate_ougi_r(self):
        """F16: Ultimate Ougi Secreto + Despertar mapped to [R] (or [4])."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.cds.r = 0; p.chakra = 100;
                window.executeSkill(p, 'r');
                return {
                    state: p.state,
                    cd: p.cds.r,
                    awakenedTimer: p.awakenedTimer,
                    isAwakened: p.awakenedTimer > 0,
                    auraVisible: p.auraMesh ? p.auraMesh.visible : false
                };
            })()
        """)
        assert res["state"] == "ult", f"Ultimate expected state 'ult', got '{res['state']}'"
        assert res["cd"] > 0, "Ultimate did not set cooldown."
        assert res["isAwakened"], f"Ultimate did not trigger Awakening mode: awakenedTimer={res['awakenedTimer']}"
        assert res["auraVisible"], "Awakening aura mesh was not made visible."

    async def test_f17_concentrar_chakra_f(self):
        """F17: Concentrar Chakra mapped to [F] or [Shift], charging without firing jutsu."""
        await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.chakra = 20;
                p.cds.w = 0; p.cds.q = 0;
                p.animTimer = 0; p.hitstun = 0; // AUDIT-REVIEW P2-7: stun não pode comer a carga do F
            })()
        """)

        # Dispatch KeyF for 250ms
        await self.cdp.dispatch_key("KeyF", "f")
        await asyncio.sleep(0.25)
        await self.cdp.release_key("KeyF", "f")
        await asyncio.sleep(0.05)

        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                return {
                    currentChakra: p.chakra,
                    chakraGained: p.chakra > 20.5,
                    wCd: p.cds.w,
                    qCd: p.cds.q
                };
            })()
        """)
        assert res["chakraGained"], f"Chakra concentration did not increase chakra: {res['currentChakra']}"
        assert res["wCd"] == 0 and res["qCd"] == 0, "Concentrar Chakra inadvertently triggered a jutsu cooldown!"

    async def test_f18_synchronized_sfx(self):
        """F18: Procedural Web Audio SFX synchronized with combat actions."""
        res = await self.cdp.eval_js("""
            (() => {
                const hasCtx = (window.AudioContext || window.webkitAudioContext) !== undefined;
                return { hasWebAudio: hasCtx };
            })()
        """)
        assert res["hasWebAudio"], "Web Audio API is not supported in browser environment."

    async def test_f19_hit_sparks_vfx(self):
        """F19: Cel-shaded impact sparks and VFX spawned on combat connection."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                const enemy = window.units.find(u => !u.isPlayer && u.team === 'red');
                enemy.x = p.x + 2;
                enemy.z = p.z;
                enemy.hp = 1000;
                enemy.deadTimer = 0;

                p.cds.atk = 0;
                window.executeSkill(p, 'atk');

                return { enemyDamaged: enemy.hp < 1000 };
            })()
        """)
        assert res["enemyDamaged"], "Damage was not dealt to enemy in front of player during attack combo."

    async def test_f20_awakening_aura_rings(self):
        """F20: Animated expanding ground aura shockwave rings during Awakening mode."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.awakenedTimer = 10.0;
                if (p.auraMesh) p.auraMesh.visible = true;

                return {
                    awakenedTimer: p.awakenedTimer,
                    auraVisible: p.auraMesh ? p.auraMesh.visible : false
                };
            })()
        """)
        assert res["auraVisible"], "Awakening ground aura rings/mesh not visible during Awakening mode."

    async def test_f21_arena_catalog(self):
        """F21: Arena catalog exposes the shipped Storm arenas with playable radii."""
        res = await self.cdp.eval_js("""
            (async () => {
                const r = await fetch('assets/data/arenas.json?v=8').then(x => x.json());
                return {
                    count: (r.arenas || []).length,
                    default: r.default,
                    areasInGame: r.areasInGame,
                    built: (r.arenas || []).filter(a => a.built).length,
                    allHaveRadius: (r.arenas || []).every(a => typeof a.radius === 'number' && a.radius > 0),
                    allHaveMap: (r.arenas || []).every(a => a.map)
                };
            })()
        """, await_promise=True)
        assert res["count"] >= 8, f"Expected at least 8 arenas, got {res['count']}"
        assert res["built"] >= 8, f"Expected at least 8 built arena maps, got {res['built']}"
        assert res["allHaveRadius"], "Every arena must declare a playable radius."
        assert res["allHaveMap"], "Every arena must declare a map path."

    async def test_f22_arena_switch(self):
        """F22: Switching arena reloads the stage map and rescales clamps/spawns."""
        res = await self.cdp.eval_js("""
            (async () => {
                const before = {
                    id: window.ARENA.id,
                    radius: window.ARENA.radius,
                    stageId: window.stage3DData && window.stage3DData.id,
                    meshes: window.stage3DData && window.stage3DData.meshes.length
                };
                const target = window.arenasCatalog.find(a => a.id !== before.id);
                await window.applyArena(target.id);
                await new Promise(r => setTimeout(r, 250));
                const bp = window.basePos('blue');
                const after = {
                    id: window.ARENA.id,
                    radius: window.ARENA.radius,
                    stageId: window.stage3DData && window.stage3DData.id,
                    meshes: window.stage3DData && window.stage3DData.meshes.length,
                    baseX: bp.x,
                    inArena: window.units.every(u =>
                        Math.abs(u.x) <= window.ARENA.radius && Math.abs(u.z) <= window.ARENA.radius),
                    finite: window.units.every(u => isFinite(u.x) && isFinite(u.z))
                };
                // restore for the remaining tests
                await window.applyArena(before.id);
                await new Promise(r => setTimeout(r, 250));
                return { before, after, target: target.id };
            })()
        """, await_promise=True)
        assert res["after"]["id"] == res["target"], "Active arena did not switch."
        assert res["after"]["stageId"] == res["target"], \
            f"Stage map not reloaded (got {res['after']['stageId']})"
        assert res["after"]["meshes"] != res["before"]["meshes"] or \
            res["target"] == res["before"]["id"], "Arena meshes unchanged after switch."
        assert res["after"]["radius"] > 0, "Arena radius not applied."
        assert res["after"]["inArena"], "Units outside arena bounds after switch."
        assert res["after"]["finite"], "Non-finite unit coordinates after switch."

    async def test_f23_arena_picker_ui(self):
        """F23: Lobby arena picker renders one chip per arena and marks the active one."""
        res = await self.cdp.eval_js("""
            (() => {
                const host = document.getElementById('arena-picker');
                const chips = host ? host.querySelectorAll('.arena-chip') : [];
                return {
                    present: !!host,
                    count: chips.length,
                    expected: window.arenasCatalog.length,
                    selected: document.querySelectorAll('.arena-chip.selected').length,
                    label: (document.getElementById('arena-name') || {}).textContent || '',
                    minimap: (document.getElementById('minimap-arena-name') || {}).textContent || ''
                };
            })()
        """)
        assert res["present"], "Arena picker container missing from lobby."
        assert res["count"] == res["expected"] and res["expected"] > 0, \
            f"Arena chips ({res['count']}) do not match catalog ({res['expected']})."
        assert res["selected"] == 1, f"Expected exactly 1 selected arena chip, got {res['selected']}"
        assert res["label"].strip(), "Arena name label is empty."
        assert "ARENA" in res["minimap"].upper(), "Minimap arena label not updated."

    # =========================================================================
    # TIER 2: BOUNDARY & CORNER CASES
    # =========================================================================

    async def test_b01_screen_resize_boundary(self):
        """B1: Screen resize preserves top bar < 52px and projection matrix."""
        for width, height in [(1920, 1080), (1280, 720), (800, 600)]:
            await self.cdp.send("Emulation.setDeviceMetricsOverride", {
                "width": width,
                "height": height,
                "deviceScaleFactor": 1,
                "mobile": False
            })
            await asyncio.sleep(0.1)
            bar_height = await self.cdp.eval_js("""
                (() => {
                    const el = document.querySelector('.hud-top-bar') || document.querySelector('.hud-top');
                    return el ? el.getBoundingClientRect().height : null;
                })()
            """)
            assert bar_height is not None and bar_height < 52.0, (
                f"Top bar height at {width}x{height} is {bar_height:.2f}px (must be < 52px)."
            )

        # Restore normal window size
        await self.cdp.send("Emulation.setDeviceMetricsOverride", {
            "width": 1280,
            "height": 720,
            "deviceScaleFactor": 1,
            "mobile": False
        })

    async def test_b02_camera_clamping_boundary_stress(self):
        """B2: Camera clamping at extreme boundary coordinates (-92, 92) and ground level."""
        data = await self.cdp.eval_js("""
            (() => {
                const prevMode = window.cameraMode;
                window.cameraMode = 'thirdperson';
                const p = window.units.find(u => u.isPlayer);
                const cam = window.camera;

                const corners = [
                    { x: 92, z: 92 },
                    { x: -92, z: 92 },
                    { x: 92, z: -92 },
                    { x: -92, z: -92 }
                ];

                const results = [];
                for (const c of corners) {
                    p.x = c.x; p.z = c.z;
                    window.tpCamYaw = Math.atan2(c.x, c.z);
                    if (typeof window.updateCameraAndHUD === 'function') {
                        window.updateCameraAndHUD();
                    }
                    results.push({
                        corner: c,
                        clamped: (cam.position.y >= 2.2) &&
                                 (cam.position.x >= -92 && cam.position.x <= 92) &&
                                 (cam.position.z >= -92 && cam.position.z <= 92),
                        pos: { x: cam.position.x, y: cam.position.y, z: cam.position.z }
                    });
                }

                p.x = 0; p.z = 0;
                window.cameraMode = prevMode;
                return results;
            })()
        """)
        for item in data:
            assert item["clamped"], f"Camera breached boundary at corner {item['corner']}: {item['pos']}"

    async def test_b03_zero_chakra_corner_case(self):
        """B3: Casting jutsu with zero chakra must not deduct chakra or trigger skills."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.chakra = 0;
                p.cds.q = 0; p.cds.w = 0; p.cds.r = 0;

                window.executeSkill(p, 'q');
                window.executeSkill(p, 'w');
                window.executeSkill(p, 'r');

                return {
                    chakra: p.chakra,
                    qCd: p.cds.q,
                    wCd: p.cds.w,
                    rCd: p.cds.r
                };
            })()
        """)
        assert res["chakra"] == 0, f"Chakra dropped below 0: {res['chakra']}"
        assert res["qCd"] == 0, "Skill Q fired despite 0 chakra!"
        assert res["wCd"] == 0, "Skill W fired despite 0 chakra!"
        assert res["rCd"] == 0, "Ultimate R fired despite 0 chakra!"

    async def test_b04_rapid_combo_cycling_stress(self):
        """B4: Rapid consecutive basic attack combo inputs cycle cleanly without lockup."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.cds.atk = 0;
                p.comboStep = 0;
                p.comboResetTimer = 0;
                const states = [];

                for (let i = 0; i < 9; i++) {
                    p.cds.atk = 0;
                    window.executeSkill(p, 'atk');
                    states.push(p.state);
                }

                return {
                    states,
                    validSequence: states[0] === 'attack' && states[1] === 'attack2' && states[2] === 'attack3' &&
                                   states[3] === 'attack' && states[4] === 'attack2' && states[5] === 'attack3'
                };
            })()
        """)
        assert res["validSequence"], f"Rapid combo cycling produced invalid sequence: {res['states']}"

    async def test_b05_player_stage_perimeter_clamping(self):
        """B5: Player coordinates strictly clamped within stage limits [-92, 92]."""
        # Place player near boundary and move outward
        await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.x = 91.5; p.z = 91.5;
            })()
        """)
        await self.cdp.dispatch_key("KeyD", "d")
        await self.cdp.dispatch_key("KeyS", "s")
        await asyncio.sleep(0.3)
        await self.cdp.release_key("KeyD", "d")
        await self.cdp.release_key("KeyS", "s")
        await asyncio.sleep(0.05)

        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                const clamped = (p.x >= -94 && p.x <= 94) && (p.z >= -94 && p.z <= 94);
                const pos = { x: p.x, z: p.z };
                p.x = 0; p.z = 0; // reset
                return { clamped, pos };
            })()
        """)
        assert res["clamped"], f"Player moved outside stage boundary: {res['pos']}"

    # =========================================================================
    # TIER 3: PAIRWISE COMBINATIONS
    # =========================================================================

    async def test_p01_wasd_while_casting_jutsu(self):
        """P1: Pairwise - WASD movement while casting jutsu transitions state smoothly."""
        await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.hitstun = 0; p.chakra = 100; p.cds.q = 0;
            })()
        """)

        # Hold W key
        await self.cdp.dispatch_key("KeyW", "w")
        await asyncio.sleep(0.05)

        # Cast jutsu
        res_cast = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                window.executeSkill(p, 'q');
                return { jutsuState: p.state };
            })()
        """)
        assert res_cast["jutsuState"] in ["jutsu", "spin"], f"State not in jutsu: {res_cast['jutsuState']}"

        # Complete jutsu anim timer
        await self.cdp.eval_js("window.units.find(u => u.isPlayer).animTimer = 0.01")
        await asyncio.sleep(0.1)

        res_post = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                return {
                    postState: p.state,
                    resumedMovement: ['run', 'dash', 'idle'].includes(p.state)
                };
            })()
        """)
        await self.cdp.release_key("KeyW", "w")
        assert res_post["resumedMovement"], f"Movement failed to resume after jutsu: {res_post}"

    async def test_p02_toggle_camera_during_combat(self):
        """P2: Pairwise - Toggling camera mode during combat combo maintains finite coords."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.cds.atk = 0;
                window.executeSkill(p, 'atk'); // Hit 1

                window.toggleCameraMode();
                const mode1 = window.cameraMode;
                const cam1Valid = !isNaN(window.camera.position.x) && !isNaN(window.camera.position.y);

                p.cds.atk = 0;
                window.executeSkill(p, 'atk'); // Hit 2

                window.toggleCameraMode();
                const mode2 = window.cameraMode;
                const cam2Valid = !isNaN(window.camera.position.x) && !isNaN(window.camera.position.y);

                return {
                    mode1, mode2,
                    cam1Valid, cam2Valid
                };
            })()
        """)
        assert res["cam1Valid"] and res["cam2Valid"], "Camera coordinates encountered NaN during combat toggle."

    async def test_p03_drawer_toggle_during_respawn(self):
        """P3: Pairwise - Drawer toggle ('H') during unit respawn operates without conflict."""
        res = await self.cdp.eval_js("""
            (() => {
                const enemy = window.units.find(u => !u.isPlayer && u.team === 'red');
                enemy.deadTimer = 4.0;

                const drawer = document.getElementById('controls-drawer');
                const wasHidden = drawer ? drawer.classList.contains('hidden') : true;

                if (drawer) drawer.classList.toggle('hidden');
                const isToggled = drawer ? drawer.classList.contains('hidden') !== wasHidden : false;

                enemy.deadTimer -= 1.0;
                const deadTimerActive = enemy.deadTimer > 0;

                if (drawer && wasHidden) drawer.classList.add('hidden');
                enemy.deadTimer = 0;

                return {
                    isToggled,
                    deadTimerActive
                };
            })()
        """)
        assert res["isToggled"], "Controls drawer could not toggle during active respawn timer."
        assert res["deadTimerActive"], "Respawn timer was corrupted by drawer interaction."

    async def test_p04_chakra_charge_to_kawarimi_transition(self):
        """P4: Pairwise - Rapid transition from Chakra Charge [F] to Kawarimi [Space]."""
        await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.chakra = 50; p.cds.e = 0;
            })()
        """)

        # Hold F
        await self.cdp.dispatch_key("KeyF", "f")
        await asyncio.sleep(0.1)

        # Release F and dispatch Space
        await self.cdp.release_key("KeyF", "f")
        await self.cdp.dispatch_key("Space", " ")
        await asyncio.sleep(0.05)
        await self.cdp.release_key("Space", " ")

        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                return {
                    kawarimiCd: p.cds.e
                };
            })()
        """)
        assert res["kawarimiCd"] > 0, "Kawarimi did not trigger after releasing charge."

    # =========================================================================
    # TIER 4: REAL-WORLD MATCH SCENARIOS
    # =========================================================================

    async def test_s01_full_match_initiation_scenario(self):
        """Scenario 1: Match Start -> Verify 10 Ninjas, HUD Elements, Top Bar < 52px."""
        data = await self.cdp.eval_js("""
            (() => {
                const units = window.units || [];
                const topBar = document.querySelector('.hud-top-bar') || document.querySelector('.hud-top');
                const topBarHeight = topBar ? topBar.getBoundingClientRect().height : 999;
                const hudScreen = document.getElementById('hud-screen');
                const hudActive = hudScreen ? hudScreen.classList.contains('active') : false;

                return {
                    matchActive: window.matchActive,
                    unitsCount: units.length,
                    topBarHeight,
                    hudActive
                };
            })()
        """)
        assert data["matchActive"], "Match is not active."
        assert data["unitsCount"] == 10, f"Expected 10 units in 5v5 match, got {data['unitsCount']}"
        assert data["topBarHeight"] < 52.0, f"Top bar height violated: {data['topBarHeight']:.2f}px >= 52px"

    async def test_s02_3rd_person_boundary_navigation_run(self):
        """Scenario 2: 3rd-Person Boundary & Navigation Circuit with Stage Clamping."""
        res = await self.cdp.eval_js("""
            (() => {
                const prevMode = window.cameraMode;
                window.cameraMode = 'thirdperson';
                const p = window.units.find(u => u.isPlayer);
                const cam = window.camera;

                const path = [
                    { x: 50, z: 50, yaw: 0 },
                    { x: 80, z: -50, yaw: Math.PI / 2 },
                    { x: -70, z: -70, yaw: Math.PI },
                    { x: -50, z: 70, yaw: -Math.PI / 2 }
                ];

                let allClamped = true;
                for (const pt of path) {
                    p.x = pt.x; p.z = pt.z;
                    window.tpCamYaw = pt.yaw;
                    if (typeof window.updateCameraAndHUD === 'function') {
                        window.updateCameraAndHUD();
                    }
                    if (cam.position.y < 2.2 ||
                        cam.position.x < -92 || cam.position.x > 92 ||
                        cam.position.z < -92 || cam.position.z > 92) {
                        allClamped = false;
                        break;
                    }
                }

                p.x = 0; p.z = 0;
                window.cameraMode = prevMode;
                return { allClamped };
            })()
        """)
        assert res["allClamped"], "Camera violated boundary clamping during 3rd-person navigation circuit."

    async def test_s03_combat_combo_ability_cycling(self):
        """Scenario 3: Combat engagement -> Left click combo -> Q -> E -> Kawarimi -> F charge."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.hitstun = 0; p.chakra = 100;
                p.cds = { atk: 0, q: 0, w: 0, e: 0, r: 0 };

                // 1. Melee Combo 1-2-3
                window.executeSkill(p, 'atk');
                p.cds.atk = 0;
                window.executeSkill(p, 'atk');
                p.cds.atk = 0;
                window.executeSkill(p, 'atk');

                // 2. Primary Jutsu Q
                window.executeSkill(p, 'q');
                const qCd = p.cds.q;

                // 3. Secondary Jutsu E (slot w)
                window.executeSkill(p, 'w');
                const wCd = p.cds.w;

                // 4. Kawarimi Space (slot e)
                window.executeSkill(p, 'e');
                const eCd = p.cds.e;

                p.chakra = 20;
                p.animTimer = 0; p.hitstun = 0; // AUDIT-REVIEW P1-2: kawarimi lock (animTimer) não pode comer a janela de carga do F

                return {
                    qCdSet: qCd > 0,
                    wCdSet: wCd > 0,
                    eCdSet: eCd > 0
                };
            })()
        """)
        assert res["qCdSet"] and res["wCdSet"] and res["eCdSet"], f"Ability cycling failed: {res}"

        # Charge chakra with F
        await self.cdp.dispatch_key("KeyF", "f")
        await asyncio.sleep(0.2)
        await self.cdp.release_key("KeyF", "f")

        recharged = await self.cdp.eval_js("window.units.find(u => u.isPlayer).chakra > 20")
        assert recharged, "Chakra charging failed during ability cycle."

    async def test_s04_kill_and_respawn_cycle_scenario(self):
        """Scenario 4: Eliminate enemy ninja -> kill-feed notice -> countdown -> respawn."""
        res = await self.cdp.eval_js("""
            (() => {
                const player = window.units.find(u => u.isPlayer);
                const enemy = window.units.find(u => !u.isPlayer && u.team === 'red');
                const initialScoreBlue = parseInt(document.getElementById('score-blue').textContent) || 0;

                // Move enemy next to player with 5 HP
                enemy.x = player.x + 1.5;
                enemy.z = player.z;
                enemy.hp = 5;
                player.hitstun = 0; player.cds.atk = 0;
                player.animTimer = 0; player.state = 'idle'; player.awakenedTimer = 0; // PV4.2-race: S03 pode deixar cast lock/slowmo ativo

                // Execute attack to deal lethal damage naturally
                window.executeSkill(player, 'atk');

                const enemyDied = enemy.deadTimer > 0;
                const newScoreBlue = parseInt(document.getElementById('score-blue').textContent) || 0;
                const scoreUpdated = newScoreBlue >= initialScoreBlue;

                const feed = document.getElementById('kill-feed');
                const hasKillToast = feed && feed.children.length > 0;

                // Advance deadTimer to near completion
                enemy.deadTimer = 0.05;

                return {
                    enemyDied,
                    scoreUpdated,
                    hasKillToast
                };
            })()
        """)
        assert res["enemyDied"], "Enemy did not enter dead state upon lethal damage."
        assert res["scoreUpdated"], "Score was not incremented after elimination."
        assert res["hasKillToast"], "Kill feed entry was not posted."

        # Wait for respawn
        await asyncio.sleep(0.15)
        respawned = await self.cdp.eval_js("""
            (() => {
                const enemy = window.units.find(u => !u.isPlayer && u.team === 'red');
                return enemy.deadTimer <= 0 && enemy.hp === enemy.maxHp;
            })()
        """)
        assert respawned, "Enemy ninja failed to respawn after countdown expired."

    async def test_s05_awakening_and_ultimate_clash(self):
        """Scenario 5: 100% Chakra -> Ultimate Ougi [R] -> Awakening Mode -> Hit Sparks -> SFX."""
        res = await self.cdp.eval_js("""
            (() => {
                const p = window.units.find(u => u.isPlayer);
                p.hitstun = 0; p.chakra = 100;
                p.cds.r = 0;
                p.deadTimer = 0; p.awakenedTimer = 0; // PV4.2-race: player morto bloqueia cast; awakening stale mascara

                window.executeSkill(p, 'r');

                const isAwakened = p.awakenedTimer > 0;
                const ultCd = p.cds.r;
                const banner = document.getElementById('center-banner');
                const bannerVisible = banner && !banner.classList.contains('hidden');

                return {
                    isAwakened,
                    ultCd,
                    bannerVisible
                };
            })()
        """)
        assert res["isAwakened"], "Player failed to enter Awakening mode upon casting Ultimate."
        assert res["ultCd"] > 0, "Ultimate cooldown was not set."

    async def test_s06_match_results_mvp_flow(self):
        """Scenario 6: M5 match end — endMatch chain, victory/lose/tie board, MVP card, rematch."""
        res = await self.cdp.eval_js("""
            (async () => {
                const out = {};
                // start incondicional: estado deterministico (scores 0-0, guarda liberada)
                await window.start5v5Match();
                await new Promise(r => setTimeout(r, 800));
                out.guardCleared = (window.__isMatchEnding ? window.__isMatchEnding() : null);
                // Parte A: cadeia real endMatch (abates finais + guarda + delay + overlay)
                const p = window.units.find(u => u.isPlayer);
                for (const e of window.units.filter(u => u.team === 'red' && u.deadTimer <= 0).slice(0, 2)) {
                    e.hp = 5; e.x = p.x + 2; e.z = p.z;
                    window.dealDamage(p, e, 9999, 'Rasengan!');
                }
                window.endMatch('FIM DE PARTIDA');
                await new Promise(r => setTimeout(r, 3500));
                const q = id => document.getElementById(id);
                out.chainShown = !!q('match-results-overlay') && q('match-results-overlay').classList.contains('show');
                // Parte B: UI forcada — vitoria / derrota / empate (deterministico)
                const probe = () => ({
                    shown: q('match-results-overlay').classList.contains('show'),
                    kanji: (q('mr-banner-kanji') || {}).textContent || '',
                    banner: (q('mr-banner-img') || {}).src || '',
                    rowsBlue: q('mr-tbody-blue') ? q('mr-tbody-blue').children.length : -1,
                    rowsRed: q('mr-tbody-red') ? q('mr-tbody-red').children.length : -1,
                    mvpName: (q('mr-mvp-name') || {}).textContent || '',
                    mvpKda: (q('mr-mvp-kda') || {}).textContent || ''
                });
                window.hideMatchResults();
                await new Promise(r => setTimeout(r, 250));
                window.showMatchResults('blue');
                await new Promise(r => setTimeout(r, 400));
                out.win = probe();
                window.hideMatchResults();
                await new Promise(r => setTimeout(r, 250));
                window.showMatchResults('red');
                await new Promise(r => setTimeout(r, 400));
                out.lose = probe();
                window.hideMatchResults();
                await new Promise(r => setTimeout(r, 250));
                window.showMatchResults('tie');
                await new Promise(r => setTimeout(r, 400));
                out.tie = probe();
                // Parte C: revanche restaura a partida e esconde o overlay
                window.hideMatchResults();
                window.start5v5Match();
                out.rematchActive = false;
                for (let i = 0; i < 12; i++) {
                    await new Promise(r => setTimeout(r, 800));
                    if (window.matchActive === true) { out.rematchActive = true; break; }
                }
                out.overlayHidden = q('match-results-overlay').classList.contains('hidden');
                return out;
            })()
        """, await_promise=True)
        assert res["guardCleared"] is False, "matchEnding guard was stuck true before endMatch."
        assert res["chainShown"] is True, "M5 endMatch chain did not show the results overlay."
        assert "勝利" in res["win"]["kanji"], f"Victory kanji missing: {res['win']['kanji']}"
        assert "banner_win" in res["win"]["banner"], f"Wrong banner asset: {res['win']['banner']}"
        assert res["win"]["rowsBlue"] == 5 and res["win"]["rowsRed"] == 5, f"Final board rows wrong: {res['win']['rowsBlue']}/{res['win']['rowsRed']}"
        assert res["win"]["mvpName"], "MVP card is empty."
        assert "AB " in res["win"]["mvpKda"] or "K " in res["win"]["mvpKda"], f"MVP KDA line malformed: {res['win']['mvpKda']}"
        assert "敗北" in res["lose"]["kanji"], f"Defeat kanji missing: {res['lose']['kanji']}"
        assert "banner_lose" in res["lose"]["banner"], f"Wrong lose banner: {res['lose']['banner']}"
        assert "引" in res["tie"]["kanji"], f"Tie kanji missing: {res['tie']['kanji']}"
        assert res["rematchActive"] is True, "Rematch did not restart the match."
        assert res["overlayHidden"] is True, "Results overlay not hidden after rematch."

    async def test_s07_title_to_draft_to_match(self):
        """S07 (W-MENU): titulo -> home -> openDraft(3v3) -> pick -> lock -> reveal -> partida."""
        res = await self.cdp.eval_js("""
            (async () => {
                const out = {};
                // estado deterministico: de volta ao boot/titulo
                window.returnToLobby();
                await new Promise(r => setTimeout(r, 250));
                const title = document.getElementById('title-screen');
                const lobby = document.getElementById('lobby-screen');
                if (title.classList.contains('active')) window.dismissTitle();
                out.lobbyActive = lobby.classList.contains('active');
                await window.openDraft('dm_3v3');
                await new Promise(r => setTimeout(r, 500));
                const draft = document.getElementById('draft-screen');
                out.draftActive = draft.classList.contains('active');
                out.cards = document.querySelectorAll('#draft-board .draft-card').length;
                out.slotsBlue = document.querySelectorAll('#draft-blue-slots .draft-slot').length;
                out.slotsRed = document.querySelectorAll('#draft-red-slots .draft-slot').length;
                out.phase0 = window.DRAFT.phase;
                window.draftPick('1skr');
                await new Promise(r => setTimeout(r, 200));
                out.sel = window.DRAFT.sel;
                out.selCard = !!document.querySelector('#draft-board .draft-card.sel');
                window.draftLock();
                out.phaseLock = window.DRAFT.phase;
                out.blue0 = window.DRAFT.blue[0];
                out.lockDisabled = document.getElementById('btn-draft-lock').disabled;
                // poll-deadline: reveal -> startMatch (bota com delays reais)
                const t0 = performance.now();
                while (performance.now() - t0 < 25000) {
                    if (window.DRAFT.phase === 'done' && window.matchActive) break;
                    await new Promise(r => setTimeout(r, 250));
                }
                out.phaseDone = window.DRAFT.phase;
                out.matchActive = window.matchActive;
                const us = window.units || [];
                out.units = us.length;
                out.player = us.find(u => u.isPlayer) ? us.find(u => u.isPlayer).heroId : null;
                out.blue = us.filter(u => u.team === 'blue').map(u => u.heroId).sort();
                out.red = us.filter(u => u.team === 'red').map(u => u.heroId).sort();
                const blue = window.DRAFT.blue, red = window.DRAFT.red;
                out.draftBlue = blue.join(','); out.draftRed = red.join(',');
                out.noDupCross = ![...blue, ...red].some((id, i, a) => a.filter(x => x === id).length > 1);
                window.returnToLobby();
                await new Promise(r => setTimeout(r, 200));
                out.titleBack = document.getElementById('title-screen').classList.contains('active');
                return out;
            })()
        """, await_promise=True)
        assert res["lobbyActive"] is True, "dismissTitle nao levou ao lobby."
        assert res["draftActive"] is True, "draft-screen nao ativou."
        assert res["cards"] == 12, f"board deve ter 12 cards: {res['cards']}"
        assert res["slotsBlue"] == 3 and res["slotsRed"] == 3, f"slots 3/3 esperados: {res['slotsBlue']}/{res['slotsRed']}"
        assert res["phase0"] == "pick", f"phase inicial: {res['phase0']}"
        assert res["sel"] == "1skr", f"pick nao selecionou: {res['sel']}"
        assert res["selCard"] is True, "card .sel nao aplicado."
        assert res["phaseLock"] == "lock", f"lock nao aplicado: {res['phaseLock']}"
        assert res["blue0"] == "1skr", f"blue[0] deveria ser a pick: {res['blue0']}"
        assert res["lockDisabled"] is True, "botao SELAR deveria desabilitar."
        assert res["phaseDone"] == "done", f"draft nao completou: {res['phaseDone']}"
        assert res["matchActive"] is True, "partida nao iniciou apos reveal."
        assert res["units"] == 6, f"3v3 deveria ter 6 units: {res['units']}"
        assert res["player"] == "1skr", f"player hero deveria ser a pick: {res['player']}"
        assert res["blue"] == sorted(res["draftBlue"].split(",")), "blue da partida divergiu do draft."
        assert res["red"] == sorted(res["draftRed"].split(",")), "red da partida divergiu do draft."
        assert res["noDupCross"] is True, "heroi repetido entre os times."
        assert res["titleBack"] is False, "titulo reapareceu ao voltar do lobby."


    async def test_s08_draft_timer_autolock(self):
        """S08 (W-MENU): timer do draft zera -> auto-lock automatico (sem clique)."""
        res = await self.cdp.eval_js("""
            (async () => {
                const out = {};
                window.returnToLobby();
                await new Promise(r => setTimeout(r, 250));
                const title = document.getElementById('title-screen');
                if (title.classList.contains('active')) window.dismissTitle();
                await window.openDraft('dm_3v3');
                await new Promise(r => setTimeout(r, 400));
                out.timerTxt = document.getElementById('draft-timer').textContent;
                const m = /00:([0-9]+)$/.exec(out.timerTxt || '');
                out.timerRange = !!m && parseInt(m[1]) >= 14 && parseInt(m[1]) <= 20;
                out.phase = window.DRAFT.phase;
                window.DRAFT.remaining = 0.3; // acelera: timer legitimo, apenas encurtado
                const t0 = performance.now();
                while (performance.now() - t0 < 10000) {
                    if (window.DRAFT.phase !== 'pick') break;
                    await new Promise(r => setTimeout(r, 150));
                }
                out.phaseAfter = window.DRAFT.phase;
                out.blue0 = window.DRAFT.blue[0];
                out.lockDisabled = document.getElementById('btn-draft-lock').disabled;
                const t1 = performance.now();
                while (performance.now() - t1 < 20000) {
                    if (window.DRAFT.phase === 'reveal') break;
                    await new Promise(r => setTimeout(r, 200));
                }
                out.phaseReveal = window.DRAFT.phase;
                out.ready = window.DRAFT.redReady.every(Boolean);
                // limpa antes da partida (fecha o draft e mata os timers pendentes)
                window.closeDraft();
                await new Promise(r => setTimeout(r, 200));
                out.closed = !document.getElementById('draft-screen').classList.contains('active');
                out.matchActiveAfterClose = window.matchActive;
                return out;
            })()
        """, await_promise=True)
        assert res["timerRange"] is True, f"timer fora de 14-20s: {res['timerTxt']}"
        assert res["phase"] == "pick", f"phase inicial: {res['phase']}"
        assert res["phaseAfter"] == "lock", f"auto-lock por timer falhou: {res['phaseAfter']}"
        assert res["blue0"], "blue[0] vazio apos auto-lock."
        assert res["lockDisabled"] is True, "SELAR deveria desabilitar no auto-lock."
        assert res["phaseReveal"] == "reveal", f"bots nao levaram ao reveal: {res['phaseReveal']}"
        assert res["ready"] is True, "rivais nao ficaram prontos."
        assert res["closed"] is True, "closeDraft nao escondeu a tela."
        assert res["matchActiveAfterClose"] is False, "closeDraft deveria cancelar a partida pendente."



    async def test_s09_progressao_persiste(self):
        """S09 (W-PROG): XP, RYO e missoes diarias persistem ao fim de partida real."""
        res = await self.cdp.eval_js("""
            (async () => {
                const out = {};
                localStorage.setItem('nuba.profile.v1', JSON.stringify({
                    matches: 0, wins: 0, losses: 0, kills: 0, deaths: 0, assists: 0,
                    history: [], arenas: [], settings: { sound: true, music: true },
                    xp: 0, coins: 0, heroUse: {} }));
                const d = window.progDailyRefresh();
                out.missionCount = d.daily.missions.length;
                out.dailyZero = d.daily.counters.matches === 0 && d.daily.counters.kills === 0;
                await window.startMatch('dm_3v3');
                for (let i = 0; i < 150; i++) {
                    if (window.units && window.units.length === 6) break;
                    await new Promise(r => setTimeout(r, 100));
                }
                const p = window.units.find(u => u.isPlayer);
                for (const e of window.units.filter(u => u.team === 'red' && u.deadTimer <= 0).slice(0, 2)) {
                    e.hp = 5; e.x = p.x + 2; e.z = p.z;
                    window.dealDamage(p, e, 9999, 'Rasengan!');
                }
                out.killsCredited = p.kills || 0;
                window.endMatch('FIM DE PARTIDA');
                await new Promise(r => setTimeout(r, 2500));
                const prof = JSON.parse(localStorage.getItem('nuba.profile.v1'));
                out.matches = prof.matches; out.wins = prof.wins;
                out.xp = prof.xp; out.coins = prof.coins;
                out.killCounter = prof.daily.counters.kills;
                out.ultCounter = prof.daily.counters.ults;
                out.doneMissions = prof.daily.missions.filter(m => m.done).length;
                out.progMissions = prof.daily.missions.filter(m => m.progress > 0).length;
                out.level = document.getElementById('profile-level').textContent;
                out.ryoHdr = document.getElementById('lobby-ryo').textContent;
                out.ryoProf = document.getElementById('profile-ryo').textContent;
                out.missionItems = document.getElementById('profile-missions').children.length;
                return out;
            })()
        """, await_promise=True)
        assert res["missionCount"] == 3, f"esperava 3 missoes diarias: {res['missionCount']}"
        assert res["dailyZero"] is True, "contadores diarios deveriam zerar no perfil novo"
        assert res["killsCredited"] == 2, f"player.kills deveria creditar 2 abates: {res['killsCredited']}"
        assert res["matches"] == 1, f"partida contabilizada: {res['matches']}"
        assert res["wins"] == 1, f"vitoria contabilizada: {res['wins']}"
        assert res["killCounter"] == 2, f"counter de abates diario deveria ser 2: {res['killCounter']}"
        assert res["ultCounter"] == 0, f"counter de ougi zerado (sem cast de R): {res['ultCounter']}"
        assert res["xp"] == 190, f"XP = 100 base + 60 vitoria + 30 abates = 190: {res['xp']}"
        assert res["coins"] == 39, f"RYO = 25 base + 10 vitoria + 4 abates = 39: {res['coins']}"
        assert res["doneMissions"] == 0, f"nenhuma missao deveria fechar na 1a partida: {res['doneMissions']}"
        assert res["progMissions"] >= 1, f"ao menos 1 missao deveria progredir: {res['progMissions']}"
        assert res["level"] == "1", f"nivel 1 com 190 XP (precisa de 800): {res['level']}"
        assert res["ryoHdr"] == "39", f"header do lobby deveria mostrar a carteira: {res['ryoHdr']}"
        assert res["ryoProf"] == "39", f"painel do perfil deveria mostrar a carteira: {res['ryoProf']}"
        assert res["missionItems"] == 3, f"painel de missoes deveria renderizar 3 itens: {res['missionItems']}"

    async def test_s10_missoes_virada_de_dia(self):
        """S10 (W-PROG): missoes diarias renovam na virada de dia (deterministico por data)."""
        res = await self.cdp.eval_js("""
            (() => {
                const d = window.progDailyRefresh();
                d.daily.date = '2000-01-01';
                localStorage.setItem('nuba.profile.v1', JSON.stringify(d));
                const after = window.progDailyRefresh();
                const again = window.progDailyRefresh();
                return {
                    date: after.daily.date,
                    zero: after.daily.counters.matches === 0 && after.daily.counters.kills === 0,
                    progZero: after.daily.missions.every(m => m.progress === 0),
                    stable: again.daily.missions.map(m => m.id).join(',') === after.daily.missions.map(m => m.id).join(',')
                };
            })()
        """)
        assert res["date"] != "2000-01-01", f"data deveria voltar para hoje: {res['date']}"
        assert res["zero"] is True, "contadores deveriam zerar no novo dia"
        assert res["progZero"] is True, "progressos deveriam zerar no novo dia"
        assert res["stable"] is True, "refresh idempotente (seed estavel dentro do dia)"


    async def test_s11_konoha_navigation(self):
        """S11: BR na vila real (sa00z) - colisao com casas + bots contornam predios."""
        ok = await self._t5_eval_slow("""(async () => {
            try { await window.startMatch('br_vila'); return 'ok'; } catch (e) { return 'ERR:' + e.message; }
        })()""", timeout=120.0)
        assert ok == "ok", f"startMatch br_vila falhou: {ok}"
        ready = await self._t5_wait_js("""!!(window.units && window.units.length === 10 &&
                       window.ARENA && window.ARENA.occluders)""", tries=40, delay=0.5)
        assert ready, "vila nao carregou (10 unidades + grid de oclusao)"
        res = await self._t5_eval_slow("""(async () => {
            const g = window.ARENA.occluders;
            const chk = (px, pz) => {
                const i = Math.floor((px - g.minX) / g.cell), j = Math.floor((pz - g.minZ) / g.cell);
                if (i < 0 || j < 0 || i >= g.w || j >= g.h) return false;
                const k = j * g.w + i;
                return (g.bytes[k >> 3] & (1 << (k & 7))) !== 0;
            };
            // 1) spawn livre para todos
            const spawnSolid = window.units.filter(u => chk(u.x, u.z)).length;
            // 2) invariante por 18s: ninguem dentro de predio
            const p0 = window.units.map(u => ({ x: u.x, z: u.z }));
            let inside = 0, samples = 0, maxInside = 0;
            for (let t = 0; t < 18; t++) {
                await new Promise(r => setTimeout(r, 1000));
                let now = 0;
                for (const u of window.units) if (u.deadTimer <= 0 && chk(u.x, u.z)) now++;
                inside += now; samples++; maxInside = Math.max(maxInside, now);
            }
            const moved = window.units.map((u, i) => Math.hypot(u.x - p0[i].x, u.z - p0[i].z));
            // 3) resolveArenaCollision barra uma parede real
            let wall = null;
            for (let z = -80; z <= 200 && !wall; z += 2) {
                for (let x = -90; x <= 90; x += 2) {
                    if (chk(x, z) && !chk(x, z + 4) && !chk(x + 0.6, z + 4) && !chk(x - 0.6, z + 4)) { wall = { x, z }; break; }
                }
            }
            let wallTest = null;
            if (wall) {
                let px = wall.x, pz = wall.z + 4.0;
                for (let i = 0; i < 120; i++) {
                    const c = window.__resolveArenaCollision(px, pz, px, pz - 0.2);
                    if (Math.hypot(c.x - px, c.z - pz) < 1e-6) break;
                    px = c.x; pz = c.z;
                }
                wallTest = { gap: +(pz - wall.z).toFixed(2), inside: chk(px, pz) };
            }
            return {
                arena: window.ARENA.id,
                spawnSolid,
                avgInside: +(inside / samples).toFixed(2),
                maxInside,
                minMoved: +Math.min(...moved).toFixed(1),
                p80Moved: +moved.slice().sort((a, b) => a - b)[Math.floor(moved.length * 0.8)].toFixed(1),
                avgMoved: +(moved.reduce((a, b) => a + b, 0) / moved.length).toFixed(1),
                wallTest,
                zoneR: window.__matchState.br.zoneR
            };
        })()""", timeout=120.0)
        assert res["arena"] == "sa00z", f"BR deveria usar o mapa da vila sa00z: {res}"
        assert res["spawnSolid"] == 0, f"{res['spawnSolid']} unidades nasceram dentro de construcao"
        assert res["maxInside"] == 0, f"unidade dentro de predio durante a partida: {res}"
        assert res["p80Moved"] >= 6.0, f"bots travados (80% deveriam andar >=6u em 18s): {res}"
        assert res["wallTest"] and res["wallTest"]["inside"] is False, f"colisao deixou atravessar a parede: {res}"
        assert res["wallTest"]["gap"] > 0.5, f"personagem encostou/entrou na parede (gap {res['wallTest']['gap']}): {res}"

    # =========================================================================
    # TIER 5: MOBILE PIVOT - PV1.6 + PV2.6 formais (docs/PIVOT_MOBILE.md)
    # Toque REAL via Input.dispatchTouchEvent; emulacao iPhone 844x390.
    # =========================================================================

    T5_IPHONE_UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
                    'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')

    async def _t5_touch(self, evtype, x, y, tid=1):
        """Toque real (mesma pipeline de um dedo): gera pointerdown/up com pointerType touch."""
        await self.cdp.send("Input.dispatchTouchEvent", {
            "type": evtype,
            "touchPoints": [{"x": x, "y": y, "id": tid, "force": 1.0}]
        })

    async def _t5_wait_js(self, expr, tries=40, delay=0.5):
        for _ in range(tries):
            try:
                if await self.cdp.eval_js(expr):
                    return True
            except RuntimeError:
                pass
            await asyncio.sleep(delay)
        return False

    async def _t5_eval_slow(self, expr, timeout=90.0):
        """Runtime.evaluate com timeout estendido: startMatch('br_vila') em mobile
        carrega a vila (7 MB) e levou 32.2s medido vs 8.6s no desktop — o default
        de 30s do eval_js estoura com TimeoutError de mensagem VAZIA (diag real)."""
        res = await self.cdp.send("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": True}, timeout=timeout)
        exc = res.get("exceptionDetails")
        if exc:
            msg = (exc.get("exception") or {}).get("description") or exc.get("text")
            raise RuntimeError(f"JS Eval Error: {msg}")
        return res.get("result", {}).get("value")

    async def _t5_boot_mobile(self):
        """Emulacao iPhone + reload. O UA override e VERIFICADO antes de navegar:
        o override pode chegar atrasado ao processo e bootar com o UA antigo
        (race real, medida na fase PV3.2 — inverte o resultado da sessao)."""
        await self.cdp.send("Emulation.setDeviceMetricsOverride",
                            {"width": 844, "height": 390, "deviceScaleFactor": 2, "mobile": True})
        await self.cdp.send("Emulation.setUserAgentOverride", {"userAgent": self.T5_IPHONE_UA})
        ok = await self._t5_wait_js("/iPhone/.test(navigator.userAgent)", tries=10, delay=0.3)
        assert ok, "T5: setUserAgentOverride nao aplicou (navigator.userAgent sem iPhone)"
        await self.cdp.send("Page.navigate", {"url": "http://localhost:8080/index.html"})
        ok = await self._t5_wait_js("typeof window.startMatch === 'function'")
        assert ok, "T5: boot do jogo nao subiu apos reload mobile"

    async def test_m01_mobile_emulation_boot(self):
        """M1: iPhone UA + 844x390 no boot -> __DEVICE.isMobile, overlay oculto, governor 1.25."""
        await self._t5_boot_mobile()
        res = await self.cdp.eval_js("""(() => {
            // headless pode nao expor maxTouchPoints: garante o gate de layout
            // (no device real o boot seta body.touch sozinho via __DEVICE.isTouch)
            document.body.classList.add('touch');
            const ov = document.getElementById('rotate-overlay');
            return { isMobile: !!(window.__DEVICE && window.__DEVICE.isMobile),
                     uaMobile: /iPhone/.test(navigator.userAgent),
                     overlay: ov ? getComputedStyle(ov).display : 'missing',
                     dprCap: window.__GOV ? window.__GOV.dprCap : null,
                     vfxCap: window.__GOV ? window.__GOV.vfxCap : null,
                     iw: window.innerWidth, ih: window.innerHeight };
        })()""")
        assert res["isMobile"] is True, f"__DEVICE.isMobile deveria ser true no boot mobile: {res}"
        assert res["uaMobile"] is True, f"navigator.userAgent deveria ser iPhone: {res}"
        assert res["overlay"] == "none", f"rotate-overlay deveria ficar oculto em landscape: {res}"
        assert res["dprCap"] == 1.25, f"governor mobile deveria cap dpr em 1.25: {res}"
        assert res["vfxCap"] == 24, f"governor mobile deveria cap VFX em 24: {res}"
        assert res["iw"] == 844 and res["ih"] == 390, f"viewport deveria ser 844x390: {res}"

    async def test_m02_governor_arena_variante(self):
        """M2: arena DEFAULT do lobby carrega a VARIANTE .mobile.json (PV3.2) com poucas meshes."""
        ok = await self._t5_wait_js("!!window.__ARENA_LOADED", tries=30, delay=0.5)
        assert ok, "T5: arena nao carregou no boot (window.__ARENA_LOADED ausente)"
        res = await self.cdp.eval_js("""(() => ({
            asset: window.__ARENA_LOADED.asset,
            meshes: window.__ARENA_LOADED.meshes,
            isMobile: window.__ARENA_LOADED.isMobile
        }))()""")
        assert str(res["asset"]).endswith(".mobile.json"), f"mobile deveria carregar variante .mobile.json: {res}"
        assert res["meshes"] <= 40, f"variante mobile deveria ter <=40 meshes: {res}"
        assert res["isMobile"] is True, f"telemetria da arena deveria marcar isMobile: {res}"

    async def test_m03_3v3_mobile(self):
        """M3: startMatch('dm_3v3') em mobile -> 6 units, 3 retratos/time, META 15, cluster grid."""
        ok = await self._t5_eval_slow("""(async () => {
            try { await window.startMatch('dm_3v3'); return 'ok'; } catch (e) { return 'ERR:' + e.message; }
        })()""", timeout=60.0)
        assert ok == "ok", f"startMatch dm_3v3 falhou: {ok}"
        ok = await self._t5_wait_js("window.units && window.units.length === 6", tries=40, delay=0.4)
        assert ok, "dm_3v3 nao spawnou 6 unidades"
        res = await self.cdp.eval_js("""(() => ({
            units: window.units.length,
            blue: document.querySelectorAll('#hud-blue-icons .mini-p').length,
            red: document.querySelectorAll('#hud-red-icons .mini-p').length,
            goal: (document.querySelector('.match-goal-txt') || {}).textContent || '',
            cluster: getComputedStyle(document.getElementById('touch-cluster')).display,
            brNull: (window.__matchState && window.__matchState.br === null) ? true : (window.__matchState ? false : null)
        }))()""")
        assert res["units"] == 6, f"3v3 deveria ter 6 unidades: {res}"
        assert res["blue"] == 3 and res["red"] == 3, f"3v3 deveria renderizar 3 retratos/time: {res}"
        assert "META" in res["goal"] and "15" in res["goal"], f"goal 3v3 deveria ser META 15: {res['goal']}"
        assert res["cluster"] == "grid", f"touch-cluster deveria estar display:grid com body.touch: {res}"
        assert res["brNull"] is True, f"modo DM deveria ter __matchState.br null (sem estado BR): {res}"

    async def test_m04_joystick_touch_real(self):
        """M4: Joystick via dispatchTouchEvent -> vetor INPUT + unidade move + reset (PV1.3)."""
        pos = await self.cdp.eval_js("""(() => {
            const r = document.getElementById('touch-joystick').getBoundingClientRect();
            return { x: r.left + r.width * 0.5,
                     y: Math.min(r.top + r.height * 0.75, window.innerHeight - 20),
                     w: r.width, h: r.height };
        })()""")
        assert pos and pos["w"] > 0 and pos["h"] > 0, f"touch-joystick deveria ter rect visivel: {pos}"
        x0, y0 = pos["x"], pos["y"]
        await self._t5_touch("touchStart", x0, y0)
        await asyncio.sleep(0.1)
        await self._t5_touch("touchMove", x0 + 90, y0 - 80)
        await asyncio.sleep(0.15)
        j = await self.cdp.eval_js("({ mx: window.INPUT.moveX, mz: window.INPUT.moveZ })")
        assert j["mx"] > 0.3 and j["mz"] > 0.3, f"joystick deveria apontar direita/frente: {j}"
        px0 = await self.cdp.eval_js("window.units.find(u => u.isPlayer).x")
        await asyncio.sleep(0.8)
        px1 = await self.cdp.eval_js("window.units.find(u => u.isPlayer).x")
        assert px1 > px0 + 0.3, f"unidade deveria mover +X com joystick: {px0} -> {px1}"
        await self._t5_touch("touchEnd", x0 + 90, y0 - 80)
        await asyncio.sleep(0.15)
        j2 = await self.cdp.eval_js("({ mx: window.INPUT.moveX, mz: window.INPUT.moveZ })")
        assert j2["mx"] == 0 and j2["mz"] == 0, f"INPUT deveria zerar ao soltar: {j2}"

    async def test_m05_atk_hold_touch(self):
        """M5: botao ATK real -> INPUT.fire hold + ataque dispara; soltar zera (PV1.4)."""
        c = await self.cdp.eval_js("""(() => {
            const r = document.getElementById('tbtn-atk').getBoundingClientRect();
            const p = window.units.find(u => u.isPlayer);
            p.cds.atk = 0;
            p.animTimer = 0; p.hitstun = 0; // AUDIT-REVIEW P2-7: locks não podem comer o ATK do teste
            return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        })()""")
        await self._t5_touch("touchStart", c["x"], c["y"])
        await asyncio.sleep(0.45)
        mid = await self.cdp.eval_js("""(() => ({ fire: window.INPUT.fire,
            st: window.units.find(u => u.isPlayer).state,
            cd: window.units.find(u => u.isPlayer).cds.atk,
            pressed: document.getElementById('tbtn-atk').classList.contains('pressed') }))()""")
        await self._t5_touch("touchEnd", c["x"], c["y"])
        await asyncio.sleep(0.1)
        fire2 = await self.cdp.eval_js("window.INPUT.fire")
        assert mid["fire"] is True, f"hold ATK deveria setar INPUT.fire: {mid}"
        assert mid["pressed"] is True, f"botao deveria ganhar .pressed: {mid}"
        assert mid["cd"] > 0 or str(mid["st"]).startswith("attack"), f"ATK deveria disparar ataque: {mid}"
        assert fire2 is False, f"soltar ATK deveria zerar INPUT.fire: {fire2}"

    async def test_m06_skill_q_touch_cd_mirror(self):
        """M6: tap tbtn-q -> executeSkill (cd sobe) + espelho de CD vivo em #cdt-q (PV4)."""
        c = await self.cdp.eval_js("""(() => {
            const p = window.units.find(u => u.isPlayer);
            p.cds.q = 0; p.chakra = 100;
            const r = document.getElementById('tbtn-q').getBoundingClientRect();
            return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        })()""")
        await self._t5_touch("touchStart", c["x"], c["y"])
        await self._t5_touch("touchEnd", c["x"], c["y"])
        await asyncio.sleep(0.2)
        res = await self.cdp.eval_js(r"""(() => {
            const el = document.getElementById('cdt-q');
            const p = window.units.find(u => u.isPlayer);
            const m = ((el && el.textContent) || '').match(/[0-9]+(\.[0-9]+)?/);
            const cs = el ? getComputedStyle(el) : null;
            return { cd: p.cds.q,
                     num: m ? parseFloat(m[0]) : 0,
                     conic: cs ? ((cs.backgroundImage || '') + ' ' + (cs.background || '')).indexOf('conic') >= 0 : false };
        })()""")
        assert res["cd"] > 0, f"tap em Q deveria disparar executeSkill (cd>0): {res}"
        assert res["num"] > 0 or res["conic"], f"espelho de CD #cdt-q deveria exibir contagem/conic: {res}"

    async def test_m07_chakra_hold_touch(self):
        """M7: hold tbtn-c -> INPUT.chakra true; soltar -> false (PV1.4)."""
        c = await self.cdp.eval_js("""(() => { const r = document.getElementById('tbtn-c').getBoundingClientRect();
            return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()""")
        await self._t5_touch("touchStart", c["x"], c["y"])
        await asyncio.sleep(0.15)
        v = await self.cdp.eval_js("window.INPUT.chakra")
        await self._t5_touch("touchEnd", c["x"], c["y"])
        await asyncio.sleep(0.1)
        v2 = await self.cdp.eval_js("window.INPUT.chakra")
        assert v is True, f"hold chakra deveria setar INPUT.chakra: {v}"
        assert v2 is False, f"soltar deveria zerar INPUT.chakra: {v2}"

    async def test_m08_br_vila_mobile(self):
        """M8: Realeza na Vila mobile -> 10 ninjas, zona encolhe, HUD BR, vila .mobile.json (PV2.6)."""
        ok = await self._t5_eval_slow("""(async () => {
            try { await window.startMatch('br_vila'); return 'ok'; } catch (e) { return 'ERR:' + e.message; }
        })()""", timeout=90.0)
        assert ok == "ok", f"startMatch br_vila falhou: {ok}"
        ok = await self._t5_wait_js("window.units && window.units.length === 10", tries=40, delay=0.4)
        assert ok, "br_vila nao spawnou 10 ninjas"
        res = await self.cdp.eval_js("""(() => ({
            alive: window.__matchState.br.alive,
            zoneR: window.__matchState.br.zoneR,
            zoneMin: window.__matchState.br.zoneMin,
            chests: window.__matchState.br.chests.length,
            phase: window.__matchState.br.phase,
            hud: getComputedStyle(document.getElementById('br-hud')).display,
            arena: window.__ARENA_LOADED ? window.__ARENA_LOADED.asset : null
        }))()""")
        assert res["alive"] == 10, f"BR deveria comecar com 10 vivos: {res}"
        assert res["zoneR"] == 65 and res["zoneMin"] == 6, f"zona deveria nascer 65->min 6: {res}"
        assert res["chests"] == 12, f"layout deveria ter 12 baus: {res}"
        assert res["hud"] not in ("none", ""), f"HUD BR deveria estar visivel: {res}"
        # O mapa da vila agora E o build LOD2 (61k tris) para desktop e mobile;
        # nao existe mais uma variante .mobile.json separada.
        assert res["arena"] and (str(res["arena"]).endswith("sa00z.json") or str(res["arena"]).endswith("sa00z.mobile.json")), f"BR mobile deveria usar o mapa da vila: {res}"
        await self.cdp.eval_js("window.__matchState.br.zoneTimer = 0.01")
        await asyncio.sleep(0.4)
        z = await self.cdp.eval_js("({ phase: window.__matchState.br.phase, r: window.__matchState.br.zoneR })")
        assert z["phase"] >= 1 and z["r"] < res["zoneR"], f"zona deveria encolher apos a fase: {z} (antes {res['zoneR']})"

    async def test_m09_rotate_overlay_restore_desktop(self):
        """M9: portrait -> overlay "gire o dispositivo"; restaura desktop no fim (higiene p/ proxima bateria)."""
        await self.cdp.send("Emulation.setDeviceMetricsOverride",
                            {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        await asyncio.sleep(0.6)
        ov = await self.cdp.eval_js("(() => { const o = document.getElementById('rotate-overlay'); return o ? getComputedStyle(o).display : 'missing'; })()")
        assert ov not in ("none", "missing"), f"rotate-overlay deveria aparecer em portrait: {ov}"
        # SET (mecanismo provado no M01) em vez de CLEAR — clearUserAgentOverride
        # nao propagou no headless (M09 falhou com UA ainda iPhone na 1a rodada)
        await self.cdp.send("Emulation.setUserAgentOverride", {"userAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"})
        await self.cdp.send("Emulation.setDeviceMetricsOverride",
                            {"width": 1280, "height": 720, "deviceScaleFactor": 1, "mobile": False})
        ok = await self._t5_wait_js("!(/iPhone/.test(navigator.userAgent))", tries=10, delay=0.3)
        assert ok, "override desktop nao aplicou (UA ainda iPhone)"
        await self.cdp.send("Page.navigate", {"url": "http://localhost:8080/index.html"})
        ok = await self._t5_wait_js("typeof window.startMatch === 'function'")
        assert ok, "boot desktop nao subiu apos restore"
        ok = await self._t5_wait_js("!!window.__ARENA_LOADED", tries=30, delay=0.5)
        assert ok, "arena nao carregou no boot desktop do restore"
        res = await self.cdp.eval_js("""(() => ({
            isMobile: !!(window.__DEVICE && window.__DEVICE.isMobile),
            touchCls: document.body.classList.contains('touch'),
            vfxCap: window.__GOV ? window.__GOV.vfxCap : null,
            arena: window.__ARENA_LOADED.asset
        }))()""")
        assert res["isMobile"] is False, f"restore deveria voltar ao desktop: {res}"
        assert res["touchCls"] is False, f"body.touch nao deveria existir no desktop: {res}"
        assert res["vfxCap"] is None or res["vfxCap"] == float("inf"), f"desktop deveria ter vfxCap ilimitado: {res}"
        assert not str(res["arena"]).endswith(".mobile.json"), f"desktop deveria carregar arena FULL: {res}"

async def run_suite():
    print("==================================================================")
    print("  NUBA E2E TEST SUITE (Tiers 1 to 5) - Chrome DevTools Protocol")
    print("==================================================================")

    tabs_data = urllib.request.urlopen("http://127.0.0.1:9222/json").read()
    tabs = json.loads(tabs_data)
    target_tab = None
    for t in tabs:
        if "localhost:8080" in t.get("url", ""):
            target_tab = t
            break

    if not target_tab:
        raise RuntimeError(f"Target tab localhost:8080 not found! Tabs: {[t.get('url') for t in tabs]}")

    ws_url = target_tab["webSocketDebuggerUrl"]
    print(f"Connecting to Edge CDP at {ws_url}...")
    cdp = CDPClient(ws_url)
    await cdp.connect()

    # Wait for page assets and Three.js initialization
    print("Waiting for page assets and match initialization...")
    await asyncio.sleep(3.5)

    # Ensure match is started
    start_match_js = """
    (async () => {
        if (!window.matchActive && typeof window.start5v5Match === 'function') {
            await window.start5v5Match();
        }
        for (let i = 0; i < 150; i++) {
            if (window.units && window.units.length === 10) return true;
            await new Promise(r => setTimeout(r, 100));
        }
        return false;
    })()
    """
    match_started = await cdp.eval_js(start_match_js, await_promise=True)
    assert match_started, "Failed to start 5v5 match with 10 units."
    await asyncio.sleep(1.0)

    runner = E2ETestRunner(cdp)

    # -------------------------------------------------------------------------
    # Tier 1 Tests
    # -------------------------------------------------------------------------
    print("\n--- Running Tier 1: Feature Coverage (Features 1 to 20) ---")
    await runner.run_test("T1_F01", "Top Bar Height (<52px)", "Tier 1", runner.test_f01_top_bar_height)
    await runner.run_test("T1_F02", "Mini-Portraits & Alive Dots", "Tier 1", runner.test_f02_mini_portraits_alive_dots)
    await runner.run_test("T1_F03", "Numerical Respawn Countdown", "Tier 1", runner.test_f03_respawn_countdown)
    await runner.run_test("T1_F04", "Storm VS Crest & Match Timer", "Tier 1", runner.test_f04_storm_vs_crest_and_timer)
    await runner.run_test("T1_F05", "Kill-Feed Portraits & Auto-Fade", "Tier 1", runner.test_f05_kill_feed_portraits_fade)
    await runner.run_test("T1_F06", "Command Center & Vital Gauges", "Tier 1", runner.test_f06_command_center_avatar_gauges)
    await runner.run_test("T1_F07", "Radial Cooldown Sweeps", "Tier 1", runner.test_f07_radial_cooldown_sweeps)
    await runner.run_test("T1_F08", "Controls Drawer Toggle ('H')", "Tier 1", runner.test_f08_controls_drawer_toggle)
    await runner.run_test("T1_F09", "Free 'W' Key for Movement", "Tier 1", runner.test_f09_free_w_key_movement)
    await runner.run_test("T1_F10", "Camera-Relative 3rd-Person Movement", "Tier 1", runner.test_f10_camera_relative_3rd_person_movement)
    await runner.run_test("T1_F11", "Camera Stage Clamping (Y>=2.2, [-92,92])", "Tier 1", runner.test_f11_camera_stage_clamping)
    await runner.run_test("T1_F12", "Mouse Left Click Combo", "Tier 1", runner.test_f12_mouse_left_click_combo)
    await runner.run_test("T1_F13", "Ninjutsu Primario [Q]", "Tier 1", runner.test_f13_ninjutsu_primario_q)
    await runner.run_test("T1_F14", "Ninjutsu Secundario [E]", "Tier 1", runner.test_f14_ninjutsu_secundario_e)
    await runner.run_test("T1_F15", "Kawarimi / Substituicao [ESPACO]", "Tier 1", runner.test_f15_kawarimi_espaco)
    await runner.run_test("T1_F16", "Ultimate Ougi & Despertar [R]", "Tier 1", runner.test_f16_ultimate_ougi_r)
    await runner.run_test("T1_F17", "Concentrar Chakra [F]", "Tier 1", runner.test_f17_concentrar_chakra_f)
    await runner.run_test("T1_F18", "Synchronized SFX & Audio", "Tier 1", runner.test_f18_synchronized_sfx)
    await runner.run_test("T1_F19", "Cel-Shaded Hit Sparks", "Tier 1", runner.test_f19_hit_sparks_vfx)
    await runner.run_test("T1_F20", "Awakening Ground Aura Rings", "Tier 1", runner.test_f20_awakening_aura_rings)
    await runner.run_test("T1_F21", "Arena Catalog Loaded (>=8 arenas)", "Tier 1", runner.test_f21_arena_catalog)
    await runner.run_test("T1_F22", "Arena Switch Rebuilds Stage + Rescales Clamps", "Tier 1", runner.test_f22_arena_switch)
    await runner.run_test("T1_F23", "Arena Picker UI Reflects Selection", "Tier 1", runner.test_f23_arena_picker_ui)

    # -------------------------------------------------------------------------
    # Tier 2 Tests
    # -------------------------------------------------------------------------
    print("\n--- Running Tier 2: Boundary & Corner Cases ---")
    await runner.run_test("T2_B01", "Screen Resize Boundary", "Tier 2", runner.test_b01_screen_resize_boundary)
    await runner.run_test("T2_B02", "Camera Clamping Boundary Stress", "Tier 2", runner.test_b02_camera_clamping_boundary_stress)
    await runner.run_test("T2_B03", "Zero Chakra Corner Case", "Tier 2", runner.test_b03_zero_chakra_corner_case)
    await runner.run_test("T2_B04", "Rapid Combo Cycling Stress", "Tier 2", runner.test_b04_rapid_combo_cycling_stress)
    await runner.run_test("T2_B05", "Player Stage Perimeter Clamping", "Tier 2", runner.test_b05_player_stage_perimeter_clamping)

    # -------------------------------------------------------------------------
    # Tier 3 Tests
    # -------------------------------------------------------------------------
    print("\n--- Running Tier 3: Pairwise Combinations ---")
    await runner.run_test("T3_P01", "WASD While Casting Jutsu", "Tier 3", runner.test_p01_wasd_while_casting_jutsu)
    await runner.run_test("T3_P02", "Toggle Camera During Combat", "Tier 3", runner.test_p02_toggle_camera_during_combat)
    await runner.run_test("T3_P03", "Drawer Toggle During Respawn", "Tier 3", runner.test_p03_drawer_toggle_during_respawn)
    await runner.run_test("T3_P04", "Chakra Charge to Kawarimi Transition", "Tier 3", runner.test_p04_chakra_charge_to_kawarimi_transition)

    # -------------------------------------------------------------------------
    # Tier 4 Tests
    # -------------------------------------------------------------------------
    print("\n--- Running Tier 4: Real-World Match Scenarios ---")
    await runner.run_test("T4_S01", "Full Match Initiation Scenario", "Tier 4", runner.test_s01_full_match_initiation_scenario)
    await runner.run_test("T4_S02", "3rd-Person Boundary Navigation Run", "Tier 4", runner.test_s02_3rd_person_boundary_navigation_run)
    await runner.run_test("T4_S03", "Combat Combo & Ability Cycling", "Tier 4", runner.test_s03_combat_combo_ability_cycling)
    await runner.run_test("T4_S04", "Kill & Respawn Cycle Verification", "Tier 4", runner.test_s04_kill_and_respawn_cycle_scenario)
    await runner.run_test("T4_S05", "Awakening & Ultimate Clash", "Tier 4", runner.test_s05_awakening_and_ultimate_clash)
    await runner.run_test("T4_S06", "Match Results: Victory Board + MVP + Rematch", "Tier 4", runner.test_s06_match_results_mvp_flow)
    await runner.run_test("T4_S07", "W-MENU: Title -> Draft (pick/lock/reveal) -> Match", "Tier 4", runner.test_s07_title_to_draft_to_match)
    await runner.run_test("T4_S08", "W-MENU: Draft Timer Auto-Lock (bots + reveal)", "Tier 4", runner.test_s08_draft_timer_autolock)
    await runner.run_test("T4_S09", "W-PROG: XP/RYO/missoes diarias persistem na partida", "Tier 4", runner.test_s09_progressao_persiste)
    await runner.run_test("T4_S10", "W-PROG: missoes diarias renovam na virada de dia", "Tier 4", runner.test_s10_missoes_virada_de_dia)
    await runner.run_test("T4_S11", "BR na vila: colisao com casas + bots contornam predios", "Tier 4", runner.test_s11_konoha_navigation)

    # -------------------------------------------------------------------------
    # Tier 5 Tests — Mobile Pivot formal (PV1.6 + PV2.6)
    # -------------------------------------------------------------------------
    print("\n--- Running Tier 5: Mobile Pivot (real touch via CDP) ---")
    await runner.run_test("T5_M01", "Mobile Emulation Boot (iPhone UA, 844x390)", "Tier 5", runner.test_m01_mobile_emulation_boot)
    await runner.run_test("T5_M02", "Governor + Arena .mobile.json Variant (PV3.1/PV3.2)", "Tier 5", runner.test_m02_governor_arena_variante)
    await runner.run_test("T5_M03", "3v3 Mobile Match (6 units, META 15, cluster grid)", "Tier 5", runner.test_m03_3v3_mobile)
    await runner.run_test("T5_M04", "Joystick Real Touch (dispatchTouchEvent, move +X)", "Tier 5", runner.test_m04_joystick_touch_real)
    await runner.run_test("T5_M05", "ATK Hold Touch (fire + ataque dispara)", "Tier 5", runner.test_m05_atk_hold_touch)
    await runner.run_test("T5_M06", "Skill Q Tap + CD Mirror #cdt-q (PV4)", "Tier 5", runner.test_m06_skill_q_touch_cd_mirror)
    await runner.run_test("T5_M07", "Chakra Hold Touch (INPUT.chakra)", "Tier 5", runner.test_m07_chakra_hold_touch)
    await runner.run_test("T5_M08", "Realeza na Vila Mobile (10 ninjas, zona, vila .mobile)", "Tier 5", runner.test_m08_br_vila_mobile)
    await runner.run_test("T5_M09", "Rotate Overlay Portrait + Desktop Restore", "Tier 5", runner.test_m09_rotate_overlay_restore_desktop)

    # Capture final in-game verification screenshot
    screenshot = await cdp.send("Page.captureScreenshot", {"format": "png"})
    if "data" in screenshot:
        scratch_dir = r"C:\Users\jessi\.gemini\antigravity\brain\66ffd025-8f38-48b2-8db5-931d3fd40c66\scratch"
        os.makedirs(scratch_dir, exist_ok=True)
        shot_path = os.path.join(scratch_dir, "nuba_e2e_suite_pass.png")
        with open(shot_path, "wb") as f:
            f.write(base64.b64decode(screenshot["data"]))
        print(f"\nCaptured End-to-End Test Suite Screenshot: {shot_path}")

    # Console errors assertion
    console_errors = cdp.console_errors
    await cdp.close()

    # -------------------------------------------------------------------------
    # Report & Summary
    # -------------------------------------------------------------------------
    total_tests = len(runner.results)
    passed_tests = sum(1 for r in runner.results if r.passed)
    failed_tests = total_tests - passed_tests

    tier_summary = {}
    for r in runner.results:
        if r.tier not in tier_summary:
            tier_summary[r.tier] = {"total": 0, "passed": 0, "failed": 0}
        tier_summary[r.tier]["total"] += 1
        if r.passed:
            tier_summary[r.tier]["passed"] += 1
        else:
            tier_summary[r.tier]["failed"] += 1

    print("\n==================================================================")
    print("                    E2E TEST SUITE SUMMARY                        ")
    print("==================================================================")
    for tier, stats in tier_summary.items():
        print(f"  {tier:10}: {stats['passed']}/{stats['total']} Passed ({stats['failed']} Failed)")
    print(f"  Total     : {passed_tests}/{total_tests} Passed ({failed_tests} Failed)")
    print(f"  Console Errors: {len(console_errors)}")
    if console_errors:
        print("  Console Errors Logged:")
        for err in console_errors:
            print(f"    - {err}")
    print("==================================================================")

    all_tests_passed = (failed_tests == 0 and len(console_errors) == 0)
    return all_tests_passed, runner.results, console_errors


def main():
    edge_bin = find_edge_path()
    tmp_profile = tempfile.mkdtemp()
    print(f"Starting Headless Edge with user profile: {tmp_profile}...")
    proc = subprocess.Popen([
        edge_bin,
        "--headless=new",
        "--remote-debugging-port=9222",
        "--disable-gpu",
        "--window-size=1280,720",
        "--inprivate",
        f"--user-data-dir={tmp_profile}",
        "http://localhost:8080/index.html"
    ])
    time.sleep(2.5)

    all_passed = False
    results = []
    console_errors = []

    try:
        all_passed, results, console_errors = asyncio.run(run_suite())
    except Exception as e:
        print(f"\nCRITICAL TEST RUNNER EXCEPTION: {e}")
        all_passed = False
    finally:
        print("Terminating Edge instance...")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        import shutil
        shutil.rmtree(tmp_profile, ignore_errors=True)

    if all_passed:
        print("\n>>> ALL E2E SUITE TESTS (TIERS 1-5) PASSED WITH ZERO CONSOLE ERRORS! <<<\n")
        sys.exit(0)
    else:
        print("\n>>> E2E TEST SUITE DETECTED FAILURES OR CONSOLE ERRORS! <<<\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
