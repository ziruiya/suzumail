# SuzuMail Bulwark custom overlay (BRAND-02): branding + zh default +
# zh/ja time-zone i18n, one overlay replacing bulwark-i18n-overlay.
# Base image is pinned BY DIGEST; the tag is only a human-readable hint.
# See README.md in this directory before touching.
FROM ghcr.io/bulwarkmail/webmail:1.22.1@sha256:fa3f75716ebce58fdea0fe31d0202b5d42c5396ad943c774ff311556c433c307

# The base image runs as the unprivileged "nextjs" user and /app is
# root-owned read-only for it; patch as root, then hand back.
USER root

# --- Level 2: brand asset replacement (paths stay, contents become Suzu) ---
# Upstream default config points at these exact /branding/ paths
# (faviconUrl, login logos, og-image lettering fallbacks), so replacing
# the file contents rebrands every default reference at once.
COPY branding/Bulwark_Favicon.svg /app/public/branding/Bulwark_Favicon.svg
COPY branding/Bulwark_Logo_Color.svg /app/public/branding/Bulwark_Logo_Color.svg
COPY branding/Bulwark_Logo_Color.png /app/public/branding/Bulwark_Logo_Color.png
COPY branding/Bulwark_Logo_White.svg /app/public/branding/Bulwark_Logo_White.svg
COPY branding/Bulwark_Logo_with_Lettering_Dark_Color.svg /app/public/branding/Bulwark_Logo_with_Lettering_Dark_Color.svg
COPY branding/Bulwark_Logo_with_Lettering_White_and_Color.svg /app/public/branding/Bulwark_Logo_with_Lettering_White_and_Color.svg
COPY branding/Bulwark_Logo_with_Lettering_Dark_and_Color.png /app/public/branding/Bulwark_Logo_with_Lettering_Dark_and_Color.png
COPY branding/Bulwark_Logo_with_Lettering_White_and_Color.png /app/public/branding/Bulwark_Logo_with_Lettering_White_and_Color.png
# The same assets under their Suzu names, for explicit runtime config
# (FAVICON_URL / LOGIN_LOGO_*_URL) and future use.
COPY branding/favicon.svg /app/public/branding/SuzuMail_Favicon.svg
COPY branding/suzu-bell.svg /app/public/branding/SuzuMail_Logo_Color.svg
COPY branding/suzu-bell-white.svg /app/public/branding/SuzuMail_Logo_White.svg
COPY branding/suzu-lettering-dark.svg /app/public/branding/SuzuMail_Logo_with_Lettering_Dark_Color.svg
COPY branding/suzu-lettering-white.svg /app/public/branding/SuzuMail_Logo_with_Lettering_White_and_Color.svg
# PWA / home-screen icons.
COPY branding/icon-192x192.png /app/public/icon-192x192.png
COPY branding/icon-512x512.png /app/public/icon-512x512.png
COPY branding/icon-maskable-light-192x192.png /app/public/icon-maskable-light-192x192.png
COPY branding/icon-maskable-light-512x512.png /app/public/icon-maskable-light-512x512.png
COPY branding/icon-maskable-dark-192x192.png /app/public/icon-maskable-dark-192x192.png
COPY branding/icon-maskable-dark-512x512.png /app/public/icon-maskable-dark-512x512.png
COPY branding/apple-touch-icon.png /app/public/apple-touch-icon.png
COPY branding/notification-badge-96x96.png /app/public/notification-badge-96x96.png
# BRAND-04b: spec-frozen favicon set at the public root (GPT spec
# pwa-icon-design-20261202 §6.4 link wiring).
COPY branding/favicon.svg /app/public/favicon.svg
COPY branding/favicon-32.png /app/public/favicon-32.png
COPY branding/favicon.ico /app/public/favicon.ico

# Recovery-confirmation banner script (2026-12-06 验证后移): served as
# a static public file; patch rule R12 injects its loader into the app
# shell chunk. The script itself is Suzu-owned code, not a patch.
COPY suzu-recovery-banner.js /app/public/suzu-recovery-banner.js

# One-click device setup script (ONECLICK-01, 2026-12-07): static
# public file; patch rule R27 injects its loader into the app shell
# chunk and R28 into the settings-tab chunks (settings pages do not
# load the app shell). Suzu-owned code, not a patch.
COPY suzu-oneclick.js /app/public/suzu-oneclick.js

# The source tree is group-shared (files arrive as 0660); the app runs as
# nextjs and must be able to READ every public asset (the PWA icon route
# opens apple-touch-icon.png at runtime). Normalise modes explicitly so
# the build does not depend on context permissions (BRAND-04b lesson).
RUN chmod 644 /app/public/icon-192x192.png /app/public/icon-512x512.png \
      /app/public/icon-maskable-light-192x192.png /app/public/icon-maskable-light-512x512.png \
      /app/public/icon-maskable-dark-192x192.png /app/public/icon-maskable-dark-512x512.png \
      /app/public/apple-touch-icon.png /app/public/notification-badge-96x96.png \
      /app/public/favicon.svg /app/public/favicon-32.png /app/public/favicon.ico \
      /app/public/suzu-recovery-banner.js /app/public/suzu-oneclick.js \
      /app/public/branding/*.svg /app/public/branding/*.png

# --- Levels 1+3: runtime config is compose env (NEXT_PUBLIC_APP_NAME & ---
# --- friends); everything env cannot reach is patched here, fail-loud.  ---
COPY translations.json /tmp/bulwark-custom/translations.json
COPY patch-bulwark-custom.mjs /tmp/bulwark-custom/patch-bulwark-custom.mjs
RUN node /tmp/bulwark-custom/patch-bulwark-custom.mjs --app /app \
      --translations /tmp/bulwark-custom/translations.json \
 && node /tmp/bulwark-custom/patch-bulwark-custom.mjs --check --app /app \
      --translations /tmp/bulwark-custom/translations.json \
 && grep -q '#F39800' /app/public/branding/Bulwark_Favicon.svg \
 && rm -rf /tmp/bulwark-custom
USER nextjs
