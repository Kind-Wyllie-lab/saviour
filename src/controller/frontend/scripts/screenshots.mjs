#!/usr/bin/env node
// Screenshot every page and tab of every frontend variant, in mock mode.
//
//   npm run screenshots                         # all five variants
//   npm run screenshots -- --variants habitat --out /tmp/shots
//   npm run screenshots -- --recording --guest  # mock left mid-session, signed out
//
// One `vite --mode mock` per variant (no controller needed), driven by
// playwright-core. The browser is the system Chromium (/usr/bin/chromium on
// the Pis, or CHROMIUM_PATH), so nothing is downloaded. Note: `chromium
// --headless --screenshot` on its own never finishes on this app (the mock's
// timers keep the page busy); driving it over CDP works.
//
// For each variant: sign in (any 4+ char password works in the mock), put the
// mock rig at rest (window.__mockSocket.idle(): no active session, so the
// pages locked while recording open), then click through the sidebar (a
// reload would reset the mock), and on each page click every [role=tab]
// (whole-page shot) and every config-card tab (shot of that card). Settings
// is walked for the controller and one module of each type (--all-devices
// for every module). A page that hides the sidebar (habitat Monitor) is
// left with Escape.
// Writes <out>/<variant>/NNN-<page>[--<tab>].png, report.json (console
// errors, page errors, "[mock] unhandled" events per shot) and index.html.
// Before the tabs, the FLOWS below: Quick setup step by step, New Session, New job and
// each of its job types.

