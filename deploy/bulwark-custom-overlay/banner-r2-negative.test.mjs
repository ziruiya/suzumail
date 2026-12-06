/*
 * SuzuMail 恢复邮箱横幅 R2 返工负向测试（A02–A06）。
 *
 * GPT 终审明示：本轮要针对反例的可重复负向测试——错误状态、
 * 迟到结果、错误资源无法绕过保护。仓库此前无 JS 测试载体，本
 * 文件即最小可重复载体：node 直接运行（node banner-r2-negative
 * .test.mjs），以 vm 加载真实横幅脚本，配可编程的 fetch/JMAP/
 * 销售 API 模拟与手动定时器，逐条复现 GPT 点名的反例。
 *
 * 覆盖：
 *  A02 发现中登出 → 迟到结果不得复活旧账户横幅（生命周期先于
 *      单飞拒绝）；多账户独立跟踪（A 已确认时横幅接续 B）。
 *  A03 状态请求必须附带发现账户邮箱（服务端归属核验的入参）；
 *      服务端回 invalid（归属不符）时不绑定、不显示。
 *  A04 重发后继状态为 expired 时必须落可操作终态（旧 bug：永
 *      久停在「处理中…」）；重发期间到达的旧发现结果不得覆盖
 *      服务端回传的权威后继。
 *  A05 响应头到达但响应体永不完成时，超时必须中断体读取并释
 *      放 discovering（旧 bug：timer 已清、json() 永久挂起）。
 *  A06 JMAP method error 不得被解释为空结果；主腿空＋兜底腿失
 *      败＝UNKNOWN（不冒充权威空），兜底恢复后下轮应能发现。
 */
import assert from "node:assert";
import fs from "node:fs";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import path from "node:path";

const here = path.dirname(fileURLToPath(import.meta.url));
const SRC = fs.readFileSync(path.join(here, "suzu-recovery-banner.js"), "utf8");

const MARKER_SUBJECT_EN = "Please confirm your recovery e-mail";
let passed = 0;
function ok(name) {
  passed++;
  console.log(`ok ${passed} - ${name}`);
}
const flush = async () => {
  for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r));
};

/* ---------------- DOM 最小模拟 ---------------------------------- */
class El {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.style = {};
    this.attrs = {};
    this._text = "";
    this.parentNode = null;
    this.listeners = {};
    this.id = "";
  }
  set textContent(v) {
    this._text = String(v);
    this.children = [];
  }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join("");
  }
  set innerHTML(v) {
    if (v === "") {
      this.children.forEach((c) => (c.parentNode = null));
      this.children = [];
    }
    this._html = v;
  }
  get innerHTML() {
    return this._html || "";
  }
  setAttribute(k, v) {
    this.attrs[k] = v;
  }
  appendChild(c) {
    c.parentNode = this;
    this.children.push(c);
    return c;
  }
  insertBefore(c) {
    c.parentNode = this;
    this.children.unshift(c);
    return c;
  }
  removeChild(c) {
    const i = this.children.indexOf(c);
    if (i >= 0) this.children.splice(i, 1);
    c.parentNode = null;
    return c;
  }
  addEventListener(k, f) {
    (this.listeners[k] ||= []).push(f);
  }
  click() {
    (this.listeners.click || []).forEach((f) => f());
  }
  findButton() {
    if (this.tagName === "button") return this;
    for (const c of this.children) {
      const b = c.findButton && c.findButton();
      if (b) return b;
    }
    return null;
  }
}

