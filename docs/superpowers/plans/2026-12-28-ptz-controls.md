# PTZ Controls Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Pan, tilt, zoom, autofocus and presets 1–9 for NDI cameras, from the multiview page.

**Architecture:** The helper keeps one video-less NDI receiver per camera as a control link and sends libndi PTZ calls through it; a watchdog stops any camera that has not been told to keep moving. The page adds a per-tile PTZ button, a control pad and keys that POST to the helper.

**Tech Stack:** Python 3 standard library + ctypes/libndi (`multiview.py`), plain JS/CSS (`camera-multiview.html`), `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-28-ptz-controls-design.md`

## Global Constraints

- Python standard library only; server stays on 127.0.0.1.
- Changes only via POST passing the existing `allowed()` / Origin / `X-Multiview: 1` checks.
- Everything stays in the two existing files; tests go in `tests/test_ptz.py`.
- A camera must never keep moving after the operator lets go.
- Bump `API_VERSION` to 3.

## Review Focus

1. Page closed / tab crashed / helper killed mid-move → camera stops within ~1 s (watchdog; atexit stop). Test in Task 1.
2. `move` with junk values (strings, NaN, 99) → clamped to −1..1 or rejected with 400, never passed raw to libndi. Test in Task 1.
3. PTZ request for a non-NDI, hidden-then-removed or unknown source id → 404/400, no receiver opened. Test in Task 2.
4. Keys typed in the rename box, a dialog, or with no camera selected → no camera moves. Manual check in Task 3.
5. Camera goes offline while selected → commands fail quietly, pad shows "not answering", helper does not hang or leak links (idle close after 60 s). Test in Task 1 (idle close), manual in Task 4.

---

### Task 1: Control links and watchdog in the helper

**Files:** Modify `multiview.py` (new section after `ndi_ffmpeg_cmd`); Create `tests/test_ptz.py`

**Interfaces — Produces:**
- `ndi_ptz_api(lib) -> bool` — declares argtypes/restypes for `NDIlib_recv_ptz_is_supported`, `_ptz_pan_tilt_speed(recv, float, float)`, `_ptz_zoom_speed(recv, float)`, `_ptz_auto_focus(recv)`, `_ptz_recall_preset(recv, int, float)`, `_ptz_store_preset(recv, int)`; False if the library lacks them.
- `class PTZLink(lib, recv)`: `supported() -> bool`, `move(pan, tilt, zoom)`, `stop()`, `focus()`, `recall(n)`, `store(n)`, `close()`; attributes `moving: bool`, `last_move: float`, `last_used: float`. Page convention: pan +1 = right, tilt +1 = up, zoom +1 = in. libndi's pan is +1 = left, so `move` sends `-pan`. Presets 1–9 map to NDI preset `n-1`; recall speed 1.0.
- `clamp_speed(v) -> float` — non-number, NaN or inf → raises `ValueError`; else clamped to −1..1.
- `PTZ_LINKS: dict[name, PTZLink]`, `ptz_link(name, open_recv=ndi_control_recv) -> PTZLink | None`.
- `ndi_control_recv(name) -> recv | None` — `NDIRecvCreate` with `bandwidth = -10` (metadata only), address from `ndi_address`, name `b'Multiview PTZ'`; each link runs a daemon thread calling `NDIlib_recv_capture_v2(recv, None, None, None, 500)` until closed.
- `ptz_tick(now)` — stops links with `moving` and `now - last_move > 1.0`; closes links with `now - last_used > 60`. `ptz_watchdog()` daemon loop calls it every 0.25 s. `ptz_stop_all()` registered with `atexit`.

- [ ] **Step 1: Failing tests** with a `FakeLib` recording calls:
  - `test_move_inverts_pan_and_clamps`: `move(2, -0.5, 0.3)` → calls `pan_tilt_speed(recv, -1.0, -0.5)`, `zoom_speed(recv, 0.3)`; `moving` True.
  - `test_bad_speed_rejected`: `clamp_speed('x')`, `clamp_speed(float('nan'))` raise `ValueError`.
  - `test_stop_zeroes`: after move, `stop()` → `pan_tilt_speed(recv, 0, 0)`, `zoom_speed(recv, 0)`, `moving` False.
  - `test_presets`: `recall(1)` → `recall_preset(recv, 0, 1.0)`; `store(9)` → `store_preset(recv, 8)`; `recall(0)` and `store(10)` raise `ValueError`.
  - `test_watchdog_stops_stale_move`: move at t=0, `ptz_tick(0.5)` no stop, `ptz_tick(1.2)` stops.
  - `test_idle_link_closed`: `ptz_tick(last_used + 61)` removes it from `PTZ_LINKS` and destroys recv.
  - `test_link_reused`: two `ptz_link('A', opener)` calls → opener called once.