import { spawn } from "node:child_process";
import { existsSync, mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const ALL_VARIANTS = ["basic", "loom", "apa", "habitat", "acoustic_startle"];

// Modals and multi-step views reached from a page, shot after that page's
// tabs. A flow whose first click finds nothing (not on this variant) is
// skipped. Steps:
//   ["click", selector]            click the first visible match
//   ["shoot", suffix?]             whole-page shot
//   ["walk", nextSel, stopText]    shoot, click next, repeat until the next
//                                  button reads stopText (then shoot once more)
//   ["each", itemSel, backSel]     click each match in turn, shoot, go back
//   ["close", selector?]           click selector, else press Escape
//   ["eval", fnSource]             run a function in the page (mock events);
//                                  as the first step, returning false skips
const FLOWS = [
  { page: "settings", name: "quick-setup", steps: [
    ["click", "button.quick-setup-btn"],
    ["walk", ".quick-setup__foot .quick-setup__btn--primary", "Done"],
    ["close"],
  ] },
  { page: "settings", name: "camera-view", steps: [
    // Pick a dual camera in the "Configuring" dropdown (React-controlled).
    ["eval", `() => {
      const sel = document.querySelector("select.settings-device-select");
      const opt = sel && [...sel.options].find(o => /dual_camera|camera/.test(o.value));
      if (!opt) return;
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(sel, opt.value);
      sel.dispatchEvent(new Event("change", { bubbles: true }));
    }`],
    ["click", ".config-card button:has-text('Edit view')"],
    ["shoot"],
    ["click", ".view-editor__mode:has-text('Mode 0')"],
    ["click", ".view-editor__chip:has-text('1:1')"],
    ["click", ".view-editor__chip:has-text('50 %')"],
    ["shoot", "cropped"],
    ["close", ".view-editor button:has-text('Cancel')"],
  ] },
  { page: "settings", name: "dual-camera-limits", steps: [
    // The load-caps chart on a dual camera's card, scrolled into view.
    ["eval", `() => {
      const sel = document.querySelector("select.settings-device-select");
      const opt = sel && [...sel.options].find(o => /dual_camera_\\w+c0$/.test(o.value));
      if (!opt) return false;
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(sel, opt.value);
      sel.dispatchEvent(new Event("change", { bubbles: true }));
    }`],
    ["click", ".config-card :text-is('Image')"],
    ["shoot"],
    ["click", ".camera-view-chart > summary"],
    ["shoot", "chart"],
    ["click", ".camera-view-head__edit"],
    ["shoot", "editor"],
    ["close", ".view-editor button:has-text('Cancel')"],
  ] },
  { page: "settings", name: "dual-camera-reboot", steps: [
    // Camera 1 of the mock dual_camera Pi: the Pi-wide confirm names both.
    ["eval", `() => {
      const sel = document.querySelector("select.settings-device-select");
      const opt = sel && [...sel.options].find(o => /dual_camera_\\w+c1$/.test(o.value));
      if (!opt) return false;
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(sel, opt.value);
      sel.dispatchEvent(new Event("change", { bubbles: true }));
    }`],
    ["click", ".settings-card-titlebar-actions button.action-menu-btn"],
    ["shoot", "menu"],
    ["click", ".actions-modal__item:has-text('Reboot')"],
    ["shoot", "confirm"],
    ["close", ".actions-confirm-modal button:has-text('Cancel')"],
  ] },
  { page: "recording", name: "new-session", steps: [
    ["click", "button:has-text('New Session')"],
    ["shoot"],
    ["close"],
  ] },
  { page: "system", name: "update-progress", steps: [
    // A fleet update mid-way: one module downloading, one installing, one
    // restarting, a dual_camera sibling, one done, one failed.
    ["eval", `() => {
      const s = window.__mockSocket;
      const ids = Object.keys(s.state.modules);
      s.fire("deploy_update_status", { stage: "modules_notified", count: ids.length });
      const p = (id, x) => s.fire("module_update_progress", { module_id: id, ...x });
      const [a, b, c, d, e, f] = ids.filter(i => !/c1$/.test(i));
      const sib = ids.find(i => /c1$/.test(i));
      p(a, { stage: "downloading", pct: 45, bytes: 57e6, total: 126e6 });
      p(b, { stage: "installing" });
      if (c) s.fire("module_update_result", { module_id: c, success: true, output: "Update applied" });
      if (sib) p(sib, { stage: "sibling", output: "Another module process on this Pi is applying the update; this one restarts with it." });
      if (d) p(d, { stage: "retrying", attempt: 1, output: "Download failed (timed out); retrying in 15 s" });
      if (e) s.fire("module_update_result", { module_id: e, success: false, output: "rsync failed: disk full" });
      if (f) p(f, { stage: "unpacking" });
    }`],
    ["shoot"],
    ["close"],
  ] },
  { page: "post-process", name: "new-job", steps: [
    ["click", "button:has-text('New job')"],
    ["shoot"],
    ["each", ".pp-tile:not([disabled])", "button:has-text('Job types')"],
    ["close", ".pp-modal__close"],
  ] },
];

function parseArgs(argv) {
  const opts = {
    variants: ALL_VARIANTS, out: path.join(ROOT, "screenshots-out"),
    recording: false, guest: false, width: 1440, height: 900, settleMs: 1200,
    pages: null, port: 5190, tabs: true, allDevices: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    const next = () => argv[++i];
    if (a === "--variants") opts.variants = next().split(",");
    else if (a === "--out") opts.out = path.resolve(next());
    else if (a === "--recording") opts.recording = true;
    else if (a === "--guest") opts.guest = true;
    else if (a === "--no-tabs") opts.tabs = false;
    else if (a === "--all-devices") opts.allDevices = true;
    else if (a === "--pages") opts.pages = next().toLowerCase().split(",");
    else if (a === "--size") [opts.width, opts.height] = next().split("x").map(Number);
    else if (a === "--settle-ms") opts.settleMs = Number(next());
    else if (a === "--port") opts.port = Number(next());
    else if (a === "-h" || a === "--help") {
      console.log(`usage: screenshots.mjs [--variants a,b] [--out DIR] [--pages name,...]
  [--recording] [--guest] [--no-tabs] [--all-devices] [--size 1440x900] [--settle-ms 1200] [--port 5190]`);
      process.exit(0);
    } else throw new Error(`unknown argument ${a}`);
  }
  return opts;
}

function slug(text) {
  return String(text).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "")
    .slice(0, 40) || "x";
}