/* ---------------- 世界（可编程环境） ------------------------------ */
function makeWorld() {
  const storage = new Map();
  const timers = [];
  let nextTimer = 1;
  const world = {
    storage,
    timers,
    salesCalls: [], // {path, body}
    statusByMarker: new Map(), // markerId -> state obj | "hang-body"
    resendImpl: null, // (body) -> Promise<{status, data}>
    jmapImpl: null, // (method, args) -> response args obj (throw = transport fail)
    deferredJmap: null, // when set, Email/query returns this promise
  };
  const setT = (fn, ms, interval) => {
    const id = nextTimer++;
    timers.push({ id, fn, ms, interval });
    return id;
  };
  world.fireTimers = (ms) => {
    const due = timers.filter((t) => t.ms === ms);
    for (const t of due) {
      if (!t.interval) {
        const i = timers.indexOf(t);
        if (i >= 0) timers.splice(i, 1);
      }
      t.fn();
    }
  };
  const body = new El("body");
  const documentMock = {
    readyState: "complete",
    hidden: false,
    documentElement: { lang: "zh" },
    body,
    listeners: {},
    createElement: (tag) => new El(tag),
    querySelectorAll: () => [],
    addEventListener(k, f) {
      (this.listeners[k] ||= []).push(f);
    },
  };
  const localStorageMock = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: (k) => storage.delete(k),
  };
  const windowMock = {
    location: { hostname: "login.nopei.com" },
    localStorage: localStorageMock,
    setTimeout: (fn, ms) => setT(fn, ms, false),
    clearTimeout: (id) => {
      const i = timers.findIndex((t) => t.id === id);
      if (i >= 0) timers.splice(i, 1);
    },
    setInterval: (fn, ms) => setT(fn, ms, true),
    clearInterval: (id) => {
      const i = timers.findIndex((t) => t.id === id);
      if (i >= 0) timers.splice(i, 1);
    },
    listeners: {},
    addEventListener(k, f) {
      (this.listeners[k] ||= []).push(f);
    },
  };
  world.windowMock = windowMock;
  world.documentMock = documentMock;
  world.body = body;
  world.bannerEl = () => {
    const walk = (el) => {
      if (el.id === "suzu-recovery-banner") return el;
      for (const c of el.children) {
        const r = walk(c);
        if (r) return r;
      }
      return null;
    };
    return walk(body);
  };
  world.setAccounts = (accounts) => {
    // accounts: [{email, jmap}]
    const owners = {};
    const reg = { state: { accounts: [] } };
    for (const a of accounts) {
      owners[`${a.email}@x`] = { jmap: a.jmap };
      reg.state.accounts.push({ email: a.email });
    }
    storage.set("bulwark-offline-owners", JSON.stringify(owners));
    storage.set("account-registry", JSON.stringify(reg));
  };
  world.fireStorage = (key) => {
    (windowMock.listeners.storage || []).forEach((f) => f({ key }));
  };

  const fetchMock = (url, opts = {}) => {
    const signal = opts.signal;
    if (String(url).includes("/api/account/stalwart/jmap")) {
      const payload = JSON.parse(opts.body);
      const [method, args, tag] = payload.methodCalls[0];
      if (method === "Email/query" && world.deferredJmap) {
        return world.deferredJmap.then((resp) => ({
          ok: true,
          status: 200,
          json: async () => resp,
        }));
      }
      try {
        const out = world.jmapImpl(method, args);
        if (out && out.__rawMethodResponse) {
          // 原样回放一条原始 methodResponse（如 ["error", {...}, tag]）
          return Promise.resolve({
            ok: true,
            status: 200,
            json: async () => ({
              methodResponses: [out.__rawMethodResponse],
            }),
          });
        }
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => ({ methodResponses: [[method, out, tag]] }),
        });
      } catch (e) {
        return Promise.reject(e);
      }
    }
    // 销售 API
    const bodyJson = opts.body ? JSON.parse(opts.body) : {};
    const pathName = String(url).split("/").slice(3).join("/");
    world.salesCalls.push({ url: String(url), body: bodyJson });
    if (String(url).endsWith("/recovery-banner/status")) {
      const st = world.statusByMarker.get(bodyJson.marker_id);
      if (st === "hang-body") {
        return Promise.resolve({
          ok: true,
          status: 200,
          json: () =>
            new Promise((_, rej) => {
              if (signal) {
                signal.addEventListener("abort", () =>
                  rej(new Error("AbortError"))
                );
              }
            }),
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => st || { state: "invalid" },
      });
    }
    if (String(url).endsWith("/recovery-banner/resend")) {
      return world.resendImpl(bodyJson).then((r) => ({
        ok: r.status === 200,
        status: r.status,
        json: async () => r.data,
      }));
    }
    return Promise.reject(new Error("unexpected url " + url));
  };

  const sandbox = {
    window: windowMock,
    document: documentMock,
    localStorage: localStorageMock,
    fetch: fetchMock,
    AbortController,
    Promise,
    JSON,
    console,
  };
  sandbox.globalThis = sandbox;
  world.sandbox = sandbox;
  world.run = () => vm.runInNewContext(SRC, sandbox, { filename: "banner.js" });
  return world;
}

