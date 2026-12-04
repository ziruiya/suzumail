// SALES-06 R5 UI review: screenshot + innerText + API JSON readback
// + a machine-readable layout manifest (bounding boxes, disabled
// state) so the reviewer can verify the visual layout claims
// without trusting the maker's reading of the PNGs.
import { chromium } from "playwright";
import fs from "node:fs";
import path from "node:path";

const BASE = process.env.UI_BASE || "http://127.0.0.1:8098";
const OUT = process.env.UI_OUT || "/r5ui/shots";
const EXEC = "/usr/bin/google-chrome";
fs.mkdirSync(OUT, { recursive: true });

const states = JSON.parse(fs.readFileSync("/r5ui/ui-states.json", "utf-8"));
const log = [];
const note = (s) => { log.push(s); console.log(s); };

async function capture(page, name, marker) {
  try {
    await page.waitForFunction(
      (m) => document.body && document.body.innerText.includes(m),
      marker,
      { timeout: 15000 },
    );
  } catch (err) {
    const text = await page.evaluate(() => document.body.innerText).catch(() => "");
    fs.writeFileSync(path.join(OUT, `${name}.debug.txt`), text);
    throw new Error(`marker "${marker}" not rendered for ${name}; body dumped to ${name}.debug.txt`);
  }
  await page.waitForTimeout(400);
  await page.screenshot({ path: path.join(OUT, `${name}.png`), fullPage: true });
  const text = await page.evaluate(() => document.body.innerText);
  fs.writeFileSync(path.join(OUT, `${name}.txt`), text);
  const layout = await page.evaluate(() => {
    const items = [];
    const els = document.querySelectorAll("button, .notice, .summary, [class*=card], a.btn, input");
    for (const el of els) {
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) continue;
      items.push({
        tag: el.tagName,
        cls: el.className && el.className.baseVal !== undefined ? "" : String(el.className || ""),
        text: (el.innerText || el.value || "").slice(0, 120),
        disabled: "disabled" in el ? !!el.disabled : null,
        box: { x: Math.round(r.x), y: Math.round(r.y + window.scrollY),
               w: Math.round(r.width), h: Math.round(r.height) },
      });
    }
    return { viewport: { w: innerWidth, h: innerHeight },
             docHeight: document.documentElement.scrollHeight, items };
  });
  fs.writeFileSync(path.join(OUT, `${name}.layout.json`), JSON.stringify(layout, null, 1));
  note(`OK ${name}: marker "${marker}" rendered; layout items=${layout.items.length}`);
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
  const cases = [
    ["r5ui01-deletion-executing", states.accounts.r5ui01.token, "正在执行删除处理"],
    ["r5ui02-deletion-unknown", states.accounts.r5ui02.token, "正在执行删除处理"],
    ["r5ui03-deletion-manual", states.accounts.r5ui03.token, "正在执行删除处理"],
    ["r5ui04-suspended-restore-start", states.accounts.r5ui04.token, "预计恢复起算"],
  ];
  for (const [name, token, marker] of cases) {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const page = await ctx.newPage();
    try {
      await page.goto(`${BASE}/renew?token=${encodeURIComponent(token)}`, { waitUntil: "networkidle" });
      await capture(page, name, marker);
      await apiJson(page, "/api/v1/sales/renewal", name);
    } catch (err) {
      note(`FAIL ${name}: ${err.message}`);
    }
    await ctx.close();
  }
  await browser.close();
  fs.writeFileSync(path.join(OUT, "run.log"), log.join("\n") + "\n");
  note("DONE");
}

main().catch((err) => { console.error(err); process.exit(1); });