function chromiumPath() {
  const candidates = [process.env.CHROMIUM_PATH, "/usr/bin/chromium",
    "/usr/bin/chromium-browser", "/usr/bin/google-chrome"];
  return candidates.find((p) => p && existsSync(p)); // else Playwright's own
}

async function startVite(variant, port) {
  // vite's own entry script run by this node: node_modules/.bin/vite is a
  // shell script, which spawn() can't start on Windows.
  const vite = path.join(ROOT, "node_modules", "vite", "bin", "vite.js");
  const proc = spawn(process.execPath, [vite, "--mode", "mock", "--host", "127.0.0.1", "--port",
    String(port), "--strictPort"], {
    cwd: ROOT, env: { ...process.env, VITE_VARIANT: variant },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let log = "";
  proc.stdout.on("data", (d) => { log += d; });
  proc.stderr.on("data", (d) => { log += d; });
  // localhost, not 127.0.0.1: streams then come from <label>.localhost
  // (streamUrls.mockOrigin), past the browser's 6-per-host limit.
  const url = `http://localhost:${port}/`;
  for (let i = 0; i < 100; i++) {
    if (proc.exitCode !== null) throw new Error(`vite exited:\n${log}`);
    try {
      // Probe the bound address (Node may resolve localhost to ::1).
      if ((await fetch(`http://127.0.0.1:${port}/`)).ok) return { proc, url };
    } catch { /* not up yet */ }
    await new Promise((r) => setTimeout(r, 200));
  }
  proc.kill();
  throw new Error(`vite did not start on ${url}:\n${log}`);
}

async function shootVariant(browser, variant, opts, port) {
  const dir = path.join(opts.out, variant);
  mkdirSync(dir, { recursive: true });
  const { proc, url } = await startVite(variant, port);
  const shots = [];
  let events = [];
  const context = await browser.newContext({
    viewport: { width: opts.width, height: opts.height }, deviceScaleFactor: 1,
  });
  await context.addInitScript(({ guest }) => {
    if (guest) {
      localStorage.removeItem("saviour_admin_password");
      localStorage.setItem("saviour_guest_choice", "true");
    } else {
      localStorage.setItem("saviour_admin_password", "dev");
    }
  }, { guest: opts.guest });
  const page = await context.newPage();
  page.on("console", (m) => {
    const t = m.text();
    if (m.type() === "error") events.push({ kind: "console-error", text: t.slice(0, 500) });
    else if (t.startsWith("[mock] unhandled")) events.push({ kind: "mock-unhandled", text: t });
  });
  page.on("pageerror", (e) => events.push({ kind: "page-error", text: String(e.message).slice(0, 500) }));

  let n = 0;
  const settle = () => page.waitForTimeout(opts.settleMs);
  async function shoot(name, target = page) {
    const file = `${String(++n).padStart(3, "0")}-${name}.png`;
    try {
      await target.screenshot({ path: path.join(dir, file), timeout: 15000 });
      shots.push({ file, name, events });
    } catch (e) {
      shots.push({ file: null, name, events, error: e.message.split("\n")[0] });
    }
    events = [];
  }

  // Config-card tabs: a shot of the card per tab.
  async function shootCardTabs(prefix) {
    const cards = page.locator(".config-card:visible");
    for (let c = 0; c < await cards.count(); c++) {
      const card = cards.nth(c);
      const buttons = card.locator(".config-tab-btn");
      const count = await buttons.count();
      if (!count) {
        await shoot(prefix, card);
        continue;
      }
      for (let b = 0; b < count; b++) {
        const btn = buttons.nth(b);
        const tabLabel = (await btn.textContent())?.trim() || `tab${b}`;
        await btn.click();
        await page.waitForTimeout(300);
        await shoot(`${prefix}--${slug(tabLabel)}`, card);
      }
    }
  }

  const navCovered = () => page.evaluate(() => {
    const nav = document.querySelector(".main-nav");
    if (!nav || !nav.offsetParent) return true;
    const r = nav.getBoundingClientRect();
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + 10);
    return !hit || !nav.contains(hit);
  });

  async function openApp() {
    await page.goto(url, { waitUntil: "domcontentloaded" });
    await page.waitForSelector(".main-nav", { timeout: 20000 });
    await settle();
    if (!opts.recording) {
      await page.evaluate(() => window.__mockSocket?.idle?.());
      await settle();
    }
  }

  async function runFlow(pageName, href, flow) {
    const base = `${pageName}--${flow.name}`;
    for (const [i, [op, a, b]] of flow.steps.entries()) {
      if (op === "click") {
        const el = page.locator(`${a} >> visible=true`).first();
        if (!await el.count()) {
          if (i === 0) return; // flow not on this variant
          events.push({ kind: "page-error", text: `flow ${flow.name}: no ${a}` });
          await shoot(`${base}--missing`);
          break;
        }
        await el.click({ timeout: 8000 });
        await settle();
      } else if (op === "eval") {
        const ok = await page.evaluate(`(${a})()`);
        if (ok === false && i === 0) return; // flow not on this variant
        await settle();
      } else if (op === "shoot") {
        await shoot(a ? `${base}--${a}` : base);
      } else if (op === "walk") {
        for (let step = 1; step <= 25; step++) {
          await shoot(`${base}--${String(step).padStart(2, "0")}`);
          const next = page.locator(`${a} >> visible=true`).first();
          if (!await next.count()) break;
          const label = (await next.textContent())?.trim() || "";
          if (label.startsWith(b)) break;
          await next.click({ timeout: 8000 });
          await settle();
        }
      } else if (op === "each") {
        const items = page.locator(`${a} >> visible=true`);
        const labels = await items.evaluateAll((els) =>
          els.map((e) => (e.querySelector("[class*=title]") || e).textContent.trim()));
        for (const [k, label] of labels.entries()) {
          await page.locator(`${a} >> visible=true`).nth(k).click({ timeout: 8000 });
          await settle();
          await shoot(`${base}--${slug(label)}`);
          const back = page.locator(`${b} >> visible=true`).first();
          if (await back.count()) {
            await back.click({ timeout: 8000 });
            await settle();
          }
        }
      } else if (op === "close") {
        const btn = a ? page.locator(`${a} >> visible=true`).first() : null;
        if (btn && await btn.count()) await btn.click({ timeout: 8000 });
        else await page.keyboard.press("Escape");
        await settle();
      }
    }
    // Still covered (a modal that ignores Escape)? Start again on this page.
    if (await navCovered()) {
      events.push({ kind: "page-error", text: `flow ${flow.name}: modal did not close` });
      await openApp();
      await page.click(`.main-nav a.nav-link[href="${href}"]`);
      await settle();
    }
  }

  try {
    await openApp();
    const nav = await page.$$eval(".main-nav a.nav-link", (as) =>
      as.map((a) => ({ href: a.getAttribute("href"), label: a.textContent.trim() })));
    for (const { href, label } of nav) {
      const name = slug(label);
      if (opts.pages && !opts.pages.includes(name)) continue;
      try {
        await page.click(`.main-nav a.nav-link[href="${href}"]`, { timeout: 8000 });
      } catch (e) {
        // Something covers the nav (a modal?): record what the page shows.
        events.push({ kind: "page-error", text: `nav click: ${e.message.split("\n")[0]}` });
        await shoot(`${name}--blocked`);
        continue;
      }
      await settle();
      await shoot(name);
      if (await navCovered()) {
        await page.keyboard.press("Escape");
        await settle();
        continue;
      }
      for (const flow of FLOWS.filter((f) => f.page === name)) {
        await runFlow(name, href, flow);
      }
      if (!opts.tabs) continue;

      // Page-level tab strips (System, Gates, ...): whole-page shot per tab.
      const tabs = page.locator("[role=tab]:visible");
      for (let i = 0; i < await tabs.count(); i++) {
        const tab = tabs.nth(i);
        const tabLabel = (await tab.textContent())?.trim() || `tab${i}`;
        if ((await tab.getAttribute("aria-selected")) === "true" && i === 0) continue;
        await tab.click();
        await settle();
        await shoot(`${name}--${slug(tabLabel)}`);
      }
      // Settings: every device in the "Configuring" dropdown, then its card.
      const select = page.locator("select.settings-device-select");
      if (await select.count()) {
        const options = await select.locator("option").evaluateAll((os, all) => {
          const seen = new Set();
          return os.filter((o) => {
            const group = o.parentElement.tagName === "OPTGROUP" ? o.parentElement.label : o.value;
            if (!all && seen.has(group)) return false;
            seen.add(group);
            return true;
          }).map((o) => ({ value: o.value, label: o.textContent.trim() }));
        }, opts.allDevices);
        for (const opt of options) {
          await select.selectOption(opt.value);
          await settle();
          await shootCardTabs(`${name}--${slug(opt.label)}`);
        }
      } else {
        await shootCardTabs(name);
      }
    }
  } finally {
    await context.close();
    proc.kill();
  }
  return shots;
}

function writeIndex(out, report) {
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const sections = Object.entries(report).map(([variant, shots]) => `
<h2>${esc(variant)}</h2><div class="grid">${shots.map((s) => `
<figure>${s.file ? `<a href="${variant}/${s.file}"><img src="${variant}/${s.file}" loading="lazy"></a>`
    : `<div class="err">${esc(s.error)}</div>`}
<figcaption>${esc(s.name)}${s.events.length ? `<ul>${s.events.map((e) =>
      `<li class="${e.kind}">${esc(e.kind)}: ${esc(e.text)}</li>`).join("")}</ul>` : ""}</figcaption>
</figure>`).join("")}</div>`).join("");
  writeFileSync(path.join(out, "index.html"), `<!DOCTYPE html><meta charset="utf-8">
<title>SAVIOUR UI screenshots</title><style>
body{font:14px system-ui;margin:20px;background:#f4f4f4}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:14px}
figure{margin:0;background:#fff;padding:8px;border-radius:6px}
img{width:100%;border:1px solid #ddd}figcaption{font-weight:600;margin-top:4px}
ul{font-weight:400;font-size:12px;margin:4px 0;padding-left:16px}
.page-error,.console-error{color:#b00}.mock-unhandled{color:#777}.err{color:#b00}
</style><h1>SAVIOUR UI screenshots</h1><p>${new Date().toISOString()}</p>${sections}`);
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  mkdirSync(opts.out, { recursive: true });
  const browser = await chromium.launch({
    executablePath: chromiumPath(), args: ["--no-sandbox", "--disable-gpu"],
  });
  const report = {};
  let failed = false;
  try {
    for (const [i, variant] of opts.variants.entries()) {
      process.stdout.write(`${variant}: `);
      try {
        report[variant] = await shootVariant(browser, variant, opts, opts.port + i);
        const errs = report[variant].filter((s) => s.error || s.events.some(
          (e) => e.kind !== "mock-unhandled")).length;
        console.log(`${report[variant].length} shots, ${errs} with errors`);
      } catch (e) {
        failed = true;
        report[variant] = [{ file: null, name: "variant", events: [], error: e.message }];
        console.log(`FAILED: ${e.message.split("\n")[0]}`);
      }
    }
  } finally {
    await browser.close();
  }
  writeFileSync(path.join(opts.out, "report.json"), JSON.stringify(report, null, 2));
  writeIndex(opts.out, report);
  console.log(`index: ${path.join(opts.out, "index.html")}`);
  process.exit(failed ? 1 : 0);
}

main();
