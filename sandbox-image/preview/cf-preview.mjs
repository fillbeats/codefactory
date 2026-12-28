#!/usr/bin/env node
// cf-preview: look at a web page the way a user would, inside the sandbox.
//
//   cf-preview http://localhost:3000            desktop (1440x900) and mobile (390x844) screenshots of the first screen
//   cf-preview http://localhost:3000/about --full   also the whole page, scrolled through so scroll animations play
//   cf-preview URL --only mobile --name pricing --wait 3000
//
// Screenshots are JPEGs in /workspace/.cf-previews (outside the repository, so they are never part of the change).
// View them with the file editor's `view` command. The newest ones are shown to the user with the task.
// Also reports what a screenshot can't show: horizontal overflow (and the elements causing it), console errors,
// page errors and failed requests. Uses the system Chromium; WebGL works through software rendering.
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { chromium } from "playwright-core";

const VIEWPORTS = { desktop: { width: 1440, height: 900 }, mobile: { width: 390, height: 844 } };
const FULL_MAX_HEIGHT = 6000;
const SCRIPT_TIMEOUT_MS = 15_000;

// A page script that never returns must not hang cf-preview (and the agent's terminal with it).
function within(promise, what) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`${what} took longer than ${SCRIPT_TIMEOUT_MS / 1000}s`)), SCRIPT_TIMEOUT_MS);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

function parse(argv) {
  // CF_PREVIEWS_DIR: a machine running tasks directly on itself has a folder per task (D-44).
  const opts = { url: null, out: process.env.CF_PREVIEWS_DIR || "/workspace/.cf-previews", name: null, only: null, full: false, wait: 1500 };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--out") opts.out = argv[++i];
    else if (a === "--name") opts.name = argv[++i];
    else if (a === "--only") opts.only = argv[++i];
    else if (a === "--full") opts.full = true;
    else if (a === "--wait") opts.wait = Number(argv[++i]);
    else if (a === "-h" || a === "--help") opts.help = true;
    else if (!opts.url) opts.url = a;
  }
  return opts;
}

function nameFor(url) {
  const path = new URL(url).pathname.replace(/^\/+|\/+$/g, "");
  return (path || "home").replace(/[^A-Za-z0-9._-]+/g, "-").slice(0, 60);
}

const opts = parse(process.argv.slice(2));
if (opts.help || !opts.url || !/^https?:\/\//.test(opts.url) || (opts.only && !(opts.only in VIEWPORTS))) {
  console.log("usage: cf-preview <http://localhost:PORT/path> [--full] [--only desktop|mobile] [--name NAME] [--wait MS]");
  process.exit(opts.help ? 0 : 2);
}
const name = (opts.name || nameFor(opts.url)).replace(/[^A-Za-z0-9._-]+/g, "-");
mkdirSync(opts.out, { recursive: true });

