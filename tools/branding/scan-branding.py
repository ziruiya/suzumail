#!/usr/bin/env python3
"""SuzuMail BRAND-01 branding scan.

Scans USER-VISIBLE assets for leftover upstream brand strings.
Path-level exclusions (legal / non-visible): copyright headers and
SPDX lines, LICENSES/, legal notices, CHANGELOG, docs, Rust/program
identifiers (crate names, config keys, the localStorage record key).
Only the login SPA surface and branding assets are scanned.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGETS = [
    ROOT / "resources" / "html-templates" / "login.html",
    ROOT / "resources" / "html-templates" / "ui.js",
    ROOT / "resources" / "html-templates" / "ui.css",
    ROOT / "resources" / "branding",
    ROOT / "resources" / "html-templates" / "i18n",
]
PATTERN = re.compile(r"stalwart", re.IGNORECASE)
# Lines that are legal notices / identifiers, not user-visible copy.
ALLOW_LINE = re.compile(r"(SPDX|copyright|license|stalwart-ui|stalw\.art)", re.IGNORECASE)

findings = []
for target in TARGETS:
    files = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file() and p.suffix in (".svg", ".json", ".html", ".js", ".css"))
    for path in files:
        for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if PATTERN.search(line) and not ALLOW_LINE.search(line):
                findings.append(f"{path.relative_to(ROOT)}:{lineno}: {line.strip()[:120]}")

if findings:
    print("[scan] upstream brand strings in user-visible assets:", file=sys.stderr)
    for f in findings:
        print(f"[scan] {f}", file=sys.stderr)
    sys.exit(1)
print("[scan] OK: no upstream brand strings in user-visible assets (legal/identifier lines excluded)")
