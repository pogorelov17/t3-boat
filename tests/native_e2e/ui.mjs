// Headless Chrome driver for the end-to-end test's coordinator UI (test harness only).
//   node ui.mjs pair <pairingUrlFile>
//   node ui.mjs answer <threadUrl> <placeholder> <valueFile> <png>   fill and save the first open secret card
//   node ui.mjs row <parentUrl> <rowText> <png> [waitText]          click a subagent row, screenshot the child
//   node ui.mjs shot <url> <png> [waitText]
//   node ui.mjs text <url>
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
const require = createRequire((process.env.T3_RUNTIME || process.env.HOME + "/.t3/runtime/versions/0.1.11") + "/node_modules/");
const { chromium } = require("playwright-core");
const [cmd, ...a] = process.argv.slice(2);
const profile = process.env.NWT_CHROME_PROFILE || "/tmp/nwt-chrome-profile";
const ctx = await chromium.launchPersistentContext(profile, {
  executablePath: "/usr/bin/google-chrome", headless: true, viewport: { width: 1440, height: 960 },
  args: ["--no-first-run", "--disable-sync"] });
const page = ctx.pages()[0] || await ctx.newPage();
const settle = async (ms = 2500) => { await page.waitForLoadState("networkidle", { timeout: 15000 }).catch(() => {}); await page.waitForTimeout(ms); };
const dismiss = async () => { for (const b of await page.getByRole("button", { name: /^(Dismiss|Close)/i }).all()) await b.click({ timeout: 1000 }).catch(() => {}); };
try {
  if (cmd === "pair") { await page.goto(readFileSync(a[0], "utf8").trim()); await settle(5000); console.log("paired:", !/pair/i.test(page.url())); }
  if (cmd === "shot") { await page.goto(a[0]); await settle(4000); if (a[2]) await page.getByText(a[2]).first().waitFor({ timeout: 60000 }).catch(() => console.log("not visible:", a[2])); await page.screenshot({ path: a[1] }); console.log("saved", a[1]); }
  if (cmd === "text") { await page.goto(a[0]); await settle(4000); console.log((await page.innerText("body")).slice(0, 8000)); }
  if (cmd === "answer") {
    await page.goto(a[0]); await settle(4000); await dismiss();
    const field = page.getByPlaceholder(a[1]).first();
    await field.waitFor({ timeout: 120000 });
    await field.fill(readFileSync(a[2], "utf8").trim());
    await page.getByRole("button", { name: /^(Save|Submit|Send)/ }).first().click({ timeout: 10000 });
    await settle(5000); await page.screenshot({ path: a[3] }); console.log("answered");
  }
  if (cmd === "row") {
    await page.goto(a[0]); await settle(4000); await dismiss();
    const prev = page.getByRole("button", { name: /Previous agents/ }).first();
    if (await prev.count()) { await prev.click().catch(() => {}); await settle(1500); }
    const row = page.getByText(a[1], { exact: true }).first();
    console.log("row visible:", await row.isVisible().catch(() => false));
    await row.click({ timeout: 20000 });
    await settle(5000);
    if (a[3]) console.log("child shows", JSON.stringify(a[3]) + ":", await page.getByText(new RegExp(a[3])).first().waitFor({ timeout: 60000 }).then(() => true).catch(() => false));
    console.log("url after row click:", page.url());
    await page.screenshot({ path: a[2] });
    const body = await page.innerText("body");
    for (const l of body.split("\n")) if (/E2E_DONE|secret|Saved|Subagent of|host=|Boat bx_|error|unavailable/i.test(l)) console.log("  |", l.slice(0, 220));
  }
} catch (e) { console.log("ERR", String(e).slice(0, 600)); await page.screenshot({ path: "/tmp/nwt-ui-error.png" }).catch(() => {}); }
await ctx.close();