const browser = await chromium.launch({
  executablePath: process.env.CF_PREVIEW_CHROMIUM || "/usr/bin/chromium",
  args: ["--no-sandbox", "--disable-dev-shm-usage", "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"],
});
let failedToLoad = false;
try {
  for (const [label, viewport] of Object.entries(VIEWPORTS)) {
    if (opts.only && opts.only !== label) continue;
    // ignoreHTTPSErrors: a local dev server with a self-signed certificate is still the page to look at.
    const page = await browser.newPage({ viewport, deviceScaleFactor: 1, isMobile: label === "mobile", hasTouch: label === "mobile", ignoreHTTPSErrors: true });
    const problems = [];
    const notes = [];
    page.on("console", (m) => {
      if (m.type() !== "error") return;
      const text = m.text();
      if (!/^Failed to load resource/.test(text)) {
        problems.push(`console error: ${text.slice(0, 200)}`);
        return;
      }
      // Chromium's message doesn't say which resource: its location does.
      const where = m.location()?.url || "";
      if (/\/favicon\.ico(\?|$)/.test(where)) {
        // The browser asks every site for /favicon.ico by itself; the page did not.
        notes.push(`no /favicon.ico (browsers ask for one by themselves; add an icon if you like, it is not an error)`);
        return;
      }
      problems.push(`failed to load ${where.slice(0, 120) || "a resource"} (${text.replace(/^Failed to load resource: /, "").slice(0, 100)})`);
    });
    page.on("pageerror", (e) => problems.push(`page error: ${String(e.message || e).slice(0, 200)}`));
    page.on("requestfailed", (r) => problems.push(`request failed: ${r.url().slice(0, 120)} (${r.failure()?.errorText ?? "?"})`));
    page.on("response", (r) => { if (r.status() >= 400) problems.push(`HTTP ${r.status()}: ${r.url().slice(0, 120)}`); });
    try {
      const response = await page.goto(opts.url, { waitUntil: "load", timeout: 30_000 });
      if (!response || response.status() >= 400) problems.push(`the page answered HTTP ${response ? response.status() : "nothing"}`);
    } catch (e) {
      console.log(`${label}: could not load ${opts.url}: ${String(e.message || e).split("\n")[0]}`);
      failedToLoad = true;
      await page.close();
      continue;
    }
    try {
      await page.waitForTimeout(opts.wait);
      const shot = join(opts.out, `${name}-${label}.jpg`);
      await page.screenshot({ path: shot, type: "jpeg", quality: 70 });
      const files = [shot];
      if (opts.full) {
        const height = await within(page.evaluate(() => document.documentElement.scrollHeight), "measuring the page");
        for (let y = 0; y < Math.min(height, FULL_MAX_HEIGHT); y += viewport.height / 2) {
          await within(page.evaluate((v) => window.scrollTo(0, v), y), "scrolling");
          await page.waitForTimeout(150);
        }
        await within(page.evaluate(() => window.scrollTo(0, 0)), "scrolling");
        await page.waitForTimeout(500);
        const full = join(opts.out, `${name}-${label}-full.jpg`);
        const clipHeight = Math.min(height, FULL_MAX_HEIGHT);
        await page.screenshot({ path: full, type: "jpeg", quality: 60, fullPage: true, clip: { x: 0, y: 0, width: viewport.width, height: clipHeight } });
        files.push(full + (height > FULL_MAX_HEIGHT ? ` (first ${FULL_MAX_HEIGHT}px of ${height})` : ""));
      }
      // Against the device's own width: a phone zooms a too-wide page out to fit, which also widens innerWidth.
      const overflow = await within(page.evaluate((width) => {
        const doc = Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0, window.innerWidth);
        if (doc <= width + 1) return null;
        const wide = [];
        for (const el of document.querySelectorAll("body *")) {
          const r = el.getBoundingClientRect();
          if (r.right > width + 1 && r.width > 0 && getComputedStyle(el).position !== "fixed") {
            const id = el.id ? `#${el.id}` : "";
            const cls = typeof el.className === "string" && el.className.trim() ? "." + el.className.trim().split(/\s+/).slice(0, 2).join(".") : "";
            wide.push(`${el.tagName.toLowerCase()}${id}${cls} (right edge ${Math.round(r.right)}px)`);
            if (wide.length >= 5) break;
          }
        }
        return { doc, width, wide };
      }, viewport.width), "measuring overflow");
      if (overflow) {
        const zoomed = label === "mobile" ? " (a phone shrinks the whole page to fit, so text gets tiny)" : "";
        problems.push(`horizontal overflow: the page is ${overflow.doc}px wide in a ${overflow.width}px viewport${zoomed}; too wide: ${overflow.wide.join(", ") || "?"}`);
      }
      console.log(`${label} (${viewport.width}x${viewport.height}): ${files.join(", ")}`);
      // A failed request is reported by its response (with the URL) and again by Chromium's console: keep one.
      const named = problems.filter((p) => p.startsWith("HTTP ")).map((p) => p.slice(p.indexOf(": ") + 2));
      const unique = [...new Set(problems)].filter((p) => !(p.startsWith("failed to load ") && named.some((u) => p.startsWith(`failed to load ${u}`)))).slice(0, 12);
      console.log(unique.length ? unique.map((p) => `  - ${p}`).join("\n") : "  no problems found (overflow, console errors, failed requests)");
      for (const note of [...new Set(notes)]) console.log(`  note: ${note}`);
    } catch (e) {
      // One viewport going wrong (a script that never returns, a screenshot that fails) must not lose the other.
      console.log(`${label}: could not finish: ${String(e.message || e).split("\n")[0]}`);
      failedToLoad = true;
    }
    await page.close().catch(() => {});
  }
} finally {
  await browser.close();
}
console.log("View each screenshot with the file editor (view <path>) and fix what looks wrong.");
process.exit(failedToLoad ? 1 : 0);
