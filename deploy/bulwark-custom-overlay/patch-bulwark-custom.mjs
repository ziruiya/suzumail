#!/usr/bin/env node
/**
 * Bulwark custom overlay patcher (SuzuMail) — BRAND-02.
 *
 * One fail-loud patcher for everything the SuzuMail overlay changes in
 * the compiled Bulwark 1.22.1 webmail app (base image pinned by digest
 * in the Dockerfile):
 *
 *   R1  zh/ja time-zone i18n blocks (carried over from the retired
 *       bulwark-i18n-overlay; translations.json, same semantics).
 *   R2  en/zh/ja locale bundles: display strings "Bulwark" -> "SuzuMail".
 *       Only files positively identified as that locale's bundle via
 *       its own language_region.title are touched. Program identifiers
 *       (BulwarkMetadata, bulwark-* keys, bulwarkmail.org URLs) are not
 *       display strings and are never matched by the pattern
 *       (capital "Bulwark" not followed by a lowercase letter).
 *   R3  Default locale: the next-intl config expression
 *       `x="".trim(),y=x&&list.includes(x)?x:"en"` (the "" is the unset
 *       NEXT_PUBLIC_DEFAULT_LOCALE inlined at upstream build time)
 *       becomes `...:"zh"` everywhere it occurs (.next server, static,
 *       middleware). NEXT_PUBLIC_DEFAULT_LOCALE is build-time upstream,
 *       so this is the only way to move the default; its semantics are
 *       only "fallback", which is why R4/R5 also exist.
 *   R4  Middleware: next-intl's Accept-Language negotiation step
 *       `(e=X(b,a.locales,a.defaultLocale))` is replaced by the default
 *       locale, so a fresh request with no NEXT_LOCALE cookie always
 *       lands on zh regardless of browser language. The cookie check
 *       (user's manual choice) runs BEFORE this step and is untouched.
 *   R5  Server getRequestConfig: the same Accept-Language fallback
 *       `(0,*.**)(a,*.DT.locales)??*.DT.defaultLocale` collapses to the
 *       default locale.
 *   R6  Manifest route fallbacks (used when no runtime env is set):
 *       appName "Bulwark Webmail" -> "SuzuMail", description default ->
 *       SuzuMail text, theme-color default #ffffff -> Suzu orange.
 *   R7  Display-name fallback helper: `"Webmail"!==t?t:"Bulwark"` ->
 *       `...:"SuzuMail"` (shown when appName is the upstream default).
 *   R8  Outbound/display identifiers in client code: MDN reporting-UA
 *       suffix "; Bulwark Webmail" -> "; SuzuMail"; WebAuthn rp.name
 *       "Bulwark Webmail" -> "SuzuMail" (RP ID is the hostname and is
 *       NOT touched).
 *   R9  Service worker (public/sw.js): push-notification fallback
 *       title/body "Bulwark" -> "SuzuMail". Cache names are program
 *       identifiers and stay.
 *   R12 Recovery-confirmation banner loader (2026-12-06): appends a
 *       marker-tagged loader for /suzu-recovery-banner.js to the
 *       app-shell chunk(s) carrying the "Skip to message list" link.
 *       The banner script is Suzu-owned (public/, copied by the
 *       Dockerfile); this rule only injects its loader tag.
 *   R13 Reconnect resync (2026-12-07, feature-gap batch): the JMAP
 *       push client's processSSEEvent advances its pollingStates
 *       bookkeeping to the new state BEFORE the app layer has fetched
 *       the changed data. If that fetch fails (offline), the change is
 *       silently consumed: on reconnect, checkForStateChanges sees no
 *       state difference and never re-drives the fetch, and a
 *       single-account session has no polling fallback — the original
 *       session never shows the new mail until a manual reload.
 *       R13 removes the pollingStates advancement from the SSE event
 *       handler (reportedStates dedupe and the stateChange callback
 *       are untouched). The next state check (online event,
 *       visibilitychange, SSE reconnect) then still sees the
 *       difference, re-fires StateChange, and the app re-runs its
 *       state-anchored Email/changes — incremental and idempotent
 *       (a duplicate event after a successful fetch yields an empty
 *       change set), no reload, drafts and the outbox untouched.
 *   R15 Confirmed state consumption (2026-12-07, feature-gap batch
 *       R4; replaces the rejected R14 time-based deferral, which was
 *       never deployed): checkForStateChanges has the symmetric flaw
 *       on the poll path — it advances pollingStates the moment it
 *       fires a StateChange, with no confirmation that the app layer
 *       actually merged the change. If every app refresh leg then
 *       fails transiently (verified live on the R13-only build: state
 *       check succeeds, all refresh legs fail, no further server
 *       change — the original session never converges), the change
 *       is consumed exactly as in the R13 case. R15 ties consumption
 *       to confirmed success instead of elapsed time:
 *       (a) the diff loop fires on first sight of a state key too
 *       (no silent seeding anywhere — fetchCurrentStates' seeding
 *       write is removed as well), and for a changed key it only
 *       REGISTERS a pending entry {state, ledgerObject} instead of
 *       advancing pollingStates;
 *       (b) a confirmation hook in networkRequest (which only app
 *       traffic uses — the poll path calls authenticatedFetch
 *       directly) watches successful Email/Mailbox/Calendar/
 *       CalendarEvent/SieveScript changes|query|get responses and,
 *       for the matching account+type key whose pending entry is
 *       bound to the CURRENT ledger object, advances pollingStates
 *       and clears the pending entry;
 *       (c) unconfirmed pendings are re-driven by a single-timer
 *       backoff re-check (10 s doubling, 60 s cap, generation-bound
 *       to the ledger object, stops when no pendings remain or the
 *       session was reset). Nothing is ever consumed by time alone;
 *       during outages/429 the re-drive cadence is the only extra
 *       traffic. Drafts and the outbox are untouched.
 *
 * Usage:
 *   node patch-bulwark-custom.mjs [--check] [--app /app]
 *                                 [--translations <path>]
 *
 * --check  Write nothing; exit 1 if any rule is not fully applied.
 * Every rule declares a minimum hit count; falling short (or finding
 * neither source nor target) aborts with exit 2 instead of silently
 * shipping an unpatched image. Idempotent: re-running on a patched
 * tree is a no-op that still verifies.
 */
