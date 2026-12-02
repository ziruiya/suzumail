/**
 * SALES-04 UI 验收驱动（J-X6/J-X7）：对真实运行的测试栈逐页逐状态截图。
 *
 * 前置：测试栈已在 BASE 运行（sales/tools/test_stack.py）。
 * 用法：node tests/e2e/shoot.mjs [outDir]
 * 产物：<outDir>/<state>-<viewport>.png ＋ run.log（每步的真实状态说明）。
 * 邮箱令牌从测试栈 mailbox.jsonl 读取（测试邮箱），密码/令牌不入截图。
 */
import { chromium } from "playwright";
import fs from "node:fs";
import path from "node:path";

const BASE = process.env.SALES_BASE || "http://127.0.0.1:8094";
const STACK = process.env.SALES_STACK_DIR || "/tmp/sales04-stack";
const OUT = process.argv[2] || "ui-shots";
const EXEC =
  process.env.CHROME_PATH ||
  `${process.env.HOME}/.cache/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell`;

fs.mkdirSync(OUT, { recursive: true });
const log = [];
const note = (s) => {
  log.push(s);
  console.log(s);
};

function readMailbox() {
  const file = path.join(STACK, "mailbox.jsonl");
  if (!fs.existsSync(file)) return [];
  return fs
    .readFileSync(file, "utf-8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((l) => JSON.parse(l));
}

function latestToken(match) {
  const mails = readMailbox().filter(match);
  if (!mails.length) return null;
  return mails[mails.length - 1].payload.token;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function shot(page, name) {
  await page.screenshot({ path: path.join(OUT, `${name}.png`), fullPage: false });
  note(`shot ${name}`);
}

const VIEWPORTS = {
  desktop: { width: 1440, height: 900 },
  mobile: { width: 390, height: 844 },
};

async function main() {
  const browser = await chromium.launch({ executablePath: EXEC });

  for (const [vpName, viewport] of Object.entries(VIEWPORTS)) {
    const ctx = await browser.newContext({ viewport });
    const page = await ctx.newPage();
    const suffix = vpName;
    // 两个视口各买一个名字（同一栈内名字买走后即占用）
    const NAME = vpName === "desktop" ? "520" : "888";
    const ADDR = `${NAME}@nopei.com`;

    // ---- 首页：默认/三靓号卡
    await page.goto(BASE + "/", { waitUntil: "networkidle" });
    await page.waitForSelector(".featured-card");
    await shot(page, `home-default-${suffix}`);

    // ---- 首页：聚焦
    await page.click(".big-search-input");
    await shot(page, `home-focus-${suffix}`);

    // ---- 首页：可租用（520，价格来自引擎）
    await page.fill(".big-search-input", NAME);
    await page.waitForSelector(".result-available", { timeout: 8000 });
    await shot(page, `home-available-${suffix}`);

    // ---- 首页：已被占用（保留名 admin，统一口径）
    await page.fill(".big-search-input", "admin");
    await page.waitForFunction(
      () => document.querySelector(".taken-text")?.textContent.includes("已被占用"),
      { timeout: 8000 }
    );
    await shot(page, `home-occupied-${suffix}`);

    // ---- 首页：非法名
    await page.fill(".big-search-input", "a..b");
    await page.waitForFunction(
      () => document.querySelector(".taken-text")?.textContent.includes("符合规则"),
      { timeout: 8000 }
    );
    await shot(page, `home-invalid-${suffix}`);

    // ---- 靓号卡直达购买页（预锁倒计时可见）
    await page.goto(BASE + "/", { waitUntil: "networkidle" });
    await page.waitForSelector(".featured-card");
    await page.locator(".featured-card", { hasText: ADDR }).locator(".featured-cta").click();
    await page.waitForURL("**/checkout**");
    await page.waitForSelector(".claim-bar", { timeout: 8000 });
    await shot(page, `checkout-default-${suffix}`);

    // ---- 购买页：选季租（总价随引擎）
    await page.click(".term-card >> nth=1");
    await shot(page, `checkout-term-${suffix}`);

    // ---- 购买页：密码不一致错误
    await page.fill("#pw1", "correct-horse-42");
    await page.fill("#pw2", "different-pass-42");
    await page.waitForSelector(".field-error");
    await shot(page, `checkout-password-mismatch-${suffix}`);
    await page.fill("#pw2", "correct-horse-42");

    // ---- 购买页：恢复邮箱验证（发送→读测试邮箱→回跳确认）
    await page.fill("#recovery-email", "buyer@example.com");
    await page.click("text=发送验证");
    await page.waitForSelector(".notice.neutral", { timeout: 8000 });
    await shot(page, `checkout-verify-sent-${suffix}`);
    await sleep(1500); // 等 worker 发信落 mailbox
    const vtoken = latestToken((m) => m.payload && m.payload.email === "buyer@example.com");
    if (!vtoken) throw new Error("未在测试邮箱找到验证令牌");
    await page.goto(`${BASE}/verify-recovery?token=${vtoken}`, { waitUntil: "networkidle" });
    await page.waitForFunction(
      () => document.body.textContent.includes("已验证"),
      { timeout: 8000 }
    );
    await shot(page, `verify-ok-${suffix}`);
    await page.click("button:has-text(\"返回购买页\")");
    await page.waitForURL("**/checkout**");
    await page.waitForFunction(
      () => document.body.textContent.includes("已验证"),
      { timeout: 8000 }
    );
    // 验证回跳后页面重挂载，密码需重新输入（与真实用户同路径）
    await page.fill("#pw1", "correct-horse-42");
    await page.fill("#pw2", "correct-horse-42");
    await page.click(".agree-row input");
    // 付款按钮须处于可付款状态才作「可付款」实证（R2 抽查意见）
    await page.waitForFunction(
      () =>
        [...document.querySelectorAll("button")].some(
          (b) => b.textContent.includes("确认并支付") && !b.disabled
        ),
      { timeout: 15000 }
    );
    await shot(page, `checkout-ready-${suffix}`);

    // ---- 提交建单 → 支付页
    await page.click(".checkout-summary .btn-primary");
    await page.waitForURL("**/payment**", { timeout: 10000 });
    await page.waitForSelector(".pay-card");
    await shot(page, `payment-default-${suffix}`);

    // ---- 前往付款 → 测试收银台 → 支付成功 → 结果页开通中→成功
    await page.click(".pay-card .btn-primary");
    await page.waitForURL("**/mock-cashier/**", { timeout: 10000 });
    await shot(page, `mock-cashier-${suffix}`);
    await page.click("text=支付成功");
    await page.waitForURL("**/payment/return**", { timeout: 10000 });
    await page.waitForFunction(
      () => document.body.textContent.includes("开通成功"),
      { timeout: 30000 }
    );
    await shot(page, `result-active-${suffix}`);

    // ---- 找回密码：默认/统一返回
    await page.goto(BASE + "/forgot-password", { waitUntil: "networkidle" });
    await shot(page, `forgot-default-${suffix}`);
    await page.fill("#forgot-address", ADDR);
    await page.click(".auth-col .btn-primary");
    await page.waitForSelector(".notice.success", { timeout: 8000 });
    await shot(page, `forgot-accepted-${suffix}`);

    // ---- 重置密码：有效表单/成功
    await sleep(1500);
    const rtoken = latestToken(
      (m) => m.payload && m.payload.address === ADDR
    );
    if (!rtoken) throw new Error("未在测试邮箱找到重置令牌");
    await page.goto(`${BASE}/reset-password?token=${rtoken}`, {
      waitUntil: "networkidle",
    });
    await page.waitForSelector("#reset-pw1", { timeout: 8000 });
    await shot(page, `reset-form-${suffix}`);
    await page.fill("#reset-pw1", "brand-new-pass-77");
    await page.fill("#reset-pw2", "brand-new-pass-77");
    await page.click(".auth-col .btn-primary");
    await page.waitForSelector(".notice.success", { timeout: 8000 });
    await shot(page, `reset-success-${suffix}`);

    // ---- 重置密码：令牌已使用
    await page.goto(`${BASE}/reset-password?token=${rtoken}`, {
      waitUntil: "networkidle",
    });
    await page.waitForFunction(
      () => document.body.textContent.includes("已使用"),
      { timeout: 8000 }
    );
    await shot(page, `reset-used-${suffix}`);

    // ---- 续租：默认/统一受理
    await page.goto(BASE + "/renew", { waitUntil: "networkidle" });
    await shot(page, `renew-default-${suffix}`);
    await page.fill("#renew-address", ADDR);
    await page.click(".center-col .btn-primary");
    await page.waitForSelector(".notice.success", { timeout: 8000 });
    await shot(page, `renew-accepted-${suffix}`);

    // ---- 续租：身份确认后报价页
    await sleep(1500);
    const renewToken = latestToken(
      (m) => m.payload && m.payload.address === ADDR && m.payload.token !== rtoken
    );
    if (renewToken) {
      await page.goto(`${BASE}/renew?token=${renewToken}`, {
        waitUntil: "networkidle",
      });
      await page.waitForSelector(".term-grid", { timeout: 8000 });
      await shot(page, `renew-info-${suffix}`);
    } else {
      note("renew token not found — renew-info skipped");
    }

    // ---- 最低租期（UI-01）：vip 最低 3 个月——首页不得显示可月租，
    // 购买页月租档禁用、默认选中季租（仅桌面取证一次）
    if (vpName === "desktop") {
      await page.goto(BASE + "/", { waitUntil: "networkidle" });
      await page.fill(".big-search-input", "vip");
      await page.waitForSelector(".result-available", { timeout: 8000 });
      await page.waitForFunction(
        () => document.body.textContent.includes("最低3个月起租"),
        { timeout: 8000 }
      );
      await shot(page, "home-minterm-desktop");
      await page.click(".result-available .btn-primary");
      await page.waitForURL("**/checkout**");
      await page.waitForSelector(".term-card", { timeout: 8000 });
      const monthDisabled = await page
        .locator(".term-card >> nth=0")
        .isDisabled();
      note(`minterm: month card disabled = ${monthDisabled}`);
      await shot(page, "checkout-minterm-desktop");
    }

    await ctx.close();
  }

  // ---- 320px 无横向溢出证据（首页/购买页）
  const ctx320 = await browser.newContext({ viewport: { width: 320, height: 568 } });
  const p320 = await ctx320.newPage();
  await p320.goto(BASE + "/", { waitUntil: "networkidle" });
  await p320.waitForSelector(".featured-card");
  const overflow = await p320.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth
  );
  note(`320px home horizontal overflow = ${overflow}`);
  await p320.screenshot({ path: path.join(OUT, "home-320.png") });
  await ctx320.close();

  await browser.close();
  fs.writeFileSync(path.join(OUT, "run.log"), log.join("\n") + "\n");
  note("DONE");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
