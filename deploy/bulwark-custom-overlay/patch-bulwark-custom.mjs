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
 *   R16 Merge-confirmed state consumption (2026-12-07, feature-gap
 *       batch R5; replaces R15, whose network-layer confirmation was
 *       rejected at GPT R4 review — a successful response is not a
 *       merge; R14's time-based deferral was rejected at R3 and never
 *       deployed): checkForStateChanges has the symmetric flaw on the
 *       poll path — it advances pollingStates the moment it fires a
 *       StateChange, with no confirmation that the app layer actually
 *       merged the change. If every app refresh leg then fails
 *       transiently (verified live on the R13-only build), the change
 *       is consumed exactly as in the R13 case. R16 ties consumption
 *       to the mail store's own merge commit:
 *       (a) the diff loop fires on first sight of a state key too
 *       (no silent seeding anywhere — fetchCurrentStates' seeding
 *       write is removed as well), and for a changed key it only
 *       REGISTERS a pending entry {state, ledgerObject, regSeq}
 *       instead of advancing pollingStates;
 *       (b) R16-W: the store worker's sync engine emits a
 *       "suzuMerged" event when a sync_state row reaches
 *       state === target — setSyncState runs inside the same DB
 *       transaction as the data merge, so this is the store's own
 *       commit receipt for that account+type target;
 *       (c) R16-E: the main-thread store client records suzuMerged
 *       signals in globalThis.__suzuMerged with a global sequence;
 *       the push client confirms a pending only on a signal with
 *       seq > its registration sequence, state === pending state,
 *       same ledger generation (see the R16 block comment);
 *       (d) unconfirmed pendings are re-driven by a per-generation
 *       backoff re-check (10 s doubling, 60 s cap) whose step
 *       re-arms before invoking the check, so rate-limit / in-flight
 *       / exception exits cannot break the chain. Nothing is ever
 *       consumed by time or by network success alone. Drafts and
 *       the outbox are untouched.
 *   R27 One-click device setup loader (2026-12-07, ONECLICK-01):
 *       appends a marker-tagged loader for /suzu-oneclick.js to the
 *       app-shell chunk(s), same anchor as R12. The script is
 *       Suzu-owned (public/, copied by the Dockerfile); it adds a
 *       "Device setup" entry to the settings navigation whose modal
 *       offers the per-account signed .mobileconfig download
 *       (suzumail-configsvc, /config/mobileconfig) for Apple devices
 *       and autodiscovery-based setup guidance for Outlook/Android.
 *   R28 One-click loader for the settings shell (2026-12-07,
 *       ONECLICK-01): live verification showed /settings/* pages do
 *       NOT load the mail app-shell chunk R12/R27 anchor on, so the
 *       entry never appeared where it belongs. R28 appends the same
 *       loader (self-guarded against double injection) to the
 *       settings-tab component chunks, anchored on the literal
 *       "settings-tab-" testid prefix.
 *   R27/R28 loader unification (2026-12-08, ONECLICK-01 R2 rework
 *       M-05): both rules now emit ONE identical loader body (see
 *       oneclickLoader below the R26 block). The pre-R2 R27 loader
 *       created the script tag unconditionally while R28 checked
 *       for an existing tag first; when both shells' chunks executed
 *       in one document (login page -> post-login mail shell), the
 *       script was fetched and executed twice (measured: 2 tags,
 *       2 fetches; only the JS boot-once guard prevented a double
 *       init). The unified loader no-ops when the tag exists and
 *       removes the tag on load error so a later loader pass can
 *       retry. Check mode also binds each marker to its anchor: a
 *       marker counts only in a chunk that carries the rule's
 *       anchor, so a stray marker elsewhere no longer passes.
 *   R29 Topbar search Enter submission (2026-12-09, PC02-SEARCH-01):
 *       the mail search box (shared SearchBar component, module
 *       858589) relies SOLELY on implicit form submission for Enter:
 *       its keydown handler never submits explicitly, so in any
 *       environment where the Enter keydown does not produce the
 *       browser's implicit-submission default action (headless /
 *       embedded webviews, automation-driven key events), pressing
 *       Enter after typing a query is a silent no-op -- no submit
 *       event, no JMAP Email/query is ever issued, and the list
 *       never changes (the PC02-SEARCH-01 symptom at 100k mails;
 *       the server-side JMAP search itself is correct and fast
 *       whenever a submit actually occurs). R29 makes Enter submit
 *       explicitly at keydown: when no suggestion is highlighted,
 *       Enter (outside IME composition) calls
 *       e.target.form.requestSubmit(), which runs the form's own
 *       onSubmit closure (same query/clear semantics as a native
 *       submit), and preventDefault() suppresses the native
 *       implicit submission so the search fires exactly once.
 *       Both keydown branches are patched: the suggestions-closed
 *       early-return branch and the suggestions-open ternary chain
 *       (after the highlighted-suggestion Enter case). Fail-loud
 *       like every other rule; the two source fragments are unique
 *       in the upstream bundle.
 *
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

/* ---------------- R16: merge-confirmed state consumption ------------ */
{
  // R16 replaces R15 (GPT R4 verdict: a successful network response is
  // not proof that the app layer merged the target state; R15's
  // networkRequest hook could be satisfied by unrelated reads, stale
  // responses, or responses belonging to an older session generation).
  //
  // Confirmation now comes from the mail store itself (see R16-W /
  // R16-E below): the store worker emits a "suzuMerged" event when a
  // sync_state row reaches state === target. R17 amendments (GPT R5
  // verdict, M-01-R1/R2/R4-cleanup):
  //  - setSyncState runs INSIDE the caller's DB transaction, so the
  //    emission is buffered while a transaction is open and flushed
  //    only after the outermost transaction COMMITs; a rollback
  //    discards it. Only then is the signal a commit receipt.
  //  - Every engine event is stamped with a per-instance id
  //    (__suzuInst). The main-thread store client records suzuMerged
  //    signals in globalThis.__suzuMerged as {state, inst, seq} and
  //    tracks the current instance per account in __suzuCurInst.
  //  - A pending's q is the registry's global sequence watermark at
  //    registration time (ONE clock domain — the R16 client-local
  //    _psQ counter made seq > q meaningless), and the pending also
  //    captures the store instance current for its account; the
  //    reconciler additionally deletes stale-generation pendings,
  //    and the re-drive stop check counts only current-generation
  //    pendings.
  //
  // Sub-patches on the JMAP push client (static + server copies):
  //  A) diff loop: first sight fires too; changed keys register a
  //     pending {v, g: ledger object, q: registry watermark,
  //     i: store instance, a: account id} instead of advancing the
  //     ledger; registration arms the re-drive (per-generation timer
  //     state in a WeakMap; the step re-arms BEFORE invoking the
  //     check, so rate-limit / in-flight / exception /
  //     empty-response exits can never kill the chain).
  //  B) fire tail gains the re-drive kick.
  //  R) checkForStateChanges reconciles pendings against the merged
  //     registry at entry and again after the poll fetch returns.
  //  D) fetchCurrentStates loses its silent seeding write.
  const RC_BODY =
    `()=>{if(!this._psP)return;const M=globalThis.__suzuMerged??{};const C=globalThis.__suzuCurInst??{};const DD=globalThis.__suzuDirectDone??{};const mf=globalThis.__suzuModeFor;for(const k of Object.keys(this._psP)){const p=this._psP[k];if(p.g!==this.pollingStates){delete this._psP[k];continue}if(mf&&mf(p.a)==="direct"){const dd=DD[k];if(dd&&dd.state===p.v&&dd.seq>p.q&&dd.ld===this.pollingStates&&dd.md==="direct"){this.pollingStates[k]=p.v;delete this._psP[k]}continue}const cur=C[p.a];if(cur&&p.i!==cur.i){p.i=cur.i;p.q=globalThis.__suzuMergedSeq??0}const m=M[k];if(m&&p.i&&m.inst===p.i&&m.state===p.v&&m.seq>p.q){this.pollingStates[k]=p.v;delete this._psP[k]}}}`;
  const KICK_BODY =
    `()=>{const g=this.pollingStates;const W=(this._psW??=new WeakMap);let s=W.get(g);if(!s){s={t:null,n:0,att:{}};W.set(g,s)}if(s.t)return;const dir=()=>{try{const mf=globalThis.__suzuModeFor;return!!mf&&mf(this.accountId)==="direct"}catch{return!1}};const pend=()=>this._psP?Object.values(this._psP).filter(p=>p.g===g):[];const fresh=()=>pend().some(p=>(s.att[p.a+"|"+p.v]??0)<6);const arm=()=>{const d=Math.min(1e4*2**s.n,6e4);s.n++;if(dir())for(const p of pend()){const k=p.a+"|"+p.v;s.att[k]=(s.att[k]??0)+1}s.t=setTimeout(step,d)};const wd=()=>{s.t=setTimeout(()=>{s.t=null;if(this.pollingStates!==g)return;if(!pend().length){s.n=0;s.att={};return}this.checkForStateChanges();const k=this._psKick;k&&k()},6e4)};const step=()=>{s.t=null;if(this.pollingStates!==g)return;if(!pend().length){s.n=0;s.att={};return}if(dir()&&!fresh()){wd();return}arm();this.checkForStateChanges()};if(dir()&&!fresh()){if(pend().length)wd();return}arm()}`;
  const SRC_A =
    /void 0!==([\w$]+)&&\1!==([\w$]+)&&\(\(([\w$]+)\[([\w$]+)\.[\w$]+\]\?\?=\{\}\)\[\4\.[\w$]+\]=\2,this\.reportedStates\[([\w$]+)\]=\2\),this\.pollingStates\[\5\]=\2\}Object\.keys/g;
  // R21: the probe checks the registration expression by regex and
  // the mode-aware kick body (R21 M-05) by its distinctive fragments.
  const DST_A = {
    test: (t) =>
      /([\w$]+)!==([\w$]+)&&\(\(([\w$]+)\[([\w$]+)\.[\w$]+\]\?\?=\{\}\)\[\4\.[\w$]+\]=\2,this\.reportedStates\[([\w$]+)\]=\2\),/.test(t) &&
      t.includes("g:this.pollingStates,q:(globalThis.__suzuMergedSeq??0)") &&
      t.includes('.stateKey!=="Email"') &&
      t.includes("_psKick??=") &&
      t.includes("__suzuModeFor") &&
      t.includes("s.att[p.a+"),
  };
  const SRC_B =
    /this\.stateChangeCallback\?\.\(\{"@type":"StateChange",changed:([\w$]+)\}\)\)\}catch\{\}/g;
  const DST_B =
    /this\.stateChangeCallback\?\.\(\{"@type":"StateChange",changed:([\w$]+)\}\),this\._psKick\?\.\(\)\)\}catch\{\}/;
  const SRC_D =
    /if\(void 0!==this\.pollingStates\[([\w$]+)\]\)continue;this\.pollingStates\[\1\]=([\w$]+)\.state/g;
  const DST_D =
    /if\(void 0!==this\.pollingStates\[([\w$]+)\]\)continue;/;
  const SRC_R1 = /async checkForStateChanges\(\)\{if\(this\.isRateLimited\(\)\)return;/g;
  const DST_R1 =
    /async checkForStateChanges\(\)\{\(this\._psRc\?\?=\(\)=>\{if\(!this\._psP\)return;const M=globalThis\.__suzuMerged/;
  const SRC_R2 = /let ([\w$]+)=\{\.\.\.([\w$]+)\};try\{let ([\w$]+)=\{\},([\w$]+)=await this\.fetchPolledStateResponses\(\);if\(this\.pollingStates!==\2\)return;for\(let/g;
  const DST_R2 =
    /let [\w$]+=\{\.\.\.[\w$]+\};try\{let [\w$]+=\{\},[\w$]+=await this\.fetchPolledStateResponses\(\);if\(this\.pollingStates!==[\w$]+\)return;this\._psRc\?\.\(\);for\(let/;
  // R22 (feature-gap batch R9 live completion, M-05): SSE-delivered
  // changes must also register the sync obligation in direct mode.
  // processSSEEvent fires the callback gated on reportedStates and
  // never touches the ledger; in a single-account session with SSE
  // up, upstream runs NO periodic check (the polling fallback starts
  // only when SSE cannot connect; the slow poll only for secondary
  // accounts), so a change whose app-layer fetch fails beyond the
  // app's own retries is lost to the session (live-proven on
  // suzu.19: 503/network failure windows with SSE alive never
  // converged until an unrelated new change arrived). _psReg
  // registers a pending for every fired change whose account the
  // shipped gate classifies as direct, and arms the kick. The
  // discharge basis is NOT the re-check itself (GPT R9 rejected
  // R22's poll-success discharge as the R14/R15 fallacy): it is
  // the mail store's recorded sync completion — see sub-patch H
  // below. Store mode is untouched: no registration, and its
  // discharge remains the store engine's merged receipts.
  const REG_BODY =
    `(t)=>{try{const mf=globalThis.__suzuModeFor;if(!mf)return;for(const[a,ts]of Object.entries(t)){if(mf(a)!=="direct")continue;for(const[ty,v]of Object.entries(ts)){if(!v)continue;if(ty!=="Email"&&ty!=="Mailbox")continue;const k=a+":"+ty;(this._psP??={})[k]=(this._psP[k]?.v===v&&this._psP[k].g===this.pollingStates)?this._psP[k]:{v,g:this.pollingStates,q:(globalThis.__suzuMergedSeq??0),i:(globalThis.__suzuCurInst??{})[a]?.i,a};(this._psKick??=${KICK_BODY})()}}}catch{}}`;
  const SRC_SSE =
    /if\(Object\.keys\(([\w$]+)\)\.length>0\)\{let ([\w$]+)=\{\.\.\.([\w$]+),changed:\1\};\(0,([\w$]+)\.mH\)\(\)\?\.stateChange\?\.\(this,\2\),this\.stateChangeCallback\?\.\(\2\)\}/g;
  const DST_SSE = /_psReg\?\?=\(t\)=>\{try\{const mf=globalThis\.__suzuModeFor/;
  // R23 (GPT R9 verdict, M-05-DISCHARGE): the direct-mode discharge
  // basis is the mail store's own sync completion. handleStateChange
  // — the app's StateChange refresh task, bundled in the same two
  // chunks — maintains two commit-on-success cursors in the email
  // store: emailListSync {state, accountId} (advanced by
  // applyEmailDelta's completed changes walk, or set from a full
  // refreshCurrentMailbox query result) and mailboxSyncStates[acct]
  // (applyMailboxDelta commits it only when its walk fully
  // succeeds; any failure returns false before the commit). A
  // recorder at the head of the handler's finally, gated on the
  // handler's own error variable being null, reads the cursors
  // back into globalThis.__suzuDirectDone {state, seq} — seq in
  // the registry's single clock domain — and reconciles the
  // client at once. _psRc discharges a direct pending only on an
  // exact recorded state match newer than registration: a
  // successful state query, or the callback having fired, never
  // discharges (R22's poll-success discharge is removed).
  // R24 (GPT R10 verdict, M-05-R1/R2): three tightenings.
  // (1) Generation binding: each completion record carries ld,
  // the recording client's ledger object (its pollingStates);
  // _psRc requires dd.ld === this.pollingStates, so a refresh
  // task of a previous client generation cannot confirm a
  // pending of the current one.
  // (2) Strict mode isolation: when the probe classifies the
  // pending's account as direct, _psRc consults ONLY direct
  // completion records (no fall-through to store receipts —
  // a retired store instance's late signal can never discharge
  // a direct obligation); in store mode only store receipts
  // count, as before.
  // (3) Confirmable-type set: the handler's full source shows
  // only Email (cursor), Mailbox (cursor) and EmailSubmission
  // (awaited legs whose errors set the handler's error
  // variable) have a real completion basis. Calendar,
  // CalendarEvent, SieveScript, ShareNotification,
  // CalendarEventNotification and Thread are refreshed
  // fire-and-forget (not awaited, no cursor), so the recorder
  // no longer records them and direct-mode registration
  // (_psReg and the poll diff loop) skips them: they keep exact
  // upstream semantics — the handler still refreshes them on
  // every event — instead of an unconfirmable obligation or a
  // forged confirmation.
  // R25 (GPT R11 verdict): (i) the generation/mode binding
  // moves to the task's ENTRY: the H step also inserts a
  // snapshot (ledger object + probed mode) at the handler's
  // head — since R26 placed BEFORE the try, in the function
  // scope, so the finally recorder can legally read it —
  // and records carry {ld: snapshotLedger, md: snapshotMode};
  // _psRc additionally requires md === "direct". A task that
  // started under ledger G1 keeps its G1 label even if the
  // ledger is replaced mid-flight, and a task that started in
  // store mode can never produce a direct completion record.
  // (ii)
  // EmailSubmission leaves the confirmable set: its two
  // refresh functions (refreshScheduledMetadata,
  // fetchScheduledEmails) both catch internally and never
  // throw, so an error-free handler completion does not prove
  // the submission refresh succeeded (GPT R11 offered this
  // exclusion explicitly). The set is now {Email, Mailbox}.
  const SRC_H_HEAD =
    /handleStateChange:async\(([\w$]+),([\w$]+)\)=>\{1===\(([\w$]+)\+=1\)&&([\w$]+)\.nn\.onSyncStateChange\.emit\(\{state:"syncing"\}\);let ([\w$]+)=null;try\{/;
  const DST_H = /;const es=st\.emailListSync;/;
  const recorderBody = (ev, cl, err, get) =>
    `(()=>{if(${err}!==null)return;try{const D=(globalThis.__suzuDirectDone??={});const A=${cl}.getAccountId();const ch=${ev}.changed??{};const put=(ac,ty,st)=>{if(st)D[ac+":"+ty]={state:st,seq:(globalThis.__suzuMergedSeq=(globalThis.__suzuMergedSeq??0)+1),ld:__suzuSnapLd,md:__suzuSnapMd}};const st=${get}();const es=st.emailListSync;if(es&&ch[es.accountId]&&ch[es.accountId].Email)put(es.accountId,"Email",es.state);const ms=st.mailboxSyncStates??{};for(const ac of Object.keys(ch))if(ch[ac]&&ch[ac].Mailbox&&ms[ac])put(ac,"Mailbox",ms[ac]);${cl}._psRc&&${cl}._psRc()}catch{}})()`;
  const patcher = (text) => {
    let hits = 0;
    let out = text;
    const na = (out.match(SRC_A) || []).length;
    if (na > 0) {
      out = out.replace(SRC_A, (s, g1, g2, g3, g4, g5) =>
        `${g1}!==${g2}&&((${g3}[${g4}.accountId]??={})[${g4}.stateKey]=${g2},this.reportedStates[${g5}]=${g2}),(${g1}===${g2}?this.pollingStates[${g5}]=${g2}:(((()=>{try{const mf=globalThis.__suzuModeFor;if(mf&&mf(${g4}.accountId)==="direct"&&${g4}.stateKey!=="Email"&&${g4}.stateKey!=="Mailbox"){this.pollingStates[${g5}]=${g2};return 0}}catch{}return 1})())?((this._psP??={})[${g5}]=(this._psP[${g5}]?.v===${g2}&&this._psP[${g5}].g===this.pollingStates)?this._psP[${g5}]:{v:${g2},g:this.pollingStates,q:(globalThis.__suzuMergedSeq??0),i:(globalThis.__suzuCurInst??{})[${g4}.accountId]?.i,a:${g4}.accountId},(this._psKick??=${KICK_BODY})()):0))}Object.keys`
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
    const nr1 = (out.match(SRC_R1) || []).length;
    if (nr1 > 0) {
      out = out.replace(SRC_R1, () =>
        `async checkForStateChanges(){(this._psRc??=${RC_BODY})();if(this.isRateLimited())return;`
      );
      hits += nr1;
    }
    const nr2 = (out.match(SRC_R2) || []).length;
    if (nr2 > 0) {
      out = out.replace(SRC_R2, (s, g1, g2, g3, g4) =>
        `let ${g1}={...${g2}};try{let ${g3}={},${g4}=await this.fetchPolledStateResponses();if(this.pollingStates!==${g2})return;this._psRc?.();for(let`
      );
      hits += nr2;
    }
    const ns = (out.match(SRC_SSE) || []).length;
    if (ns > 0) {
      out = out.replace(SRC_SSE, (s, g1, g2, g3, g4) =>
        `if(Object.keys(${g1}).length>0){let ${g2}={...${g3},changed:${g1}};(0,${g4}.mH)()?.stateChange?.(this,${g2}),this.stateChangeCallback?.(${g2}),(this._psReg??=${REG_BODY})(${g1})}`
      );
      hits += ns;
    }
    const nh = (() => {
      const hm = SRC_H_HEAD.exec(out);
      SRC_H_HEAD.lastIndex = 0;
      if (!hm) return 0;
      const gm = /([\w$]+)\(\)\.emailListSync/.exec(out.slice(hm.index, hm.index + 1500));
      if (!gm)
        fail("R16-merge-confirmed-consumption", "handleStateChange head found but its emailListSync read was not");
      let did = 0;
      // R25 (GPT R11 verdict, M-05-R1-a/b): capture the task's
      // generation (ledger object) and mode AT ENTRY, before any
      // await. The finally recorder stamps records with this
      // snapshot; a completion-time read of the ledger would
      // mislabel an in-flight task after a mid-flight ledger
      // replacement.
      // R26 (GPT R12 verdict, M-05-R1-SCOPE): the snapshot must
      // be declared BEFORE the try, in the function scope —
      // a const declared inside the try block is not visible
      // in the sibling finally block (the R25 placement threw
      // a ReferenceError that the recorder's own catch
      // swallowed, so no completion record was ever written).
      const headEnd = hm.index + hm[0].length;
      if (!out.includes("const __suzuSnapLd=")) {
        const snap =
          `const __suzuSnapLd=${hm[2]}.pollingStates,__suzuSnapMd=(()=>{try{const mf=globalThis.__suzuModeFor;return mf?mf(${hm[2]}.getAccountId()):"unknown"}catch{return "unknown"}})();`;
        const insertAt = headEnd - "try{".length;
        out = out.slice(0, insertAt) + snap + out.slice(insertAt);
        did = 1;
      }
      const esc = (x) => x.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const finRe = new RegExp(
        `finally\\{${esc(hm[3])}-=1,null!==${esc(hm[5])}\\?${esc(hm[4])}\\.nn\\.onSyncStateChange\\.emit\\(\\{state:"error",error:${esc(hm[5])}\\}\\):0===${esc(hm[3])}&&${esc(hm[4])}\\.nn\\.onSyncStateChange\\.emit\\(\\{state:"idle"\\}\\)\\}`
      );
      if (!finRe.test(out)) {
        // Already patched (the --check pass re-runs the patcher on
        // patched files): the finally now opens with the recorder.
        if (out.includes("__suzuDirectDone") && DST_H.test(out)) return did;
        fail("R16-merge-confirmed-consumption", "handleStateChange head found but its finally was not");
      }
      const rec = recorderBody(hm[1], hm[2], hm[5], gm[1]);
      out = out.replace(finRe, (s) => `finally{${rec};${s.slice(8)}`);
      return 1;
    })();
    hits += nh;
    if (hits > 0 && hits !== 7)
      fail("R16-merge-confirmed-consumption", `partial R16 in one file: ${hits}/7 sub-patches`);
    return { text: out, hits };
  };
  applyRule("R16-merge-confirmed-consumption", allJs, patcher, {
    minHits: 14,
    targetProbe: (t) =>
      DST_A.test(t) && DST_B.test(t) && DST_D.test(t) && DST_R1.test(t) && DST_R2.test(t) && DST_SSE.test(t) && DST_H.test(t) &&
      t.includes("const __suzuSnapLd=") &&
      !/if\(void 0!==this\.pollingStates\[[\w$]+\]\)continue;this\.pollingStates\[[\w$]+\]=[\w$]+\.state/.test(t),
  });
}

/* ---------------- R16-E: merged-signal registry -------------------- */
{
  // The main-thread store client receives store-worker events on two
  // paths (direct worker message; BroadcastChannel relay). Both gain
  // a registry write for "suzuMerged" events BEFORE the app's own
  // onEvent forwarding, in every bundled copy of the client class.
  // R20 (feature-gap batch R8, live-store verification): the registry
  // is keyed in TWO identifier domains. The store side names accounts
  // by their store key ("user@server"), while the push client looks
  // the current instance up by the JMAP account id (its this.accountId
  // = session primaryAccounts["urn:ietf:params:jmap:mail"]) — the
  // domain the merged signals themselves are keyed by. The R18/R19
  // announcement carried only the store key, so in the live store the
  // push client's lookup missed on every pending and nothing ever
  // confirmed (fault injection had modelled both sides with one key).
  // The announcement now also carries the engine's JMAP account id
  // (W3 __jm), and this registry records the accepted instance under
  // BOTH keys; retire clears both keys and the JMAP-prefixed merged
  // signals. Acceptance is still decided solely by the announcement
  // (epoch-monotonic, on the canonical store-key record); business
  // events never move the current instance.
  // R21 (GPT R8 verdict, M-01-R2-c): retire additionally writes a
  // tombstone for the retiring instance into globalThis.__suzuDead
  // (both domains). An announcement whose instance is tombstoned
  // is rejected outright — a retired instance can never resurrect
  // through a late announcement copy (the owner's client receives
  // announcements on two paths whose relative order is not
  // guaranteed), while a different instance (rebuilt account DB,
  // fresh UUID) is accepted under the normal rules even at
  // epoch 1.
  // R23 (GPT R9 verdict): the tombstone is a SET of retired
  // instance ids per scope, not a single last-retiree record —
  // with a single record, A's tombstone was overwritten when B
  // retired, and A's late announcement could resurrect it after
  // two consecutive rebuilds. Every retire event now records its
  // instance in the set (matched or not; only the identity
  // clearing still requires the current-instance match), and the
  // announcement check is set membership.
  const REG =
    `((e.event&&((e.event.type==="suzuStoreInstance"&&e.event.__suzuEpoch&&((()=>{const C=(globalThis.__suzuCurInst??={});const D=(globalThis.__suzuDead??={});const dead=D[e.event.account]??(e.event.jmap?D[e.event.jmap]:void 0);if(dead&&(e.event.__suzuInst in dead))return !0;const cur=C[e.event.account];if(!cur||e.event.__suzuEpoch>cur.e||(e.event.__suzuEpoch===cur.e&&e.event.__suzuInst===cur.i)){const rec={i:e.event.__suzuInst,e:e.event.__suzuEpoch};C[e.event.account]=rec;if(e.event.jmap)C[e.event.jmap]=rec}return !0})()),(e.event.type==="suzuStoreRetire"&&((()=>{const D=(globalThis.__suzuDead??={});(D[e.event.account]??(D[e.event.account]={}))[e.event.__suzuInst]=e.event.__suzuEpoch;if(e.event.jmap)(D[e.event.jmap]??(D[e.event.jmap]={}))[e.event.__suzuInst]=e.event.__suzuEpoch;return !0})())&&((globalThis.__suzuCurInst?.[e.event.account]?.i===e.event.__suzuInst)||(e.event.jmap&&globalThis.__suzuCurInst?.[e.event.jmap]?.i===e.event.__suzuInst))&&((delete globalThis.__suzuCurInst[e.event.account]),(e.event.jmap?delete globalThis.__suzuCurInst[e.event.jmap]:!0),(globalThis.__suzuMerged&&Object.keys(globalThis.__suzuMerged).forEach(k=>{if(k.startsWith((e.event.jmap||e.event.account)+":"))delete globalThis.__suzuMerged[k]})),!0)),e.event.type==="suzuMerged"&&((globalThis.__suzuMerged??={})[e.event.jmap+":"+e.event.stateType]={state:e.event.state,inst:e.event.__suzuInst,seq:(globalThis.__suzuMergedSeq=(globalThis.__suzuMergedSeq??0)+1)})))),!0)`;
  const SRC_E1 = /case"event":this\.options\.onEvent\?\.\(e\.event\)\}\}/g;
  const SRC_E2 = /case"event":this\.isOwner\|\|this\.options\.onEvent\?\.\(e\.event\);break;/g;
  const DST_E1 = /suzuStoreInstance"&&e\.event\.__suzuEpoch&&\(\(\(\)=>\{const C=\(globalThis\.__suzuCurInst/;
  const DST_E2 = /\[e\.event\.jmap\+":"\+e\.event\.stateType\]=\{state:e\.event\.state,inst:e\.event\.__suzuInst,seq:\(globalThis\.__suzuMergedSeq=\(globalThis\.__suzuMergedSeq\?\?0\)\+1\)\}/;
  const patcher = (text) => {
    let hits = 0;
    let out = text;
    const n1 = (out.match(SRC_E1) || []).length;
    if (n1 > 0) {
      out = out.replace(SRC_E1, () => `case"event":${REG},this.options.onEvent?.(e.event)}}`);
      hits += n1;
    }
    const n2 = (out.match(SRC_E2) || []).length;
    if (n2 > 0) {
      out = out.replace(SRC_E2, () => `case"event":${REG},this.isOwner||this.options.onEvent?.(e.event);break;`);
      hits += n2;
    }
    if (hits > 0 && hits !== 2)
      fail("R16-E-merged-registry", `partial R16-E in one file: ${hits}/2 sites`);
    return { text: out, hits };
  };
  applyRule("R16-E-merged-registry", allJs, patcher, {
    minHits: 8,
    targetProbe: (t) => DST_E1.test(t) && DST_E2.test(t),
  });
}

/* ---------------- R21-M: runtime-mode probe (GPT R8, M-05) --------- */
{
  // The push client's re-drive kick (R16) must bound itself in
  // direct mode — the product default, where the offline store is
  // disabled and no merged receipts exist — while keeping its
  // unbounded store-mode behaviour. The mode of a JMAP account id is
  // decided by the app's OWN gate: the gating module (bundled into
  // four chunks) exports gate(appAccountId) = enabled(appAccountId)
  // && supported(appAccountId) — SK.enabled membership plus the
  // storage-supported conditions. This rule installs
  // globalThis.__suzuModeFor(jmapId) in that same module (it alone
  // has both the gate and useAuthStore in scope): it maps the JMAP
  // id back to the client account id via the connected clients
  // (falling back to the active client) and answers "store",
  // "direct", or "unknown" (unresolvable -> the kick keeps its
  // store-mode behaviour; absence of the probe likewise).
  const SRC_GATE =
    /function ([\w$]+)\(([\w$]+)\)\{return!!\2&&([\w$]+)\.SK\.getState\(\)\.enabled\.includes\(\2\)&&([\w$]+)\(\2\)\}/g;
  const probeBody = (gate, auth) =>
    `{const A=${auth};if(A&&A.useAuthStore&&A.useAuthStore.getState)globalThis.__suzuModeFor=j=>{try{const t=A.useAuthStore.getState();const mp=t.getAllConnectedClients?t.getAllConnectedClients():null;if(mp)for(const [id,cl] of mp){if(!cl)continue;const ja=cl.accountId??(cl.getAccountId?cl.getAccountId():null);if(ja===j)return ${gate}(id)?"store":"direct"}if(t.client&&t.activeAccountId){const cl=t.client;const ja=cl.accountId??(cl.getAccountId?cl.getAccountId():null);if(ja===j)return ${gate}(t.activeAccountId)?"store":"direct"}return "unknown"}catch{return "unknown"}}}`;
  const patcher = (text) => {
    if (text.includes("__suzuModeFor=")) return { text, hits: 0 };
    const m = SRC_GATE.exec(text);
    SRC_GATE.lastIndex = 0;
    if (!m) return { text, hits: 0 };
    const gi = m.index;
    // Scope the useAuthStore search to the gating module itself:
    // walk back to the module factory start, then brace-match to
    // its end. A neighbouring module's same-named import binding
    // would silently bind the probe to the wrong object.
    let ms = 0;
    for (const mm of text.slice(0, gi).matchAll(/:\(e,t,[\w$]\)=>\{/g)) ms = mm.index;
    let depth = 0, me = text.length;
    for (let i = text.indexOf("{", ms); i < text.length; i++) {
      if (text[i] === "{") depth++;
      else if (text[i] === "}" && --depth === 0) { me = i; break; }
    }
    const mod = text.slice(ms, me);
    const am = [...mod.matchAll(/([\w$]+)\.useAuthStore\.getState/g)];
    if (!am.length)
      fail("R21-M-mode-probe", "gate found but its module never references useAuthStore");
    const auth = am[0][1];
    const out =
      text.slice(0, gi + m[0].length) + probeBody(m[1], auth) + text.slice(gi + m[0].length);
    return { text: out, hits: 1 };
  };
  applyRule("R21-M-mode-probe", allJs, patcher, {
    minHits: 4,
    targetProbe: (t) => t.includes("__suzuModeFor="),
  });
}

/* ---------------- R16-W: store-worker merged signal ---------------- */
{
  // public/store-worker.js, three anchors (R17 amendments per GPT R5
  // verdict in parentheses):
  //  W1 setSyncState: when a sync_state row reaches state === target
  //     (the target recorded by noteStateChange), the changes walk
  //     for that account+type has been fully applied, so the engine
  //     emits {type:"suzuMerged", jmap, stateType, state}. The
  //     emission sits outside the no-change guard, so re-noting an
  //     already-reached target re-emits. (R17/M-01-R1: setSyncState
  //     runs INSIDE the caller's DB transaction, so the emission is
  //     buffered on the db object while a transaction is open and
  //     only flushed by W2 after the outermost COMMIT; a rollback
  //     discards it. Outside any transaction the write is already
  //     durable, so it emits immediately.)
  //  W2 db.transaction wrapper: after the transaction helper returns
  //     successfully at depth 0, drain the buffered signal thunks;
  //     on throw, clear the buffer and rethrow. Nested transaction
  //     calls return at depth > 0 and never drain.
  //  W3 engine emitter: every engine event is stamped with a
  //     per-instance id (__suzuInst, a random UUID minted when the
  //     engine is constructed), binding each signal to the store
  //     instance and account scope that produced it (R17/M-01-R2).
  //     R18 (GPT R6 verdict, M-01-R2-IDENTITY): the wrapper also
  //     announces the instance ONCE, as a dedicated lifecycle event
  //     {type:"suzuStoreInstance", account, __suzuInst, __suzuEpoch},
  //     ahead of the instance's first operational event. Only this
  //     lifecycle event may establish the current instance in the
  //     main thread (R18-E); business events never move it.
  //  W4 engine constructor tail: the instance epoch — a counter
  //     persisted in the account DB's own meta table (__suzu_epoch),
  //     incremented once per engine construction. Engines are only
  //     constructed by the lock-holding store owner for that
  //     account, so epochs strictly increase across legitimate
  //     takeovers, survive worker restarts, and cannot be minted
  //     by a retired instance. The emitter wrapper reads the epoch
  //     lazily (this.__suzuEpoch), so the announcement carries the
  //     epoch assigned at the end of construction.
  //     R19 (GPT R7 verdict, M-01-R2-a/b/c): three lifecycle
  //     boundaries — (a) the one-shot announcement can be missed
  //     by a tab that joins after the owner announced: the wrapper
  //     exposes engine.__suzuAnnounce, and W5 calls it from
  //     Un.openAccount's existing-engine branch (the path every
  //     joining client's account open takes through the owner),
  //     so a late joiner receives a fresh owner-originated
  //     announcement; the __an flag is set only after the
  //     announcement emit succeeds. (b) if the W4 epoch write
  //     failed (epoch 0), the wrapper retries the allocation on
  //     the event path until it succeeds — no silent permanent
  //     unidentifiable state. (c) W6: Un.closeAccount first emits
  //     a suzuStoreRetire lifecycle event through the closing
  //     engine; R19-E clears that account's current-instance and
  //     merged-signal entries (only when the retiring instance is
  //     the recorded one), so a rebuilt account DB's fresh
  //     epoch-1 announcement is accepted into an empty slot and
  //     no identity survives an account teardown.
  const swPath = join(app, "public", "store-worker.js");
  const SRC_W =
    "updated_at = excluded.updated_at`,[t,n,i.state,i.target,i.phase,a,this.now()])}noteStateChange(t){";
  const DST_W =
    "updated_at = excluded.updated_at`,[t,n,i.state,i.target,i.phase,a,this.now()]);if(i.state&&i.target&&i.state===i.target)(this.db.tx.depth>0?(this.db.__suzuQ??=[]).push(()=>this.emitter({type:\"suzuMerged\",jmap:t,stateType:n,state:i.state})):this.emitter({type:\"suzuMerged\",jmap:t,stateType:n,state:i.state}))}noteStateChange(t){";
  const SRC_W2 = "transaction(t){return Lo(this.tx,n=>this.db.exec(n),t)}";
  const DST_W2 =
    "transaction(t){let r;try{r=Lo(this.tx,n=>this.db.exec(n),t)}catch(e){this.__suzuQ&&(this.__suzuQ.length=0);throw e}if(this.tx.depth===0&&this.__suzuQ&&this.__suzuQ.length){const q=this.__suzuQ;this.__suzuQ=[];for(const f of q)f()}return r}";
  const SRC_W3 = "this.emitter=t.emit??(()=>{})";
  const DST_W3 =
    "this.emitter=((__f,__i)=>{let __an=!1;const __al=()=>{let v=0;try{v=(parseInt(D(this.db,\"__suzu_epoch\")||\"0\")||0)+1;I(this.db,\"__suzu_epoch\",String(v))}catch{v=0}return v};const __jm=()=>{try{return this.session?.primaryAccounts?.[\"urn:ietf:params:jmap:mail\"]??this.defaultJmap??null}catch{return null}};const __ann=()=>{const __ep=this.__suzuEpoch;if(__ep)__f({type:\"suzuStoreInstance\",account:this.account,jmap:__jm(),__suzuInst:__i,__suzuEpoch:__ep})};this.__suzuAnnounce=__ann;this.__suzuRetire=()=>__f({type:\"suzuStoreRetire\",account:this.account,jmap:__jm(),__suzuInst:__i,__suzuEpoch:this.__suzuEpoch});return e=>{let __ep=this.__suzuEpoch;if(!__ep)__ep=this.__suzuEpoch=__al();if(__ep&&!__an){try{__ann();__an=!0}catch{}}__f({...e,__suzuInst:__i,__suzuEpoch:__ep})}})(t.emit??(()=>{}),crypto.randomUUID())";
  // R20 (feature-gap batch R8): W5's hook point does not reach late
  // joiners — a non-owner tab's store client never calls openAccount
  // (only the owner's client opens accounts; joiners talk to the
  // owner through BroadcastChannel RPCs). W7/W8 therefore re-announce
  // from the worker host itself: the first RPC arriving from a
  // previously unseen clientId re-announces every open engine. The
  // announcement is idempotent on the receiving side (epoch-monotonic
  // acceptance), so an extra announce is harmless.
  const SRC_W7 = "account:e})}),Z=new BroadcastChannel(Do)";
  const DST_W7 =
    "account:e})}),globalThis.__suzuJoin=f=>{try{if(!f||f===ko)return;const S=(globalThis.__suzuSeen??=new Set);if(S.has(f))return;S.add(f);for(const a of Se.accounts.values())try{a.engine.__suzuAnnounce?.()}catch{}}catch{}},Z=new BroadcastChannel(Do)";
  const SRC_W8 = "if(t.kind===\"rpc\")try{let n=await xn().call(t.method,t.params);";
  const DST_W8 =
    "if(t.kind===\"rpc\")try{globalThis.__suzuJoin?.(t.from);let n=await xn().call(t.method,t.params);";
  const SRC_W5 = "n.engine.requestSync(),{created:!1}";
  const DST_W5 = "n.engine.requestSync(),n.engine.__suzuAnnounce?.(),{created:!1}";
  const SRC_W6 = "this.accounts.delete(t),await n.engine.close()";
  const DST_W6 = "this.accounts.delete(t),n.engine.__suzuRetire?.(),await n.engine.close()";
  const SRC_W4 = ",this.runScopeHooks()}runScopeHooks(){";
  const DST_W4 =
    ",this.runScopeHooks(),(this.__suzuEpoch=(()=>{const k=\"__suzu_epoch\";let v=0;try{v=(parseInt(D(this.db,k)||\"0\")||0)+1;I(this.db,k,String(v))}catch{v=0}return v})())}runScopeHooks(){";
  let text = readFileSync(swPath, "utf8");
  let changed = false;
  for (const [name, src, dst] of [
    ["setSyncState", SRC_W, DST_W],
    ["dbTransaction", SRC_W2, DST_W2],
    ["emitterStamp", SRC_W3, DST_W3],
    ["epochAssign", SRC_W4, DST_W4],
    ["openAccountReannounce", SRC_W5, DST_W5],
    ["closeAccountRetire", SRC_W6, DST_W6],
    ["joinHookDef", SRC_W7, DST_W7],
    ["joinHookCall", SRC_W8, DST_W8],
  ]) {
    if (text.includes(dst)) {
      note(`R16-W-store-merged-signal:${name}`, { hits: 0, alreadyPatched: true });
    } else if (text.includes(src)) {
      if (check) fail("R16-W-store-merged-signal", `store-worker.js ${name} unpatched`);
      else {
        text = text.replace(src, dst);
        changed = true;
        note(`R16-W-store-merged-signal:${name}`, { hits: 1 });
      }
    } else {
      fail("R16-W-store-merged-signal", `store-worker.js ${name} anchor not found`);
    }
  }
  if (changed && !check) writeFileSync(swPath, text);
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

/* --------- shared one-click loader body (R27/R28, R2 M-05) -------- */
// ONE identical loader for both shells (R2 rework M-05): no-op when
// the script tag already exists (the pre-R2 R27 loader lacked this
// guard and double-fetched the script when both shells executed in
// one document), and the tag removes itself on load error so a
// later loader pass can retry a failed first load.
function oneclickLoader(marker) {
  return (
    `/*${marker}*/(function(){try{if(document.querySelector('script[src="/suzu-oneclick.js"]'))return;` +
    `var s=document.createElement("script");s.src="/suzu-oneclick.js";s.defer=true;` +
    `s.onerror=function(){try{s.remove()}catch(e){}};` +
    `document.head.appendChild(s);}catch(e){}})();`
  );
}

// Shared R27/R28 driver. A chunk counts as patched ("already") only
// when the marker AND the rule's anchor co-occur in the same file
// (R2 rework M-05: the build-time marker check is bound to the
// target chunk's anchor, not to a marker found anywhere).
function oneclickLoaderRule(rule, MARKER, ANCHOR, missingMsg) {
  const LOADER = oneclickLoader(MARKER);
  let injected = 0, already = 0, stray = 0, candidates = 0;
  for (const file of allJs) {
    const text = readFileSync(file, "utf8");
    const hasMarker = text.includes(MARKER);
    const hasAnchor = text.includes(ANCHOR);
    if (hasMarker && hasAnchor) { already++; continue; }
    if (hasMarker) { stray++; continue; }
    if (!hasAnchor) continue;
    candidates++;
    if (check) {
      fail(rule, `${file}: oneclick loader not injected`);
      continue;
    }
    writeFileSync(file, text + "\n" + LOADER + "\n");
    injected++;
  }
  if (!check && injected === 0 && already === 0) {
    fail(rule, missingMsg);
  }
  if (check && already === 0) {
    fail(rule, "oneclick loader marker not found in any chunk carrying its anchor");
  }
  note(rule, { injected, already, stray, candidates });
}

/* ---------------- R27: one-click device setup loader ---------------- */
{
  // ONECLICK-01 (2026-12-07): inject a tiny loader for the Suzu-owned
  // /suzu-oneclick.js into the app-shell client chunk(s) — the same
  // anchor as R12 ("Skip to message list"). The script adds a
  // "Device setup" entry to the settings navigation which opens a
  // modal: per-account signed .mobileconfig download for Apple
  // devices (served by suzumail-configsvc at /config/mobileconfig)
  // and autodiscovery-based guidance for Outlook / Android.
  // Idempotent via the marker comment; fail-loud when neither the
  // anchor nor the marker can be found (upstream layout changed).
  oneclickLoaderRule(
    "R27-oneclick-loader",
    "suzu-oneclick-loader",
    "Skip to message list",
    "no app-shell chunk found (anchor missing) — upstream layout changed"
  );
}

/* ---------------- R28: one-click loader, settings shell ------------ */
{
  // ONECLICK-01 (2026-12-07): the /settings/* routes do not load the
  // mail app-shell chunk ("Skip to message list") that R27 anchors
  // on — verified live against the test stack: settings pages load
  // neither custom loader, mail pages load both. The settings tab
  // component chunks carry the literal "settings-tab-" testid
  // prefix; append the same /suzu-oneclick.js loader there. The
  // loader is self-guarded (no-op when the script tag is already
  // present) and the script boots at most once per page, so chunks
  // shared with other shells cannot double-inject. Fail-loud like
  // every other rule.
  oneclickLoaderRule(
    "R28-oneclick-settings-loader",
    "suzu-oneclick-settings-loader",
    "settings-tab-",
    "no settings-tab chunk found (anchor missing) — upstream layout changed"
  );
}

/* ---------------- R29: topbar search Enter submission -------------- */
{
  // PC02-SEARCH-01 (2026-12-09): see the R29 header note. Two unique
  // fragments of the SearchBar keydown handler (module 858589):
  //   A: suggestions-closed early-return branch,
  //   B: suggestions-open ternary chain, highlighted-Enter case.
  // Both gain an explicit Enter -> form.requestSubmit() path guarded
  // by !e.isComposing (IME conversion Enter must never submit).
  const SRC_A = 'if(!T){"ArrowDown"===e.key&&K.length>0&&!m&&(e.preventDefault(),N(!0),C(0));return}';
  const DST_A = 'if(!T){"Enter"===e.key&&!e.isComposing?(e.preventDefault(),e.target.form&&e.target.form.requestSubmit()):"ArrowDown"===e.key&&K.length>0&&!m&&(e.preventDefault(),N(!0),C(0));return}';
  const SRC_B = '"Enter"===e.key&&q>=0?(e.preventDefault(),R(K[q])):"Escape"===e.key';
  const DST_B = '"Enter"===e.key&&q>=0?(e.preventDefault(),R(K[q])):"Enter"===e.key&&!e.isComposing?(e.preventDefault(),e.target.form&&e.target.form.requestSubmit()):"Escape"===e.key';
  for (const [srcS, dstS, tag] of [[SRC_A, DST_A, "closed"], [SRC_B, DST_B, "open"]]) {
    let hits = 0, already = 0;
    for (const file of allJs) {
      const text = readFileSync(file, "utf8");
      const n = text.split(srcS).length - 1;
      if (n > 0) {
        hits += n;
        if (check) fail("R29-search-enter-submit", `${file}: ${n} unpatched SearchBar Enter branch(es) (${tag}) remain`);
        else writeFileSync(file, text.split(srcS).join(dstS));
        continue;
      }
      if (text.includes(dstS)) already++;
    }
    if (!check && hits === 0 && already === 0)
      fail("R29-search-enter-submit", `neither source nor patched form found for the ${tag} branch — upstream layout changed`);
    if (check && already === 0)
      fail("R29-search-enter-submit", `patched form not found for the ${tag} branch`);
    note("R29-search-enter-submit", { branch: tag, hits, already });
  }
}

console.log(JSON.stringify({ mode: check ? "check" : "patch", failures }));
if (failures > 0) process.exit(check ? 1 : 2);