import { readFileSync, writeFileSync, readdirSync, statSync, existsSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const args = process.argv.slice(2);
const check = args.includes("--check");
const appIdx = args.indexOf("--app");
const app = appIdx >= 0 ? args[appIdx + 1] : "/app";
const trIdx = args.indexOf("--translations");
const trPath =
  trIdx >= 0
    ? args[trIdx + 1]
    : join(dirname(fileURLToPath(import.meta.url)), "translations.json");

const nextDir = join(app, ".next");
const tr = JSON.parse(readFileSync(trPath, "utf8"));

function* walk(dir, suffix = ".js") {
  if (!existsSync(dir)) return;
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    const st = statSync(p);
    if (st.isDirectory()) yield* walk(p, suffix);
    else if (name.endsWith(suffix)) yield p;
  }
}

const report = [];
let failures = 0;
function note(rule, detail) {
  report.push({ rule, ...detail });
  console.log(`[${rule}] ${JSON.stringify(detail)}`);
}
function fail(rule, msg) {
  failures++;
  console.error(`[${rule}] FAIL: ${msg}`);
}

/** Apply a regex/string rule over a set of files. Returns hit count. */
function applyRule(rule, files, transform, { minHits, targetProbe }) {
  let hits = 0;
  let targets = 0;
  for (const file of files) {
    const text = readFileSync(file, "utf8");
    const out = transform(text);
    if (out !== text) {
      hits += out.hits;
      if (!check) writeFileSync(file, out.text);
    }
    if (targetProbe && targetProbe(readFileSync(file, "utf8"))) targets++;
  }
  if (check) {
    // In check mode "hits" counts files still carrying the source.
    if (hits > 0) fail(rule, `${hits} unpatched occurrence(s) remain`);
  } else if (hits === 0 && targets === 0) {
    fail(rule, "neither source nor already-patched target found — upstream layout changed, re-check by hand");
  } else if (hits > 0 && hits < minHits) {
    fail(rule, `only ${hits} hit(s), expected at least ${minHits} — partial patch, re-check by hand`);
  }
  note(rule, { hits, filesAlreadyPatched: targets, check });
  return hits;
}

