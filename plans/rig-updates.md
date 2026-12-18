# Rig updates: check and update with one button

- **Status:** built 2026-12-16 (Pages on, Actions source; `github-pages`
  environment allows `main` and `v*` tags). Not yet run for real: the site
  is first published when the workflow reaches `main` (the v0.13 release),
  and rigs on v0.12 or older take that one release by ZIP, since the button
  ships in it. Open: the desk-rig "done when" run below; the controller
  fetching by itself (§4) is not built.
- **Built as:** `src/controller/release_site.py` + `.github/workflows/release-site.yml`
  (newest 3 release tags merged into `origin/main`, 40 MB parts, `latest.json`
  / `index.json` / `<tag>/release.json`); `src/shared/versions.py` + JS twin
  `basic/utils/versions.js`; `hooks/useReleaseCheck.js` (once a day,
  `updates.auto_check`, `updates.release_url`), `basic/utils/releaseDownload.js`,
  `basic/components/ReleaseUpdate/` (Releases box in System → Update, badge
  under the sidebar version); upload takes `expected_sha256` + `tag`
  (`su.check_release_package`); `deploy_update_to_controller {then_modules}`
  (refused during a session); after its restart the controller restages its
  own code and module version sync brings every module onto it
  (`plans/module-version-sync.md`).
  The browser can't hash (no `crypto.subtle` over plain HTTP), so the
  controller checks the SHA-256.
- **Goal:** a user updates their rig to the latest release from the web UI:
  **Check for updates** (or an automatic check), then **Update** with one
  confirmation. Their own PC's internet is enough; the rig needs none. The
  manual ZIP upload stays as the offline fallback.

## What exists

- Chunked upload over Socket.IO (`upload_update_start` / `_chunk`), staged
  package `_UPDATE_ZIP` + meta, roll-out to modules (`deploy_update`), the
  controller's own update with a backup (`deploy_update_to_controller`),
  revert to a backup, `stage_current_version`. UI: the update modal off the
  sidebar.
- The version comes from a `v…` in the ZIP's file name, else
  `src/__version__.py` inside it.
- Today: the user finds the release on GitHub, downloads the ZIP, uploads it.

## What GitHub allows a web page to read (tested 2026-12-16)

| Source | Readable from the browser? |
|---|---|
| `api.github.com` (tags, releases) | yes (`ACAO: *`), but 60 requests/h per IP unauthenticated; a campus IP is shared (20 left when tested) |
| `codeload.github.com` source zip | **no** (ACAO only `render.githubusercontent.com`) |
| release attachments (`release-assets.githubusercontent.com`) | **no** (no ACAO on the final response) |
| `raw.githubusercontent.com` single files | yes, but `main`'s `__version__.py` is one commit behind and `main` lags the tags |
| **GitHub Pages** (`<owner>.github.io/<repo>/…`) | **yes** (`ACAO: *`), no API rate limit |

The latest GitHub *release* is v0.11 while the latest tag is v0.12: releases
aren't made every time, so tags are the truth.

## Design

### 1. Publish each release to GitHub Pages (a workflow)

`.github/workflows/release-package.yml`, on a `v*` tag push:

- refuse unless the tagged commit is on `main` (rigs only ever run `main`);
- build the update package from the tag (`git archive`, the same tree a
  GitHub source ZIP has, with `src/__version__.py` written as the tag);
- publish to Pages, keeping earlier releases:
  - `releases/saviour-<tag>.zip`
  - `releases/latest.json`:
    `{tag, version, date, commit, sha256, size, zip: "saviour-<tag>.zip", notes_url}`
  - `releases/index.json`: every release, newest first.

Needs Pages switched on for the repo (Settings → Pages → Source: GitHub
Actions): a one-off repo setting.

### 2. Check for updates (browser)

- The UI fetches `latest.json` from Pages and compares its tag with the
  controller's running version (`update_info.running_version`).
- **Check for updates** on the update modal / System page; plus an automatic
  check when the UI loads, at most once a day per browser (remembered in
  localStorage, switchable off in controller config, `updates.auto_check`).
- A new release shows as a small badge on the sidebar's version and a line
  in the modal: "v0.13 available (released 2026-12-20) · What's new".
- No internet in the browser: "Couldn't reach GitHub from this computer";
  the manual upload is offered as now.
- Versions: `vX.Y[.Z]` compared numerically. A development build
  (`v0.12-35-g…`, from staging) is newer than its tag: shown as
  "development build", and the release is offered only as an explicit
  switch, never as an "update".

### 3. Update (one button + confirmation)

1. The browser downloads `saviour-<tag>.zip` from Pages (progress bar).
2. It checks the SHA-256 against `latest.json`, then uploads it through the
   existing chunked upload, passing `{expected_sha256, tag}`.
3. The controller checks the hash again and that the package's
   `__version__.py` is the tag, then stages it (meta records
   `source: "github-pages"`).
4. Confirmation modal: what's updated (controller + N modules), that no
   session may be active (refused while one is, as now), the backup that will
   be kept. **Update** then runs the existing controller update and module
   roll-out; the modal follows progress until the controller answers on the
   new version (the page reloads itself).
5. Modules that miss the roll-out converge later through module version sync
   (`plans/module-version-sync.md`): the staged package is the rig's build.

### 4. If the controller has internet itself

Optional, same manifest: the controller fetches `latest.json` and the ZIP
directly (rigs with an uplink, unattended updates later). Same checks.

## Not in scope

- Package signing: deferred by the threat model (LAN is the trust boundary);
  the SHA-256 guards against a broken download, not a hostile one.
- Updating to anything but a release tag on `main`.
- Automatic installs: the check can be automatic, the install never is.

## Tests

- Version comparison (release vs release, dev build vs tag, malformed).
- Controller: upload with a wrong `expected_sha256` or a package whose
  version isn't the tag is refused and nothing is staged.
- Workflow: run on a test tag in a fork (or `workflow_dispatch` dry run)
  producing the ZIP + manifests; a tag not on `main` is refused.
- UI (mock): update available / up to date / offline / dev build; the
  download → upload → confirm flow with a fake Pages server.

## Done when

On the desk rig, from a laptop with internet and the rig without: Check for
updates shows the new release, **Update** installs it on the controller and
every module with one confirmation, and the rig check shows every module on
the new build.