- [ ] **Step 2:** `python3 -m unittest tests.test_ptz -v` → FAIL (names undefined).
- [ ] **Step 3:** Implement the interfaces above; one lock around `PTZ_LINKS`.
- [ ] **Step 4:** Tests PASS.
- [ ] **Step 5:** Commit "Add NDI PTZ control links and watchdog".

### Task 2: HTTP endpoints

**Files:** Modify `multiview.py` (`Handler.do_GET`, `Handler.do_POST`, `serve`); Test `tests/test_ptz.py`

**Interfaces:**
- Consumes: Task 1.
- Produces: `ptz_command(src_id, req, link_for=ptz_link) -> (int, dict)`:
  - unknown id → `(404, {'error': ...})`; source not `kind == 'ndi'` → `(400, ...)`; no link → `(503, ...)`; bad op/values → `(400, ...)`.
  - ops: `status` → `{'supported': bool}`; `move {pan, tilt, zoom}`; `stop`; `focus`; `recall {n}`; `store {n}` → `{'ok': True}`.
- `GET /api/ptz?id=` → `ptz_command(id, {'op': 'status'})`. `POST /api/ptz` → body `{id, op, ...}`; replies with the dict directly (not `state()`), status code from the tuple.
- `serve()` starts the `ptz_watchdog` thread.

- [ ] **Step 1: Failing tests:** `test_unknown_source_404`, `test_non_ndi_400` (rtsp source in a temp `STORE`), `test_bad_op_400` (`op: 'explode'`; `move` with `pan: 'x'`; `recall` with `n: 0`), `test_move_reaches_link` (fake `link_for`), `test_status_reports_supported`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** PASS.
- [ ] **Step 5:** Commit "Add /api/ptz".

### Task 3: Page controls

**Files:** Modify `camera-multiview.html`

**Interfaces — Consumes:** `GET /api/ptz?id=`, `POST /api/ptz` via the existing `call()`.

- [ ] **Step 1:** After an NDI tile goes live, ask `api/ptz?id=`; if supported add a `PTZ` button to the tile's label bar (same pattern as `closeButton`, stops click/dblclick propagation). Re-ask on remount.
- [ ] **Step 2:** `selectPtz(t | null)`: one selected tile; class `is-ptz` (accent border); a single shared pad element moved into the selected tile's bottom-right corner. Pad: 3×3 arrow grid (centre = autofocus "AF"), zoom − / +, speed slider 0.1–1 (default 0.5, kept in `localStorage`), preset buttons 1–9 with title "Click to go, Shift-click to save". Pad stops click/dblclick propagation so it never enlarges the tile.
- [ ] **Step 3:** Hold-to-move: `pointerdown` on a direction → send `move` now and every 300 ms with `setPointerCapture`; `pointerup`, `pointercancel`, `lostpointercapture`, window `blur`, `visibilitychange` (hidden), `pagehide` and deselect → clear timer and send `stop` (on `pagehide` use `fetch` with `keepalive: true`).
- [ ] **Step 4:** Keys, inside the existing `keydown` guard (no dialog open, target not INPUT/SELECT/TEXTAREA) and only when a tile is selected: arrows pan/tilt, `+`/`=` and `-` zoom (ignore `e.repeat`; `keyup` of that key stops), digits 1–9 recall, `Esc` deselects before it un-solos. `F` still toggles fullscreen.
- [ ] **Step 5:** Failed command → pad shows "Camera is not answering" for 3 s; removing/hiding the selected tile deselects.
- [ ] **Step 6:** Manual check in the browser pane with the helper on a spare port: PTZ button appears on the four OBSBOT tiles only; typing arrows in the rename box moves nothing; keys with no selection move nothing.
- [ ] **Step 7:** Commit "Add PTZ pad and keys to the multiview page".

### Task 4: Real-camera check

- [ ] **Step 1:** With the user's go-ahead (cameras physically move): on one camera, nudge right 0.3 s at speed 0.3 and confirm direction in the picture; same for up and zoom in. Flip signs in `PTZLink.move` if wrong; update the test.
- [ ] **Step 2:** Start a move and kill the page mid-hold → camera stops within ~1 s.
- [ ] **Step 3:** Store preset 9, move away, recall 9 → returns. If off by one, change the preset mapping and its test.
- [ ] **Step 4:** Commit any fixes.
