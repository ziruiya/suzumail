# SuzuMail Sales production image — build canonical source
# (DEPLOY R2 / D-M04). Build context = repository root:
#   docker build -f sales/deploy/Dockerfile -t suzumail/sales:<ver> sales/
#
# Both base images are pinned by manifest digest; Python runtime
# dependencies come only from deploy/requirements.lock
# (pip freeze of the pinned base); the frontend is built from the
# committed package-lock.json via `npm ci` (no floating ranges).
# One image carries both entry points (APP / WORKER); the compose
# layer selects the command — APP and WORKER therefore always run
# the identical reviewed artifact (D-M04 same-version requirement).

FROM node@sha256:49f7adaf9f1574bc45c20ea317139b39a59d7e758d0e93745e112fd85cb42623 AS frontend
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/backend \
    SALES_FRONTEND_DIR=/app/frontend-dist
WORKDIR /app
COPY deploy/requirements.lock /app/requirements.lock
RUN pip install --no-cache-dir -r /app/requirements.lock
COPY backend/sales_api /app/backend/sales_api
COPY deploy/app_main.py deploy/worker_main.py /app/deploy/
COPY tools/comm_cap01_historical_repair.py /app/tools/
COPY --from=frontend /build/dist /app/frontend-dist
RUN chmod -R a+rX /app/backend /app/deploy /app/tools /app/frontend-dist /app/requirements.lock \
    && useradd --create-home --uid 10001 sales \
    && mkdir -p /data \
    && chown sales:sales /data
USER sales
EXPOSE 8080
CMD ["python", "/app/deploy/app_main.py"]