/* JMAP 场景助手：按账户给邮件，query/get 两腿可独立失败 */
function jmapFromMails(mailsByAccount, opts = {}) {
  // mailsByAccount: {accountId: [{id, marker, from, subject}]}
  return (method, args) => {
    if (method === "Email/query") {
      const mails = mailsByAccount[args.accountId] || [];
      if (args.filter && args.filter.subject) {
        if (opts.mainError) throw new Error("main leg transport fail");
        if (opts.mainMethodError) {
          // HTTP 200 + JMAP method error 的真实应答形态
          return {
            __rawMethodResponse: [
              "error",
              { type: "unknownMethod" },
              "q",
            ],
          };
        }
        return {
          ids: mails
            .filter((m) => (m.subject || "").includes(MARKER_SUBJECT_EN))
            .map((m) => m.id),
        };
      }
      if (opts.fallbackError) throw new Error("fallback leg transport fail");
      return { ids: mails.map((m) => m.id) };
    }
    if (method === "Email/get") {
      const all = Object.values(mailsByAccount).flat();
      return {
        list: (args.ids || [])
          .map((id) => all.find((m) => m.id === id))
          .filter(Boolean)
          .map((m) => ({
            subject: m.subject || MARKER_SUBJECT_EN,
            from: [{ email: m.from || "noreply@nopei.com" }],
            bodyValues: { 1: { value: `link #marker=${m.marker} end` } },
          })),
      };
    }
    throw new Error("unexpected method " + method);
  };
}
const M1 = "a".repeat(32);
const M2 = "b".repeat(32);

/* ---------------- T1: A06 method error 不冒充空 ------------------ */
{
  const w = makeWorld();
  w.setAccounts([{ email: "acc-a@p0.local", jmap: "A" }]);
  w.jmapImpl = jmapFromMails(
    { A: [{ id: "m1", marker: M1 }] },
    { mainMethodError: true }
  );
  w.run();
  await flush();
  assert.equal(w.bannerEl(), null, "method error 时不得绑定横幅");
  assert.equal(
    w.salesCalls.filter((c) => c.url.endsWith("/status")).length,
    0,
    "method error 不得产生状态查询（UNKNOWN 而非 EMPTY）"
  );
  ok("A06 JMAP method error 被归类 UNKNOWN，不冒充空结果");
}