const allJs = [...walk(nextDir)];
const middlewarePath = join(nextDir, "server", "middleware.js");
const manifestRoute = join(nextDir, "server", "app", "manifest.webmanifest", "route.js");

/* ---------------- R1: zh/ja time-zone blocks (legacy overlay) -------- */
{
  const SOURCE = tr.source_block;
  const LOCALES = Object.entries(tr.locales);
  let patched = 0, already = 0, untranslated = 0, sawSource = false;
  for (const file of allJs) {
    const text = readFileSync(file, "utf8");
    if (!text.includes(SOURCE) && !LOCALES.some(([, l]) => text.includes(l.block))) continue;
    const m = text.match(/"language_region":\{"title":"([^"]*)"/);
    const hit = LOCALES.find(([, l]) => l.language_region_title === (m ? m[1] : null));
    if (text.includes(SOURCE)) {
      sawSource = true;
      if (!hit) continue;
      if (check) { untranslated++; continue; }
      writeFileSync(file, text.split(SOURCE).join(hit[1].block));
      patched++;
    } else if (hit && text.includes(hit[1].block)) already++;
  }
  if (check && untranslated > 0) fail("R1-tz", `${untranslated} zh/ja file(s) still carry the untranslated time-zone block`);
  if (!sawSource && patched === 0 && already === 0)
    fail("R1-tz", "source block not found anywhere — upstream bundle layout changed");
  note("R1-tz", { patched, already, untranslated });
}

/* ---------------- R2: en/zh/ja locale-bundle branding ---------------- */
{
  const TITLES = {
    en: "Language, region & time",
    zh: "语言、地区与时间",
    ja: "言語、地域、時刻",
  };
  const perLocale = {};
  let filesPatched = 0;
  for (const file of allJs) {
    const text = readFileSync(file, "utf8");
    const m = text.match(/"language_region":\{"title":"([^"]*)"/);
    if (!m) continue;
    const lng = Object.keys(TITLES).find((k) => TITLES[k] === m[1]);
    if (!lng) continue;
    const n = (text.match(/Bulwark(?![a-z])/g) || []).length;
    if (n === 0) {
      if (!text.includes("SuzuMail")) fail("R2-locale", `${file}: identified ${lng} bundle has neither Bulwark nor SuzuMail strings`);
      continue;
    }
    perLocale[lng] = (perLocale[lng] || 0) + n;
    if (check) fail("R2-locale", `${file}: ${lng} bundle still has ${n} Bulwark display string(s)`);
    else { writeFileSync(file, text.replace(/Bulwark(?![a-z])/g, "SuzuMail")); filesPatched++; }
  }
  for (const lng of Object.keys(TITLES)) {
    if (!check && (perLocale[lng] || 0) < 50)
      fail("R2-locale", `${lng}: only ${perLocale[lng] || 0} replacement(s), expected >= 50 per locale across .next`);
  }
  note("R2-locale", { perLocale, filesPatched });
}

/* ---------------- R3: default locale en -> zh ------------------------ */
{
  const SRC = /([A-Za-z_$][\w$]*)=""\.trim\(\),([A-Za-z_$][\w$]*)=\1&&([A-Za-z_$][\w$]*)\.includes\(\1\)\?\1:"en"/g;
  const DST = /([A-Za-z_$][\w$]*)=""\.trim\(\),([A-Za-z_$][\w$]*)=\1&&([A-Za-z_$][\w$]*)\.includes\(\1\)\?\1:"zh"/;
  let hits = 0, mwHits = 0;
  for (const file of allJs) {
    const text = readFileSync(file, "utf8");
    const n = (text.match(SRC) || []).length;
    if (n === 0) continue;
    hits += n;
    if (file === middlewarePath) mwHits += n;
    if (check) fail("R3-default-locale", `${file}: ${n} config(s) still default to en`);
    else writeFileSync(file, text.replace(SRC, (s) => s.replace(/:"en"$/, ':"zh"')));
  }
  if (!check || hits === 0) {
    // verify the patched form exists (also the only signal in check mode when clean)
    let zhHits = 0;
    for (const file of allJs) if (DST.test(readFileSync(file, "utf8"))) zhHits++;
    if (zhHits === 0) fail("R3-default-locale", "no zh-default config found after patching");
    if (!check && hits < 6) fail("R3-default-locale", `only ${hits} config occurrence(s) patched, expected >= 6`);
    if (!check && mwHits < 1) fail("R3-default-locale", "middleware.js config not patched");
    note("R3-default-locale", { hits, mwHits, filesWithZhDefault: zhHits });
  }
}

