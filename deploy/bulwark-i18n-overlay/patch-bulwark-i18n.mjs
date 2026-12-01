#!/usr/bin/env node
/**
 * Bulwark i18n overlay patcher (SuzuMail).
 *
 * Bulwark 1.22.1 ships settings.language_region.time_zone.* in English in
 * the zh and ja message bundles (the keys exist upstream but were never
 * translated; still untranslated on upstream main as of 2026-12-01).
 * The bundles are compiled into the Next.js chunks under /app/.next, one
 * locale per chunk file, so this script rewrites the untranslated block
 * in place, but ONLY in files whose bundle is positively identified as
 * zh or ja via the bundle's own language_region.title string.
 *
 * Usage:
 *   node patch-bulwark-i18n.mjs [--check] [--root /app/.next] [--translations <path>]
 *
 * --check  Do not write; exit 1 if any zh/ja chunk still carries the
 *          untranslated block, exit 0 when clean (or already patched).
 *
 * Idempotent: files already carrying a translated block are skipped.
 * Fails loudly (exit 2) if the source block is not found at all, which
 * means the upstream bundle layout changed and the overlay must be
 * re-checked by hand instead of silently doing nothing.
 */
import { readFileSync, writeFileSync, readdirSync, statSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const args = process.argv.slice(2);
const check = args.includes("--check");
const rootIdx = args.indexOf("--root");
const root = rootIdx >= 0 ? args[rootIdx + 1] : "/app/.next";
const trIdx = args.indexOf("--translations");
const trPath =
  trIdx >= 0
    ? args[trIdx + 1]
    : join(dirname(fileURLToPath(import.meta.url)), "translations.json");

const tr = JSON.parse(readFileSync(trPath, "utf8"));
const SOURCE = tr.source_block;
const LOCALES = Object.entries(tr.locales); // [lng, {language_region_title, block}]

function* walk(dir) {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    const st = statSync(p);
    if (st.isDirectory()) yield* walk(p);
    else if (name.endsWith(".js")) yield p;
  }
}

let scanned = 0;
let patched = 0;
let already = 0;
let untranslated = 0;
let sawSource = false;
const perLocale = {};

for (const file of walk(root)) {
  const text = readFileSync(file, "utf8");
  if (!text.includes(SOURCE) && !LOCALES.some(([, l]) => text.includes(l.block))) {
    continue;
  }
  scanned++;
  // Identify the bundle locale from its own language_region.title.
  const m = text.match(/"language_region":\{"title":"([^"]*)"/);
  const title = m ? m[1] : null;
  const hit = LOCALES.find(([, l]) => l.language_region_title === title);
  if (text.includes(SOURCE)) {
    sawSource = true;
    if (!hit) continue; // some other locale: its fallback is upstream's business
    if (check) {
      untranslated++;
      console.log(`UNTRANSLATED ${file}`);
      continue;
    }
    const out = text.split(SOURCE).join(hit[1].block);
    writeFileSync(file, out);
    patched++;
    perLocale[hit[0]] = (perLocale[hit[0]] || 0) + 1;
    console.log(`patched [${hit[0]}] ${file}`);
  } else if (hit && text.includes(hit[1].block)) {
    already++;
  }
}

console.log(
  JSON.stringify({ root, check, scanned, patched, already, untranslated, perLocale })
);
if (check && untranslated > 0) process.exit(1);
if (!sawSource && patched === 0 && already === 0) {
  console.error(
    "source block not found anywhere: upstream bundle layout changed, re-check the overlay manually"
  );
  process.exit(2);
}