/* ---------------- T2: A06 主腿空＋兜底失败＝UNKNOWN，恢复后可发现 */
{
  const w = makeWorld();
  w.setAccounts([{ email: "acc-a@p0.local", jmap: "A" }]);
  // 标记信只有中文主题：主腿英文主题过滤漏检（Stalwart 索引实
  // 证形态），只能靠兜底腿扫最近邮件在客户端按中文主题命中。
  const mails = { A: [{ id: "m1", marker: M1, subject: "请确认您的恢复邮箱" }] };
  w.jmapImpl = jmapFromMails(mails, { fallbackError: true });
  w.statusByMarker.set(M1, { state: "pending", email: "rec@example.com" });
  w.run();
  await flush();
  assert.equal(w.bannerEl(), null);
  // 兜底恢复（邮件其实在最近列表里）：下轮轮询必须能发现——
  // 证明上一轮的 UNKNOWN 没有被当成权威空结果锁死。
  w.jmapImpl = jmapFromMails(mails, {});
  w.fireTimers(15000);
  await flush();
  assert.ok(w.bannerEl(), "兜底恢复后应发现标记并显示横幅");
  ok("A06 主腿空+兜底失败=UNKNOWN，兜底恢复后下轮正常发现");
}

/* ---------------- T3: A05 响应体挂起时超时覆盖体读取 ------------- */
{
  const w = makeWorld();
  w.setAccounts([{ email: "acc-a@p0.local", jmap: "A" }]);
  w.jmapImpl = jmapFromMails({ A: [{ id: "m1", marker: M1 }] });
  w.statusByMarker.set(M1, "hang-body"); // 头到、体永不完成
  w.run();
  await flush();
  assert.equal(w.bannerEl(), null);
  w.fireTimers(10000); // SALES_TIMEOUT：必须中断挂起的 json()
  await flush();
  // discovering 已释放：状态恢复后下轮轮询应正常发现并显示
  w.statusByMarker.set(M1, { state: "pending", email: "rec@example.com" });
  w.fireTimers(15000);
  await flush();
  assert.ok(w.bannerEl(), "体超时释放后下轮应正常显示横幅");
  ok("A05 超时覆盖响应体读取，挂起不会锁死 discovering");
}

/* ---------------- T4: A02 发现中登出，迟到结果不得复活 ----------- */
{
  const w = makeWorld();
  w.setAccounts([{ email: "acc-a@p0.local", jmap: "A" }]);
  let resolveQuery;
  w.deferredJmap = new Promise((r) => (resolveQuery = r));
  w.statusByMarker.set(M1, { state: "pending", email: "rec@example.com" });
  w.run();
  await flush(); // 发现已发出、JMAP 未回
  // A 登出：注册表清空，storage 事件触发 discover——生命周期
  // 检查必须先于单飞拒绝执行（gen 递增）。
  w.setAccounts([]);
  w.fireStorage("account-registry");
  await flush();
  // A 的迟到 JMAP 结果现在才到达（带标记）
  resolveQuery({
    methodResponses: [
      ["Email/query", { ids: ["m1"] }, "q"],
    ],
  });
  // getMails 仍需一腿：deferredJmap 只接管 query，get 走 jmapImpl
  w.deferredJmap = null;
  w.jmapImpl = jmapFromMails({ A: [{ id: "m1", marker: M1 }] });
  await flush();
  w.fireTimers(15000);
  await flush();
  assert.equal(w.bannerEl(), null, "登出后迟到结果不得复活旧横幅");
  ok("A02 生命周期先于单飞拒绝，登出迟到结果被代际丢弃");
}

/* ---------------- T5: A04 重发后继 expired 必须落终态 ------------- */
{
  const w = makeWorld();
  w.setAccounts([{ email: "acc-a@p0.local", jmap: "A" }]);
  w.jmapImpl = jmapFromMails({ A: [{ id: "m1", marker: M1 }] });
  w.statusByMarker.set(M1, { state: "pending", email: "rec@example.com" });
  w.statusByMarker.set(M2, { state: "expired", email: "rec@example.com" });
  w.resendImpl = async () => ({
    status: 200,
    data: { state: "pending", marker_id: M2, email: "rec@example.com" },
  });
  w.run();
  await flush();
  const banner = w.bannerEl();
  assert.ok(banner, "pending 横幅应出现");
  banner.findButton().click();
  await flush();
  const after = w.bannerEl();
  assert.ok(after, "expired 后继应落过期横幅");
  assert.ok(
    after.textContent.includes("已过期"),
    "应显示过期文案而非停在处理中，实际：" + after.textContent
  );
  assert.ok(after.findButton(), "过期终态必须恢复可操作（重发按钮）");
  ok("A04 resending+expired 落可操作终态，不假死");
}

