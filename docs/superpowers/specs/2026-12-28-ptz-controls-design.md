# PTZ controls in the multiview page — design

## Intent
Move the PTZ cameras from the multiview page, so a shoot can be run from one
screen without a separate control app. Controls must be quick to reach and
hard to trigger by accident; a camera must never be left drifting.

## Goals
- Pan, tilt, zoom, autofocus and presets 1–9 for every NDI camera that reports
  PTZ support (today: three OBSBOT Tail 2 and one Tail Air).
- No extra setup on the cameras and no logins.

## Non-goals
- PTZ for RTSP/ONVIF cameras, USB cameras and capture devices.
- Manual focus, exposure, white balance, tracking modes.

## Anti-goals
- A camera that keeps moving after the operator lets go, for any reason.
- Keys or clicks that move a camera when none was deliberately selected.

## Constraints
- Python standard library only; the helper keeps listening on 127.0.0.1 only.
- Changes go through POST with the existing origin / X-Multiview checks.

## Approaches
1. **NDI PTZ (chosen).** The helper already loads libndi; all four cameras
   answered `NDIlib_recv_ptz_is_supported` = true. Nothing to configure.
2. VISCA over IP. Works on these cameras but must be switched on per camera
   and needs each camera's address and port kept in settings.
3. ONVIF PTZ. The helper speaks ONVIF, but these cameras were not found by
   ONVIF discovery and it would need logins.
Chosen: 1, because it needs no setup and rides on what the helper already does.

## Design
**Helper**
- One small control connection per camera (NDI receiver at metadata-only
  bandwidth, no video), opened on first use, kept in a table, closed after
  60 s without use. A thread per connection keeps reading it so the camera's
  PTZ-supported flag arrives.
- `GET /api/ptz?id=<source>` → `{supported: bool}`.
- `POST /api/ptz` `{id, op, ...}` with ops: `move {pan, tilt, zoom}` (each
  −1..1), `stop`, `focus` (autofocus), `recall {n}`, `store {n}` (n 1–9, sent
  to the camera as preset n−1... kept as n if the camera is 1-based; builder's
  call after trying it).
- Watchdog: a camera that is moving and has had no `move` for 1 s is sent
  zero speeds by the helper. All moving cameras are stopped when the helper exits.

**Page**
- A PTZ button on each NDI tile whose camera reports support.
- Clicking it selects that camera: highlighted border, and a compact pad over
  the tile's corner: eight-way arrows, zoom in/out, speed slider, autofocus,
  presets 1–9 (click recalls, Shift-click stores).
- Hold-to-move: while held, the page re-sends `move` about every 300 ms;
  release, pointer leaving, window blur, page hide or deselect sends `stop`.
- With a camera selected: arrow keys pan/tilt, `+`/`-` zoom, digits recall
  presets, `Esc` deselects (before it leaves the enlarged view). Keys do
  nothing when no camera is selected or a dialog/input has focus.
- One camera selected at a time. Double-click to enlarge is unchanged, and
  the pad works in both views.

## Left to the builder
Pad styling to match the page, exact speeds, pan/tilt sign per camera
convention (verify on a real camera with a tiny nudge).
