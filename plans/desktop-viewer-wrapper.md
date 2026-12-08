# Desktop viewer: a capture-protected window around the web UI

- **Status:** proposed
- **Created:** 2026-11-30
- **Owner:** ascottg
- **CLAUDE.md ref:** "Open work → Security" (module MJPEG stream unauthenticated,
  `plans/mjpeg-stream-auth.md`); the camera-frame export concern below.

## Why

We are legally required to keep imagery of animals and researchers inside the
university network. A colleague's Edge offered **Visual Search** on a live
camera stream: one click uploads the frame to Bing. Since 2026-11-30 the web UI
draws frames on a `<canvas>` (`StreamImage`) and the Save frame button no
longer looks like Edge's, which removes the easy hover/right-click paths, but a
web page can't stop the browser or the OS from capturing what it shows:
Edge's Copilot sidebar, Google Lens region search, Snipping Tool (and its
visual search), Windows Recall, Teams screen share. A page can't even detect
them (a "black out when unfocused" option was built and dropped the same day:
it stopped none of these and made the UI worse).

The real controls today are browser policy on managed machines (Edge
`VisualSearchEnabled`, Copilot page-context, Chrome Lens policies) and keeping
viewing machines off the internet. This plan is for when that isn't enough:
viewing machines we can't fully manage (personal laptops over Tailscale,
visitors), or IT can't promise the policies stay applied.

## What a desktop window adds that a page can't

1. **OS capture exclusion.** A native window can ask the OS to leave it out of
   screen capture: Windows `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`,
   macOS `NSWindow.sharingType = none`. Electron exposes both as
   `win.setContentProtection(true)`; Tauri 2 as `set_content_protected`.
   Screenshots, Snipping Tool, screen recording, Teams/Zoom share, Recall and
   Copilot Vision then see a black rectangle where the window is.
2. **No browser features to misuse.** An embedded engine has none of Edge's
   or Chrome's own UI: no Visual Search button, no Copilot or Gemini sidebar,
   no Lens, no "Search image" menu, no extensions, no sync of history to a
   Microsoft or Google account, and (by default) no right-click menu at all.
3. **One place to enforce rules.** Where the window may navigate, what it may
   download, whether it may print, all fixed in the shell rather than in each
   machine's browser settings.

### What it does not do

- Stop a phone camera, or capture software written to defeat the flag (it is
  an OS honour system for well-behaved capture APIs, not DRM). In our threat
  model (LAN users are trusted; we guard against accidental export) that's
  acceptable, and the plan says so to users and to the DPO.
- Protect anything on **Linux** (X11 / Wayland have no equivalent).
- Protect footage once it leaves the window: Save frame downloads, session
  downloads, exported recordings on the share / NAS, NWB files, diagnostics
  bundles. Those carry far more footage than a live view and need their own
  controls (out of scope here; see "Related").
- Help while the plain web UI can still show live video: any browser can open
  `http://<module>:8080/video_feed` with no login today. Phase 3 (making the
  app the only live viewer) depends on `plans/mjpeg-stream-auth.md`.

## Shape

A **thin shell** that loads the controller's existing web UI. No second
frontend.

- The window loads `http://<controller>:5000/` (the same page browsers get).
  The UI, its version and its updates stay owned by the controller; the shell
  only changes when its own rules change. A bundled copy of the frontend was
  considered and rejected: `socket.jsx` connects to
  `window.location.hostname:5000`, a bundle would drift from the controller
  it talks to, and every SAVIOUR release would need a desktop release.
- **Rig picker** on first start: a list of rig URLs (LAN `http://10.0.0.1:5000`,
  or a tailnet name), stored locally; switching rigs reloads the window.
- The page learns it's inside the shell from a small preload bridge,
  `window.saviourDesktop = { version, captureProtected }` (exposed with
  `contextBridge`; no Node access in the page). The frontend uses it only to
  show a "capture protected" mark and, in phase 3, to request stream tokens.

## Engine choice

| | Electron | Tauri 2 |
|---|---|---|
| Capture exclusion | `setContentProtection` (mature, Windows + macOS) | `set_content_protected` (Windows + macOS) |
| Engine on Windows | its own Chromium, no Google services | **WebView2 = the Edge engine** |
| Edge features inside? | none | expected none (WebView2 has no browser UI), **must verify** that no Visual Search / Copilot hook reaches a WebView2 host |
| Size | ~100 MB | ~5-10 MB |
| Security updates | we must rebuild for every Chromium security release (a stale shell is a liability) | WebView2 is updated by Windows / IT with Edge |
| Packaging for IT | MSI / MSIX via electron-builder | MSI via the Tauri bundler |
| Our skills | JavaScript only | Rust for the shell (small) |

**Recommendation: decide in the phase 0 spike, leaning Tauri.** Tauri's
WebView2 is patched by Windows Update alongside Edge, which removes the
biggest ongoing cost of Electron (rebuilding and redistributing for each
Chromium CVE), and the shell is small enough that the Rust is not a burden.
Pick Electron instead if the spike finds any Edge feature reaching WebView2,
or `set_content_protected` misbehaving.