/* ---------------- T6: A04 重发期间旧发现不得覆盖权威后继 --------- */
{
  const w = makeWorld();
  w.setAccounts([{ email: "acc-a@p0.local", jmap: "A" }]);
  w.jmapImpl = jmapFromMails({ A: [{ id: "m1", marker: M1 }] });
  w.statusByMarker.set(M1, { state: "pending", email: "rec@example.com" });
  w.statusByMarker.set(M2, { state: "pending", email: "rec@example.com" });
  let resolveResend;
  w.resendImpl = () =>
    new Promise((r) => (resolveResend = r));
  w.run();
  await flush();
  w.bannerEl().findButton().click(); // 发起重发（挂起中）
  await flush();
  w.fireTimers(15000); // 重发期间轮询发现到达（邮箱里仍只有旧标记）
  await flush();
  resolveResend({
    status: 200,
    data: { state: "pending", marker_id: M2, email: "rec@example.com" },
  });
  await flush();
  // 再次点重发：请求体 marker_id 必须是权威后继 M2 而非旧 M1
  w.salesCalls.length = 0;
  w.resendImpl = async () => ({ status: 200, data: { state: "confirmed" } });
  w.bannerEl().findButton().click();
  await flush();
  const resendCall = w.salesCalls.find((c) => c.url.endsWith("/resend"));
  assert.ok(resendCall, "应发出第二次重发");
  assert.equal(resendCall.body.marker_id, M2, "后继不得被旧发现覆盖");
  ok("A04 权威后继不被重发期间的旧发现结果覆盖");
}

/* ---------------- T7: A02 多账户独立跟踪 ------------------------- */
{
  const w = makeWorld();
  w.setAccounts([
    { email: "acc-a@p0.local", jmap: "A" },
    { email: "acc-b@p0.local", jmap: "B" },
  ]);
  w.jmapImpl = jmapFromMails({
    A: [{ id: "m1", marker: M1 }],
    B: [{ id: "m2", marker: M2 }],
  });
  w.statusByMarker.set(M1, { state: "confirmed", email: "a-rec@example.com" });
  w.statusByMarker.set(M2, { state: "pending", email: "b-rec@example.com" });
  w.run();
  await flush();
  const banner = w.bannerEl();
  assert.ok(banner, "B 未确认应显示横幅");
  assert.ok(
    banner.textContent.includes("b-rec@example.com"),
    "横幅应接续到 B 账户，实际：" + banner.textContent
  );
  ok("A02 多账户独立跟踪：A 确认后横幅接续 B（不跳过其余候选）");
}

/* ---------------- T8: A03 状态请求附带账户邮箱；invalid 不绑定 --- */
{
  const w = makeWorld();
  w.setAccounts([{ email: "acc-a@p0.local", jmap: "A" }]);
  w.jmapImpl = jmapFromMails({ A: [{ id: "m1", marker: M1 }] });
  // 服务端归属核验不通过 → invalid（伪造标记信场景）
  w.statusByMarker.set(M1, { state: "invalid" });
  w.run();
  await flush();
  const statusCall = w.salesCalls.find((c) => c.url.endsWith("/status"));
  assert.ok(statusCall, "应发出状态查询");
  assert.equal(
    statusCall.body.account_email,
    "acc-a@p0.local",
    "状态请求必须附带发现账户邮箱供服务端核验归属"
  );
  assert.equal(w.bannerEl(), null, "服务端判 invalid 时不得绑定横幅");
  ok("A03 状态请求附带账户邮箱，服务端 invalid 不绑定");
}

console.log(`\n${passed}/8 banner R2 negative tests passed`);
