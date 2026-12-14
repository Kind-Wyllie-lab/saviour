# Rig templates: one frontend build, variants as data

Status: proposed 2026-12-11, nothing built. Pairs with
`plans/event-triggers.md` (v0.13); best done after it.

Part of the new rig kit (`plans/new-rig-kit.md`).

## Today

- Five frontend variants (basic / apa / loom / habitat / acoustic_startle)
  chosen at **build time** (`VITE_VARIANT`, written by `saviour-config`).
  Switching a rig's type means rebuilding; CI builds all five.
- Each variant is an `App.jsx` (~70-130 lines) choosing a sidebar and routes,
  plus its own dashboard page and widgets: ~4,200 lines in total, most of it
  widgets (`APACommands`, `HabitatLiveMap`, `HabitatLivestreamGrid`, the
  mic strip, lighting widget, Loom timer and stage context) and a few real
  pages (habitat **Gates** 600+ lines, Loom **Recording**).
- `basic` already has a drag/resize **dashboard builder**: tiles on a canvas,
  views saved on the controller (`dashboard_views.py`, one JSON per view, a
  default view), widget types `stream`, `health`, `module-list`, `protocol`.

## The proposal

A **rig template** is a file, not a build:

```json
{"template": "apa", "version": 1, "name": "Active place avoidance",
 "pages": ["dashboard", "recording", "protocols", "settings", "system",
           "storage", "post-process"],
 "dashboard_views": [{"name": "APA", "widgets": [...], "layout": {...}}],
 "rig_expected": [...], "protocols": ["APA acquisition"], "theme": "..."}
```

One frontend build contains every page and widget; the controller says which
template is active (`rig.template` in controller config) and the app builds
its sidebar, routes and default dashboard from it. The five variants become
five shipped templates; a lab makes its own by arranging the dashboard,
then **Save as template** / export / import.

## Worth it? Yes, mostly for the same reason as event triggers

- **Adoption**: a lab with a rig we've never seen gets a tailored UI by
  arranging widgets and sharing a file, not by writing a React variant and
  rebuilding. Combined with protocols and rules, a "rig" becomes data a lab
  can publish alongside a paper: expected hardware + protocol + rules + UI.
- **Mixed rigs**: APA plus ephys, Loom plus sound, habitat boxes with a
  startle speaker; today you pick one variant and lose the other's UI.
- **Less to maintain**: one build (no rebuild on switching, CI 5 → 1), no
  more `apa/App.jsx` copies drifting from `basic/App.jsx` (they already
  differ in which modals and banners they mount).

## Where I'd push back

1. **Not everything is a dashboard tile.** The habitat Gates mapping run
   and Loom's Recording page are workflows, not widgets. A template
   *chooses* pages, it doesn't build them; pages stay code, registered by
   name. The builder arranges dashboard widgets only.
2. **Variant widgets have to become generic first, or this just moves the
   one-offs around.** `APACommands` hard-codes shock mode/arming; after
   `event-triggers.md` it's "rule status + action buttons for module X".
   The habitat map is genuinely its own widget, and that's fine: a widget
   can be specific, as long as it's configured by props (which module,
   which zone) rather than by which build it's in. So: event triggers
   first, templates second.
3. **Safety-relevant widgets mustn't be droppable by accident.** An APA
   rig without the shock state / disarm control on screen is a bad day. A
   template can mark widgets **required** (can't be removed from that
   template's views, only moved) and the rig check flags a template whose
   required modules are missing.
4. **Shared state between widgets.** Loom's `LoomStageContext` and APA's
   `shockState.js` are providers the variant mounts around everything. In a
   template they're mounted when a widget or page that needs them is on
   screen (each widget declares its providers), not always.
5. **Bundle size** on the controller Pi: lazy-load (`React.lazy`) every page
   and variant widget, so a basic rig doesn't download the habitat map.
6. **Don't build a general page builder.** Dashboard arrangement + page
   choice + a few settings covers the variants. Free-form page building is
   a big UI project for little gain.

## Phases

1. **Widget registry**: every variant widget becomes a dashboard widget type
   (props: module ids, zone, etc.), available in every build; the basic
   dashboard can place them. No variant removed yet.
2. **Runtime template**: one build; `rig.template` on the controller picks
   pages, sidebar, default views, providers; the five variants re-expressed
   as shipped templates and screenshot-compared against today's builds
   (`npm run screenshots`, all five) before `VITE_VARIANT` goes.
   `saviour-config` sets `rig.template` instead of building.
3. **Save as template / export / import**, required widgets, rig check on
   the template's modules; the Quick setup's "rig type" step picks a
   template.
4. Later: templates bundling protocols and rules (after event triggers),
   a public gallery of lab templates in the docs.

## Open questions

- Is a template per rig enough, or per user (different operators wanting
  different dashboards on one rig)? Views are already per controller, not
  per browser; probably keep it so.
- Guest vs admin: should guests be limited to the template's views (no
  rearranging)? Likely yes, matching today's guest/admin split.