## Rules the shell enforces

- **Capture protection on every window**, including fullscreen and any child
  window; refuse to open a window that can't be protected. Show a visible
  "capture protected" mark; on Linux, or if the OS call fails, show a warning
  bar instead ("screen capture is NOT blocked on this computer").
- **Navigation lock:** the main window may only load the chosen rig's origin;
  sub-resources only from that origin and the rig's module addresses (streams
  and snapshots on `:8080-8083`). Everything else is blocked, including
  `window.open` to outside sites (open documentation links in the system
  browser only from an allowlist, or not at all).
- **No right-click menu, no print / print-to-PDF, no "save page", devtools off**
  in release builds (on behind a command-line flag for us).
- **Downloads** (Save frame, session files, reports) go through one handler:
  always ask where to save, and warn when the chosen folder is inside a
  OneDrive / Dropbox / Google Drive sync root ("this folder uploads to the
  cloud"). The UI's own download code is unchanged.
- **No phoning home:** no auto-updater contacting a public server, no crash
  report upload, no telemetry. Updates are pushed by IT (Intune) or installed
  by hand.
- Standard hardening: `contextIsolation`, `sandbox`, no `nodeIntegration`
  (Electron), or a minimal capability allowlist (Tauri).

## Phases

### Phase 0: spike (1-2 days)

Both engines, a bare shell loading the desk rig, on a uni-managed Windows PC
and a Mac. Check, for each:

- Streams play at full rate on the basic dashboard (16 habitat tiles too);
  Save frame and session downloads work; fullscreen works.
- PrintScreen, Win+Shift+S (Snipping Tool, incl. its visual search), the Xbox
  Game Bar recorder, Teams screen share, OBS, Copilot Vision, and Recall (on a
  Copilot+ PC if one is available) all show black for the window, on one and
  on two monitors.
- What a **Remote Desktop / VNC** viewer sees (unknown; matters for remote
  rig checks).
- No Visual Search, Copilot, Lens or right-click image tools anywhere.
- Install without admin rights? (decides how IT has to deploy it).

Output: a short results table in this file and the engine decision.

### Phase 1: usable shell (3-5 days)

Rig picker, preload bridge, the rules above, protected-mark / warning bar,
icons, a signed Windows installer. `desktop/` directory in this repo; a CI job
builds the installer as an artifact. Frontend: show the protected mark when
`window.saviourDesktop.captureProtected`.

### Phase 2: deploy with IT (calendar time, little code)

Code-signing certificate (university's, via IT) or IT repackaging; Intune
deployment to the lab PCs; a one-page user guide (`docs/readthedocs/`); a note
for the DPO describing what it blocks and what it doesn't.

### Phase 3: make the app the only live viewer (needs stream auth)

Depends on `plans/mjpeg-stream-auth.md` option A (stream tokens).

- Controller config `privacy.live_view: "any" | "desktop_only"` (default
  `any`).
- With `desktop_only`, the controller mints stream tokens only for sockets
  that identify as the desktop shell (`auth.client = "desktop"` at connect,
  sent by the preload bridge), and modules refuse stream / snapshot requests
  without a valid token.
- In a browser, every `StreamImage` shows "Live view is available in the
  SAVIOUR desktop app" instead; the rest of the UI (sessions, config,
  post-processing) works as before.
- This identification is spoofable by someone who sets out to (a browser
  extension could send the same flag). That matches the threat model:
  it stops accidental viewing in a browser, not a malicious LAN user. Say so
  in the setting's hint.

### Later

macOS signed + notarised build if Macs view rigs; a Linux build that warns
it can't block capture.

## Acceptance

- On a managed Windows PC: PrintScreen, Snipping Tool, Teams share and OBS
  capture the desktop app's window as black; the same page in Edge is visible
  to all of them (the control).
- No Visual Search / Copilot / Lens affordance anywhere in the app.
- The window cannot be navigated to any origin but the rig (tested by a
  crafted link in a session note).
- A download into a OneDrive-synced folder warns first.
- Wireshark on the viewing PC during a session: the app talks only to the rig
  (no Microsoft / Google / update endpoints).
- Phase 3: with `desktop_only`, a browser shows no live video and
  `curl http://<module>:8080/video_feed` gets `401`; the app shows streams.

## Open questions

- Will IT sign and deploy an in-house app, and how long does that take?
- RDP/VNC behaviour with capture exclusion (phase 0).
- Should Save frame be disabled entirely in `desktop_only` rigs, or allowed
  only to a local non-synced folder?
- Who rebuilds and redeploys the shell after a security release (Electron),
  and how fast?

## Related

- `plans/mjpeg-stream-auth.md`: prerequisite for phase 3.
- `plans/remote-access-auth-hardening.md`: web UI auth, CORS.
- Export-side controls (recordings on the share / NAS, downloads, NWB,
  diagnostics bundles) are not covered by any plan yet: worth one of their
  own if the data-protection review asks.