/* ---------------- R4: middleware Accept-Language step ---------------- */
{
  const SRC = "a.localeDetection&&(e=X(b,a.locales,a.defaultLocale))";
  const DST = "a.localeDetection&&(e=a.defaultLocale)";
  const text = readFileSync(middlewarePath, "utf8");
  const n = text.split(SRC).length - 1;
  if (n > 0) {
    if (check) fail("R4-middleware", "Accept-Language negotiation still active in middleware");
    else if (n !== 1) fail("R4-middleware", `expected exactly 1 negotiation step, found ${n}`);
    else writeFileSync(middlewarePath, text.replace(SRC, DST));
  } else if (!text.includes(DST)) {
    fail("R4-middleware", "neither negotiation source nor patched form found in middleware.js");
  }
  note("R4-middleware", { hits: n });
}

/* ---------------- R5: getRequestConfig Accept-Language fallback ------ */
{
  const SRC = /\(0,([\w$]+)\.([\w$]+)\)\(([\w$]+),([\w$]+)\.DT\.locales\)\?\?\4\.DT\.defaultLocale/g;
  let hits = 0;
  for (const file of allJs) {
    const text = readFileSync(file, "utf8");
    const n = (text.match(SRC) || []).length;
    if (n === 0) continue;
    hits += n;
    if (check) fail("R5-request-config", `${file}: Accept-Language fallback still present`);
    else writeFileSync(file, text.replace(SRC, (s, g1, g2, g3, g4) => `${g4}.DT.defaultLocale`));
  }
  if (!check && hits === 0) {
    // already patched? the collapsed form must exist in the request-config chunk
    const ok = allJs.some((f) => readFileSync(f, "utf8").includes("DT.defaultLocale"));
    if (!ok) fail("R5-request-config", "no DT.defaultLocale reference found at all");
  }
  if (!check && hits > 0 && hits < 1) fail("R5-request-config", "no occurrence patched");
  note("R5-request-config", { hits });
}

/* ---------------- R6: manifest route fallbacks ----------------------- */
{
  const pairs = [
    ['||"Bulwark Webmail"', '||"SuzuMail"'],
    [
      '||"Self-hosted webmail for mail, calendar, contacts and files, built on JMAP"',
      '||"SuzuMail webmail: mail, calendar, contacts and files"',
    ],
    ['("pwaThemeColor","")||"#ffffff"', '("pwaThemeColor","")||"#F39800"'],
  ];
  const text = readFileSync(manifestRoute, "utf8");
  let out = text, hits = 0;
  for (const [src, dst] of pairs) {
    if (out.includes(src)) { out = out.split(src).join(dst); hits++; }
    else if (!out.includes(dst)) fail("R6-manifest", `manifest fallback not found: ${src}`);
  }
  if (hits > 0) {
    if (check) fail("R6-manifest", `${hits} manifest fallback(s) unpatched`);
    else writeFileSync(manifestRoute, out);
  }
  note("R6-manifest", { hits });
}

/* ---------------- R7: display-name fallback -------------------------- */
{
  const SRC = /"Webmail"!==([A-Za-z_$][\w$]*)\?\1:"Bulwark"/g;
  let hits = 0;
  for (const file of allJs) {
    const text = readFileSync(file, "utf8");
    const n = (text.match(SRC) || []).length;
    if (n === 0) continue;
    hits += n;
    if (check) fail("R7-name-fallback", `${file}: ${n} Bulwark name fallback(s) remain`);
    else writeFileSync(file, text.replace(SRC, (s, g) => `"Webmail"!==${g}?${g}:"SuzuMail"`));
  }
  if (!check && hits > 0 && hits < 3) fail("R7-name-fallback", `only ${hits} hit(s), expected >= 3`);
  if (!check && hits === 0 && !allJs.some((f) => readFileSync(f, "utf8").includes(':"SuzuMail"')))
    fail("R7-name-fallback", "neither source nor patched fallback found");
  note("R7-name-fallback", { hits });
}

