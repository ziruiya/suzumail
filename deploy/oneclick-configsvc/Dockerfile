# SuzuMail one-click configuration profile service (ONECLICK-01).
# Python 3.12 stdlib only; openssl CLI (present in the slim image)
# performs the CMS signing. Base pinned by digest.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app
COPY app.py /app/app.py
# The source tree is group-shared (files arrive as 0660); normalise
# so the unprivileged runtime user can read the app.
RUN chmod 644 /app/app.py

# The process runs as root inside the container because the signing
# private key (Let's Encrypt lineage) is root-only readable — the
# same constraint as every other consumer of those files. The
# compose service compensates: cap_drop ALL, no-new-privileges,
# read-only root filesystem with a tmpfs /tmp, internal network
# only, memory/CPU capped. The key mount itself is read-only.

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/config/healthz', timeout=4)" || exit 1

CMD ["python3", "/app/app.py"]
