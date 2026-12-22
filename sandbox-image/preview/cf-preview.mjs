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

function parse(argv) {
  const opts = { url: null, out: "/workspace/.cf-previews", name: null, only: null, full: false, wait: 1500 };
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
if (opts.help || !opts.url || !/^https?:\/\//.test(opts.url)) {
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
    const page = await browser.newPage({ viewport, deviceScaleFactor: 1, isMobile: label === "mobile", hasTouch: label === "mobile" });
    const problems = [];
    page.on("console", (m) => { if (m.type() === "error") problems.push(`console error: ${m.text().slice(0, 200)}`); });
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
    await page.waitForTimeout(opts.wait);
    const shot = join(opts.out, `${name}-${label}.jpg`);
    await page.screenshot({ path: shot, type: "jpeg", quality: 70 });
    const files = [shot];
    if (opts.full) {
      const height = await page.evaluate(() => document.documentElement.scrollHeight);
      for (let y = 0; y < Math.min(height, FULL_MAX_HEIGHT); y += viewport.height / 2) {
        await page.evaluate((v) => window.scrollTo(0, v), y);
        await page.waitForTimeout(150);
      }
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.waitForTimeout(500);
      const full = join(opts.out, `${name}-${label}-full.jpg`);
      const clipHeight = Math.min(height, FULL_MAX_HEIGHT);
      await page.screenshot({ path: full, type: "jpeg", quality: 60, fullPage: true, clip: { x: 0, y: 0, width: viewport.width, height: clipHeight } });
      files.push(full + (height > FULL_MAX_HEIGHT ? ` (first ${FULL_MAX_HEIGHT}px of ${height})` : ""));
    }
    // Against the device's own width: a phone zooms a too-wide page out to fit, which also widens innerWidth.
    const overflow = await page.evaluate((width) => {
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
    }, viewport.width);
    if (overflow) {
      const zoomed = label === "mobile" ? " (a phone shrinks the whole page to fit, so text gets tiny)" : "";
      problems.push(`horizontal overflow: the page is ${overflow.doc}px wide in a ${overflow.width}px viewport${zoomed}; too wide: ${overflow.wide.join(", ") || "?"}`);
    }
    console.log(`${label} (${viewport.width}x${viewport.height}): ${files.join(", ")}`);
    const unique = [...new Set(problems)].slice(0, 12);
    console.log(unique.length ? unique.map((p) => `  - ${p}`).join("\n") : "  no problems found (overflow, console errors, failed requests)");
    await page.close();
  }
} finally {
  await browser.close();
}
console.log("View each screenshot with the file editor (view <path>) and fix what looks wrong.");
process.exit(failedToLoad ? 1 : 0);
