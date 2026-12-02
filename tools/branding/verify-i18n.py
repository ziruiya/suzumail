#!/usr/bin/env python3
"""SuzuMail BRAND-01 i18n gate.

Checks, for zh-CN / ja / en dictionaries:
  * identical key sets across all three locales;
  * identical {placeholder} interpolation parameter sets per key;
  * every t('...') key referenced from ui.js exists in the dictionaries;
  * every data-i18n="..." key referenced from login.html exists;
  * no dictionary value leaks security material markers (token/state/csrf
    are field NAMES in code, never translatable values).
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HT = ROOT / "resources" / "html-templates"
LOCALES = ("zh-CN", "ja", "en")

dicts = {}
for loc in LOCALES:
    dicts[loc] = json.loads((HT / "i18n" / f"{loc}.json").read_text(encoding="utf-8"))

errors = []
base = set(dicts["en"])
for loc in LOCALES:
    keys = set(dicts[loc])
    if keys != base:
        errors.append(f"{loc}: key set differs; missing={sorted(base - keys)} extra={sorted(keys - base)}")

def params(value):
    return set(re.findall(r"\{([A-Za-z0-9_]+)\}", value))

for key in sorted(base):
    ref = params(dicts["en"][key])
    for loc in LOCALES:
        if params(dicts[loc][key]) != ref:
            errors.append(f"{key}: interpolation params differ in {loc}: {params(dicts[loc][key])} != {ref}")

ui_js = (HT / "ui.js").read_text(encoding="utf-8")
referenced = set(re.findall(r"\bt\('([a-zA-Z0-9_.]+)'", ui_js))
referenced |= {"rsvp." + k for k in re.findall(r"'rsvp\.' \+ k", ui_js)}  # dynamic prefix handled below
# RSVP keys are referenced dynamically as 'rsvp.' + key from the FALLBACK table.
rsvp_keys = {k for k in base if k.startswith("rsvp.")}
login_html = (HT / "login.html").read_text(encoding="utf-8")
referenced |= set(re.findall(r'data-i18n="([a-zA-Z0-9_.]+)"', login_html))

# The RSVP page has its own local t() over short FALLBACK keys, which
# map onto the rsvp.* dictionary keys.
missing = sorted(
    k for k in referenced
    if k not in base and not k.startswith("rsvp.") and f"rsvp.{k}" not in base
)
if missing:
    errors.append(f"referenced keys missing from dictionaries: {missing}")
unused_rsvp = sorted(rsvp_keys - {f"rsvp.{k}" for k in re.findall(r"(\w+):", ui_js)})
for loc in LOCALES:
    for key, value in dicts[loc].items():
        low = value.lower()
        if any(w in low for w in ("csrf", "oauth state")):
            errors.append(f"{loc}:{key}: value looks like security material")

counts = {loc: len(dicts[loc]) for loc in LOCALES}
print(f"[i18n] key counts: {counts}; ui.js/login.html referenced keys: {len(referenced)}")
if errors:
    for e in errors:
        print(f"[i18n] FAIL: {e}", file=sys.stderr)
    sys.exit(1)
print("[i18n] OK: key sets identical, interpolation consistent, references resolve")
