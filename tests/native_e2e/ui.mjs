// Headless Chrome driver for the end-to-end test's coordinator UI (test harness only).
//   node ui.mjs pair <pairingUrlFile>
//   node ui.mjs answer <threadUrl> <placeholder> <valueFile> <png>   fill and save the first open secret card
//   node ui.mjs row <parentUrl> <rowText> <png> [waitText]          click a subagent row, screenshot the child
//   node ui.mjs verify <expectation.json> <png>                      fail-closed row check (see evidence.mjs)
//     The expectation names parentUrl and rowText (click that row) or only childUrl (open it), and the child's
//     childUrl, vm, bytes, sha256_16 and status. Exit 0: verified; 1: the evidence does not match; 2: an error.
//   node ui.mjs banner <threadUrl> <png>      one JSON line: the thread's visible error banners (T3 0.1.11's
//     ThreadErrorBanner: an error Alert in the chat banner lane without a title) and, apart, the provider status
//     banners there (ProviderStatusBanner: an Alert with a title, about the composer's provider instance)
//   node ui.mjs shot <url> <png> [waitText]
//   node ui.mjs text <url>
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { check, thread } from "./evidence.mjs";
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
  if (cmd === "banner") {
    await page.goto(a[0]); await settle(5000);
    await page.locator('[data-message-role="assistant"]').first().waitFor({ timeout: 60000 }).catch(() => {});
    await settle(3000);
    const banners = [], providerStatus = [];
    for (const alert of await page.locator('.chat-banner-lane [data-slot="alert"]').all()) {
      if (!(await alert.isVisible())) continue;
      const text = (await alert.innerText()).replace(/\s+/g, " ").slice(0, 300);
      if (await alert.locator('[data-slot="alert-title"]').count()) providerStatus.push(text);
      else if ((await alert.getAttribute("data-variant")) === "error") banners.push(text);
    }
    await page.screenshot({ path: a[1] });
    console.log("BANNERS " + JSON.stringify({ url: page.url(), banners, providerStatus }));
  }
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
  if (cmd === "verify") {
    const expected = JSON.parse(readFileSync(a[0], "utf8"));
    const observed = { url: null, assistantTexts: [] };
    try {
      if (expected.parentUrl) {
        await page.goto(expected.parentUrl); await settle(4000); await dismiss();
        const prev = page.getByRole("button", { name: /Previous agents/ }).first();
        if (await prev.count()) { await prev.click().catch(() => {}); await settle(1500); }
        const rows = page.getByText(expected.rowText, { exact: true });
        await rows.first().waitFor({ timeout: 60000 });
        await rows.first().click({ timeout: 20000 });
        await page.waitForURL((u) => thread(String(u)) !== thread(expected.parentUrl), { timeout: 20000 }).catch(() => {});
      } else {
        await page.goto(expected.childUrl);
      }
      await settle(5000);
      const assistant = page.locator('[data-message-role="assistant"]');
      await assistant.filter({ hasText: "E2E_DONE" }).first().waitFor({ timeout: 60000 }).catch(() => {});
      observed.url = page.url();
      observed.assistantTexts = await assistant.allInnerTexts();
    } catch (e) {
      observed.error = String(e).slice(0, 300);
    }
    await page.screenshot({ path: a[1] }).catch(() => {});
    const problems = check(observed, expected);
    console.log(problems.length ? "NOT VERIFIED " + (expected.label || "") : "VERIFIED " + (expected.label || ""));
    console.log("  url:", observed.url, "| assistant rows:", observed.assistantTexts.length);
    for (const problem of problems) console.log("  problem:", problem);
    process.exitCode = observed.error ? 2 : problems.length ? 1 : 0;
  }
} catch (e) {
  console.log("ERR", String(e).slice(0, 600)); await page.screenshot({ path: "/tmp/nwt-ui-error.png" }).catch(() => {});
  process.exitCode = 2;
}
await ctx.close();