/* ---------------- R8: MDN UA + WebAuthn RP name ---------------------- */
{
  const pairs = [
    ["; Bulwark Webmail", "; SuzuMail"],
    ['rp:{name:"Bulwark Webmail"', 'rp:{name:"SuzuMail"'],
  ];
  for (const [src, dst] of pairs) {
    let hits = 0;
    for (const file of allJs) {
      const text = readFileSync(file, "utf8");
      const n = text.split(src).length - 1;
      if (n === 0) continue;
      hits += n;
      if (check) fail("R8-outbound-id", `${file}: still contains ${JSON.stringify(src)}`);
      else writeFileSync(file, text.split(src).join(dst));
    }
    if (!check && hits === 0) fail("R8-outbound-id", `source not found anywhere: ${JSON.stringify(src)}`);
    note("R8-outbound-id", { src, hits });
  }
}

/* ---------------- R10: hardcoded display strings outside bundles ---- */
{
  // Exact-literal display strings in client/server code (not locale
  // bundles): theme author credit, logo alt text, the OAuth dynamic
  // client registration name shown on consent screens, the sidebar
  // about-button alt fallback, and the admin add-server help text.
  // Program identifiers in the same files (bulwark-mobile client id,
  // X-Bulwark-* headers, BulwarkMetadata) are deliberately not matched.
  const pairs = [
    ['author:"Bulwark"', 'author:"SuzuMail"'],
    ['alt:"Bulwark Mail"', 'alt:"SuzuMail"'],
    ['client_name:"Bulwark Webmail"', 'client_name:"SuzuMail"'],
    ["for Bulwark's server only", "for SuzuMail's server only"],
    ["Where Bulwark's server reaches this server", "Where SuzuMail's server reaches this server"],
    ["registers a client for Bulwark Mobile:", "registers a client for SuzuMail Mobile:"],
    // iCalendar PRODID written into generated .ics data (contract F:
    // locally generated product identifiers are rebranded).
    ["PRODID:-//Bulwark Mail//Bulwark Webmail//EN", "PRODID:-//SuzuMail//SuzuMail Webmail//EN"],
    // Middleware shared-store holding pages (boot/error states).
    ["Bulwark is starting and connecting to its shared store.", "SuzuMail is starting and connecting to its shared store."],
    ["Bulwark lost its shared store data", "SuzuMail lost its shared store data"],
    ["This Bulwark instance has local data", "This SuzuMail instance has local data"],
    ["Bulwark does not use its shared store because", "SuzuMail does not use its shared store because"],
    // Connector / add-server flow labels (en copies; other languages
    // of this mini-dictionary stay as other-language residuals).
    ["Address of the Bulwark server", "Address of the SuzuMail server"],
    ["Allow a Bulwark server on plain http", "Allow a SuzuMail server on plain http"],
    ['"Bulwark server"', '"SuzuMail server"'],
  ];
  for (const [src, dst] of pairs) {
    let hits = 0;
    for (const file of allJs) {
      const text = readFileSync(file, "utf8");
      const n = text.split(src).length - 1;
      if (n === 0) continue;
      hits += n;
      if (check) fail("R10-hardcoded", `${file}: still contains ${JSON.stringify(src)}`);
      else writeFileSync(file, text.split(src).join(dst));
    }
    if (!check && hits === 0) fail("R10-hardcoded", `source not found anywhere: ${JSON.stringify(src)}`);
    note("R10-hardcoded", { src, hits });
  }
  // Sidebar about-button alt fallback: `?s:"Bulwark"` -> `?s:"SuzuMail"`.
  const SRC = /\?([A-Za-z_$][\w$]*):"Bulwark"/g;
  let hits = 0;
  for (const file of allJs) {
    const text = readFileSync(file, "utf8");
    const n = (text.match(SRC) || []).length;
    if (n === 0) continue;
    hits += n;
    if (check) fail("R10-hardcoded", `${file}: ${n} alt fallback(s) remain`);
    else writeFileSync(file, text.replace(SRC, (s, g) => `?${g}:"SuzuMail"`));
  }
  if (!check && hits === 0) fail("R10-hardcoded", "no ?x:\"Bulwark\" alt fallback found");
  note("R10-hardcoded", { altFallback: hits });
}

