// Dashboard card registry: the shared cards plus the build's variant's own
// (virtual:variant-cards → src/<variant>/dashboardCards.jsx, resolved in
// vite.config.js), and the variant's ready-made views. Card types must be
// listed in src/shared/dashboard_cards.json, which the controller validates
// saved views against; one that isn't is left out (with a warning) rather
// than offered and then refused on save.
import shared from "@saviour-shared/dashboard_cards.json";
import variant from "virtual:variant-cards";
import { BASE_CARDS } from "./cards";

export const CARDS = [...BASE_CARDS, ...(variant.cards ?? [])]
  .filter((c) => {
    if (c.type in shared.cards) return true;
    console.warn(`Dashboard card "${c.type}" is not in src/shared/dashboard_cards.json; left out`);
    return false;
  })
  .map((c) => ({ place: "column", label: shared.cards[c.type], ...c }));

export const CARD_BY_TYPE = Object.fromEntries(CARDS.map((c) => [c.type, c]));

// Ready-made views: { key, name, isDefault?, widgets(ctx) → [widget],
// layout?(ctx, { width, height }, widgets) → { [widgetId]: {x, y, width, height?} } }.
// ctx = { moduleList, audioLevels }. Never saved; "Save as view…" copies one.
export const READY_VIEWS = variant.readyViews ?? [];
