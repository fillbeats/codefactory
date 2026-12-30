// What a person does on Superfill's pages for their machines, in a real browser (Chromium of the sandbox image).
// browser.mjs <what> <session token or ""> [words]: does it, prints one JSON line with what the page then says.
import { chromium } from "/usr/local/lib/codefactory-preview/node_modules/playwright-core/index.mjs";
const SITE = "http://localhost:3000";
const [what, token, word = "", other = ""] = process.argv.slice(2);
const phone = what.endsWith("-on-a-phone");
const browser = await chromium.launch({ executablePath: "/usr/bin/chromium", args: ["--no-sandbox"] });
const context = await browser.newContext({ viewport: phone ? { width: 390, height: 844 } : { width: 1280, height: 900 }, deviceScaleFactor: phone ? 2 : 1 });
if (token) await context.addCookies([{ name: "sf_session", value: token, domain: "localhost", path: "/", httpOnly: true, sameSite: "Lax" }]);
const page = await context.newPage();
page.setDefaultTimeout(20_000);
const errors = [];
let ran = false; // markup in a machine's name that became code
await context.exposeFunction("cfRan", () => (ran = true));
page.on("pageerror", (e) => errors.push(String(e).slice(0, 200)));
page.on("console", (m) => m.type() === "error" && !/HMR|WebSocket|webpack|React DevTools/.test(m.text()) && errors.push(m.text().slice(0, 200)));
const text = async () => (await page.locator("body").innerText()).replace(/\s+/g, " ");
const shot = (name) => page.screenshot({ path: `/tmp/shots/${name}.png`, fullPage: false });
const machines = async () => {
  await page.goto(`${SITE}/?plugin=code-factory`, { waitUntil: "load" });
  await page.getByText("Add a machine").first().waitFor();
};
const row = (name) => page.locator(".mem.conn", { has: page.getByText(name, { exact: true }) });
let said = "";
try {
  if (what.startsWith("look")) { // word: a login's code
    await page.goto(`${SITE}/cli/activate?code=${word}`, { waitUntil: "load" });
    await page.getByRole("button", { name: token ? /^(Approve|Continue)$/ : /sign in|continue|log in/i }).first().waitFor();
    await page.waitForTimeout(500);
  } else if (what === "approve" || what === "deny") {
    await page.goto(`${SITE}/cli/activate`, { waitUntil: "load" });
    await page.locator("input.cli-code").fill(word.toLowerCase()); // as someone types it
    await page.getByRole("button", { name: "Continue" }).click();
    await page.getByRole("button", { name: what === "approve" ? "Approve" : "Deny" }).click();
    await page.getByText(what === "approve" ? "Machine added" : "Login denied").waitFor();
  } else if (what.startsWith("machines")) { // word: a machine's name
    await machines();
    if (word) await row(word).first().scrollIntoViewIfNeeded();
    said = word ? (await row(word).first().innerText()).replace(/\s+/g, " ") : "";
  } else if (what === "do-not-revoke-on-a-phone") { // asks, and thinks better of it
    await machines();
    await row(word).getByRole("button", { name: "Revoke" }).click();
    const question = page.getByRole("alertdialog");
    await question.waitFor();
    await question.evaluate((e) => e.closest(".mem").scrollIntoView({ block: "center" }));
    await shot("revoke-question-phone");
    await question.getByRole("button", { name: "Cancel" }).click();
    await question.waitFor({ state: "detached" });
    said = (await row(word).first().innerText()).replace(/\s+/g, " ");
  } else if (what === "revoke") {
    await machines();
    await row(word).getByRole("button", { name: "Revoke" }).click();
    await page.getByRole("alertdialog").waitFor();
    await shot("revoke-question");
    await page.getByRole("alertdialog").getByRole("button", { name: "Revoke" }).click();
    await row(word).getByText(/^revoked$/i).waitFor();
    said = (await row(word).first().innerText()).replace(/\s+/g, " ");
  } else if (what === "commands") { // what the page tells people to type, line by line
    await machines();
    said = JSON.stringify((await page.locator(".mc-code pre code").allTextContents()).map((block) => block.split("\n")));
  } else throw new Error(`what is ${what}?`);
  said ||= await text();
} catch (error) {
  said = `NOT DONE: ${String(error).slice(0, 300)} | ${(await text().catch(() => "")).slice(0, 600)}`;
}
await shot(other || what);
const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
console.log(JSON.stringify({ said, errors, ran, wide }));
await browser.close();