/* ---------------- R11: client-side browser-language negotiation ----- */
{
  // The client locale resolver (module 669241 and its server copy)
  // negotiates navigator.languages on first visit and would flip a ja
  // browser to Japanese AFTER the (zh) SSR render. Contract D forbids
  // the browser language from deciding the first default, so the
  // resolver returns its caller-provided fallback (server/document
  // locale) unchanged. A manual choice lives in the settings store /
  // NEXT_LOCALE cookie and never passes through this function.
  const SRC = /if\("u"<typeof navigator\)return ([\w$]+);(for\(let [\w$]+ of navigator\.languages)/g;
  let hits = 0;
  for (const file of allJs) {
    const text = readFileSync(file, "utf8");
    const n = (text.match(SRC) || []).length;
    if (n === 0) continue;
    hits += n;
    if (check) fail("R11-client-locale", `${file}: browser-language negotiation still active`);
    else writeFileSync(file, text.replace(SRC, (s, g, tail) => `return ${g};${tail}`));
  }
  if (!check && hits > 0 && hits < 2) fail("R11-client-locale", `only ${hits} resolver copie(s) patched, expected >= 2 (static + server)`);
  if (!check && hits === 0) fail("R11-client-locale", "resolver source not found — upstream layout changed");
  note("R11-client-locale", { hits });
}

/* ---------------- R12: recovery-confirmation banner loader ---------- */
{
  // 2026-12-06 (验证后移改令): inject a tiny loader for the Suzu-owned
  // /suzu-recovery-banner.js into the app-shell client chunk(s) — the
  // chunk(s) carrying the mail layout's "Skip to message list" link,
  // which load on every authenticated mail page. The banner script
  // itself lives in public/ (see Dockerfile COPY) and does the work:
  // find the recovery-confirmation marker mail via Bulwark's own JMAP
  // proxy and render the top banner until the user confirms.
  // Idempotent via the marker comment; fail-loud when neither the
  // anchor nor the marker can be found (upstream layout changed).
  const MARKER = "suzu-recovery-banner-loader";
  const LOADER =
    `/*${MARKER}*/(function(){try{var s=document.createElement("script");` +
    `s.src="/suzu-recovery-banner.js";s.defer=true;` +
    `document.head.appendChild(s);}catch(e){}})();`;
  const ANCHOR = "Skip to message list";
  let injected = 0, already = 0, candidates = 0;
  for (const file of allJs) {
    const text = readFileSync(file, "utf8");
    if (text.includes(MARKER)) { already++; continue; }
    if (!text.includes(ANCHOR)) continue;
    candidates++;
    if (check) {
      fail("R12-banner-loader", `${file}: banner loader not injected`);
      continue;
    }
    writeFileSync(file, text + "\n" + LOADER + "\n");
    injected++;
  }
  if (!check && injected === 0 && already === 0) {
    fail("R12-banner-loader", "no app-shell chunk found (anchor missing) — upstream layout changed");
  }
  if (check && already === 0) {
    fail("R12-banner-loader", "banner loader marker not found in any chunk");
  }
  note("R12-banner-loader", { injected, already, candidates });
}

/* ---------------- R13: reconnect resync (SSE state bookkeeping) ----- */
{
  // processSSEEvent in the JMAP push client (static + server copies):
  //   this.reportedStates[K]!==V&&((T[A]??={})[B]=V,
  //     this.pollingStates[K]=V,          <- removed by this rule
  //     this.reportedStates[K]=V)
  // See the header comment for the failure mode. Backreferences pin
  // every repeated identifier, so the rule only fires on the exact
  // bookkeeping expression, never on checkForStateChanges' own
  // pollingStates advancement (different shape, intentionally kept).
  const SRC =
    /this\.reportedStates\[([\w$]+)\]!==([\w$]+)&&\(\(([\w$]+)\[([\w$]+)\]\?\?=\{\}\)\[([\w$]+)\]=\2,this\.pollingStates\[\1\]=\2,this\.reportedStates\[\1\]=\2\)/g;
  const DST =
    /this\.reportedStates\[([\w$]+)\]!==([\w$]+)&&\(\(([\w$]+)\[([\w$]+)\]\?\?=\{\}\)\[([\w$]+)\]=\2,this\.reportedStates\[\1\]=\2\)/;
  applyRule(
    "R13-resync",
    allJs,
    (text) => {
      const n = (text.match(SRC) || []).length;
      if (n === 0) return { text, hits: 0 };
      return {
        text: text.replace(
          SRC,
          (s, g1, g2, g3, g4, g5) =>
            `this.reportedStates[${g1}]!==${g2}&&((${g3}[${g4}]??={})[${g5}]=${g2},this.reportedStates[${g1}]=${g2})`
        ),
        hits: n,
      };
    },
    {
      minHits: 2,
      targetProbe: (t) => DST.test(t),
    }
  );
}

/* ---------------- R15: confirmed state consumption ----------------- */
{
  // Four sub-patches on the JMAP push client (static + server copies):
  //  A) checkForStateChanges diff loop: fire condition drops the
  //     defined-baseline requirement (first sight fires too), and the
  //     unconditional ledger advance becomes: unchanged -> write (a
  //     value no-op), changed -> register a pending entry bound to
  //     the current ledger object instead of advancing.
  //     Original:
  //       void 0!==l&&l!==o&&((r[n.accountId]??={})[n.stateKey]=o,
  //         this.reportedStates[s]=o),this.pollingStates[s]=o
  //  B) the same function's fire tail gains a re-drive kick:
  //       ...,this.stateChangeCallback?.({...}),this._psKick?.())
  //     _psKick is defined lazily inside sub-patch A's pending
  //     registration (same function, always runs before the tail).
  //  C) networkRequest's successful return is preceded by a
  //     confirmation call (this._psCf ??= (q,w)=>{...})(calls, resp).
  //     Only app traffic reaches networkRequest; the poll path uses
  //     authenticatedFetch directly, so confirmations can only come
  //     from real app refreshes.
  //  D) fetchCurrentStates loses its silent seeding write.
  const SRC_A =
    /void 0!==([\w$]+)&&\1!==([\w$]+)&&\(\(([\w$]+)\[([\w$]+)\.[\w$]+\]\?\?=\{\}\)\[\4\.[\w$]+\]=\2,this\.reportedStates\[([\w$]+)\]=\2\),this\.pollingStates\[\5\]=\2\}Object\.keys/g;
  const DST_A =
    /([\w$]+)!==([\w$]+)&&\(\(([\w$]+)\[([\w$]+)\.[\w$]+\]\?\?=\{\}\)\[\4\.[\w$]+\]=\2,this\.reportedStates\[([\w$]+)\]=\2\),\(\1===\2\?this\.pollingStates\[\5\]=\2:\(\(this\._psP\?\?=\{\}\)\[\5\]=\{v:\2,g:this\.pollingStates\},\(this\._psKick\?\?=\(\)=>\{if\(this\._psT\)return;this\._psN=this\._psN\?\?0;const g=this\.pollingStates;const d=Math\.min\(1e4\*2\*\*this\._psN,6e4\);this\._psN\+\+;this\._psT=setTimeout\(\(\)=>\{this\._psT=null;if\(this\.pollingStates!==g\)return;if\(!this\._psP\|\|!Object\.keys\(this\._psP\)\.length\)\{this\._psN=0;return\}this\.checkForStateChanges\(\)\},d\)\}\)\(\)\)\)\}Object\.keys/;
  const SRC_B =
    /this\.stateChangeCallback\?\.\(\{"@type":"StateChange",changed:([\w$]+)\}\)\)\}catch\{\}/g;
  const DST_B =
    /this\.stateChangeCallback\?\.\(\{"@type":"StateChange",changed:([\w$]+)\}\),this\._psKick\?\.\(\)\)\}catch\{\}/;
  const SRC_D =
    /if\(void 0!==this\.pollingStates\[([\w$]+)\]\)continue;this\.pollingStates\[\1\]=([\w$]+)\.state/g;
  const DST_D =
    /if\(void 0!==this\.pollingStates\[([\w$]+)\]\)continue;/;
  const CF_BODY =
    `(q,w)=>{if(!this._psP)return;const m={};for(const x of q||[])m[x[2]]=x;for(const x of w?.methodResponses??[]){if("error"===x[0])continue;const rq=m[x[2]];if(!rq)continue;const nm=rq[0];if(!/\\/(changes|query|get)$/.test(nm))continue;const ac=rq[1]?.accountId;if(!ac)continue;const k=ac+":"+nm.split("/")[0];const p=this._psP[k];if(p&&p.g===this.pollingStates){this.pollingStates[k]=p.v;delete this._psP[k]}}if(this._psP&&!Object.keys(this._psP).length){if(this._psT){clearTimeout(this._psT);this._psT=null}this._psN=0}}`;
  const patchC = (text) => {
    const i = text.indexOf("async networkRequest(");
    if (i < 0) return { text, hits: 0 };
    const head = text.slice(i, i + 400);
    const cm = head.match(/methodCalls:([\w$]+)/);
    if (!cm) return { text, hits: 0 };
    const tailRe = /return ([\w$]+)\}\}async getQuota/;
    const tm = text.slice(i).match(tailRe);
    if (!tm) return { text, hits: 0 };
    const at = i + tm.index;
    const replacement = `return (this._psCf??=${CF_BODY})(${cm[1]},${tm[1]}),${tm[1]}}async getQuota`;
    return {
      text: text.slice(0, at) + replacement + text.slice(at + tm[0].length),
      hits: 1,
    };
  };
  const DST_C =
    /return \(this\._psCf\?\?=\(q,w\)=>\{if\(!this\._psP\)return;/;
  const patcher = (text) => {
    let hits = 0;
    let out = text;
    const na = (out.match(SRC_A) || []).length;
    if (na > 0) {
      out = out.replace(SRC_A, (s, g1, g2, g3, g4, g5) =>
        `${g1}!==${g2}&&((${g3}[${g4}.accountId]??={})[${g4}.stateKey]=${g2},this.reportedStates[${g5}]=${g2}),(${g1}===${g2}?this.pollingStates[${g5}]=${g2}:((this._psP??={})[${g5}]={v:${g2},g:this.pollingStates},(this._psKick??=()=>{if(this._psT)return;this._psN=this._psN??0;const g=this.pollingStates;const d=Math.min(1e4*2**this._psN,6e4);this._psN++;this._psT=setTimeout(()=>{this._psT=null;if(this.pollingStates!==g)return;if(!this._psP||!Object.keys(this._psP).length){this._psN=0;return}this.checkForStateChanges()},d)})()))}Object.keys`
      );
      hits += na;
    }
    const nb = (out.match(SRC_B) || []).length;
    if (nb > 0) {
      out = out.replace(
        SRC_B,
        (s, g1) =>
          `this.stateChangeCallback?.({"@type":"StateChange",changed:${g1}}),this._psKick?.())}catch{}`
      );
      hits += nb;
    }
    const nd = (out.match(SRC_D) || []).length;
    if (nd > 0) {
      out = out.replace(SRC_D, (s, g1) => `if(void 0!==this.pollingStates[${g1}])continue;`);
      hits += nd;
    }
    const pc = patchC(out);
    if (pc.hits > 0) { out = pc.text; hits += pc.hits; }
    if (hits > 0 && hits !== 4)
      fail("R15-confirmed-consumption", `partial R15 in one file: ${hits}/4 sub-patches`);
    return { text: out, hits };
  };
  applyRule("R15-confirmed-consumption", allJs, patcher, {
    minHits: 8,
    targetProbe: (t) =>
      DST_A.test(t) && DST_B.test(t) && DST_C.test(t) && DST_D.test(t) &&
      !/if\(void 0!==this\.pollingStates\[[\w$]+\]\)continue;this\.pollingStates\[[\w$]+\]=[\w$]+\.state/.test(t),
  });
}

/* ---------------- R9: service worker notification fallback ----------- */
{
  const swPath = join(app, "public", "sw.js");
  const pairs = [
    ['focusNotificationTitle || "Bulwark"', 'focusNotificationTitle || "SuzuMail"'],
    ["opened in Bulwark.", "opened in SuzuMail."],
  ];
  const text = readFileSync(swPath, "utf8");
  let out = text, hits = 0;
  for (const [src, dst] of pairs) {
    if (out.includes(src)) { out = out.split(src).join(dst); hits++; }
    else if (!out.includes(dst)) fail("R9-sw", `sw.js string not found: ${src}`);
  }
  if (hits > 0) {
    if (check) fail("R9-sw", `${hits} sw.js fallback(s) unpatched`);
    else writeFileSync(swPath, out);
  }
  note("R9-sw", { hits });
}

console.log(JSON.stringify({ mode: check ? "check" : "patch", failures }));
if (failures > 0) process.exit(check ? 1 : 2);
