# SuzuMail Bulwark i18n overlay.
# Base image is pinned BY DIGEST (P3 rework, GPT P3-04: a mutable
# tag is not a pin — the tag is kept only as a human-readable hint);
# the overlay only rewrites four untranslated
# strings in the zh/ja message bundles compiled into /app/.next.
# See README.md in this directory before touching.
FROM ghcr.io/bulwarkmail/webmail:1.22.1@sha256:fa3f75716ebce58fdea0fe31d0202b5d42c5396ad943c774ff311556c433c307

# The base image runs as the unprivileged "nextjs" user and /app/.next is
# root-owned read-only for it; patch as root, then hand back.
USER root
COPY translations.json /tmp/bulwark-i18n/translations.json
COPY patch-bulwark-i18n.mjs /tmp/bulwark-i18n/patch-bulwark-i18n.mjs
RUN node /tmp/bulwark-i18n/patch-bulwark-i18n.mjs --root /app/.next \
      --translations /tmp/bulwark-i18n/translations.json \
 && node /tmp/bulwark-i18n/patch-bulwark-i18n.mjs --check --root /app/.next \
      --translations /tmp/bulwark-i18n/translations.json \
 && rm -rf /tmp/bulwark-i18n
USER nextjs
