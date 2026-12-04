// SALES-06 R4 UI review: screenshot + innerText + API JSON readback
// for the five lifecycle states, against the genuine R4 storefront
// served by the R4 backend (test_stack) with the seeded DB.
import { chromium } from "playwright";
import fs from "node:fs";
import path from "node:path";

const BASE = process.env.UI_BASE || "http://127.0.0.1:8097";
const OUT = process.env.UI_OUT || "/r4ui/shots";
const EXEC = "/usr/bin/google-chrome";
fs.mkdirSync(OUT, { recursive: true });

const states = JSON.parse(fs.readFileSync("/r4ui/ui-states.json", "utf-8"));
const log = [];
const note = (s) => { log.push(s); console.log(s); };

async function capture(page, name, marker) {
  await page.waitForFunction(
    (m) => document.body && document.body.innerText.includes(m),
    marker,
    { timeout: 15000 },
  );
  await page.waitForTimeout(400);
  await page.screenshot({ path: path.join(OUT, `${name}.png`), fullPage: true });
  const text = await page.evaluate(() => document.body.innerText);
  fs.writeFileSync(path.join(OUT, `${name}.txt`), text);
  note(`OK ${name}: marker "${marker}" rendered`);
}

async function apiJson(page, urlPath, name) {
  const data = await page.evaluate(async (p) => {
    const r = await fetch(p, { credentials: "same-origin" });
    return { status: r.status, body: await r.json().catch(() => null) };
  }, urlPath);
  fs.writeFileSync(path.join(OUT, `${name}.api.json`), JSON.stringify(data, null, 1));
  return data;
}

async function main() {
  const browser = await chromium.launch({ executablePath: EXEC, args: ["--no-sandbox"] });
  const renewCases = process.env.UI_ONLY === "ui05" ? [] : [
    ["ui01-locked", states.accounts.ui01.token, "按锁定价格"],
    ["ui02-pending-verification", states.accounts.ui02.token, "锁价待核验"],
    ["ui03-grace-recovery", states.accounts.ui03.token, "您已进入宽限期"],
    ["ui04-deletion-pending", states.accounts.ui04.token, "邮箱正在等待删除审批"],
  ];
  for (const [name, token, marker] of renewCases) {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const page = await ctx.newPage();
    await page.goto(`${BASE}/renew?token=${encodeURIComponent(token)}`, { waitUntil: "networkidle" });
    await capture(page, name, marker);
    await apiJson(page, "/api/v1/sales/renewal", name);
    await ctx.close();
  }
  // ui05: cross-boundary payment -> manual handling, Result page.
  const { session_id, order_no } = states.accounts.ui05;
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  await ctx.addCookies([{ name: "sales_session", value: session_id, domain: "127.0.0.1", path: "/" }]);
  const page = await ctx.newPage();
  await page.goto(`${BASE}/orders/result?order_no=${encodeURIComponent(order_no)}`, { waitUntil: "networkidle" });
  await capture(page, "ui05-crossed-payment-manual", "邮箱暂未开通");
  await apiJson(page, `/api/v1/sales/orders/${encodeURIComponent(order_no)}`, "ui05-crossed-payment-manual");
  await ctx.close();
  await browser.close();
  fs.writeFileSync(path.join(OUT, "run.log"), log.join("\n") + "\n");
  note("DONE");
}

main().catch((err) => { console.error(err); process.exit(1); });
