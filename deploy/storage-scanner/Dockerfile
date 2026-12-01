FROM python:3.12-alpine
WORKDIR /app
COPY storage_scanner.py /app/storage_scanner.py
RUN mkdir -p /var/lib/suzumail-scanner
ENTRYPOINT ["python3", "/app/storage_scanner.py", "--config", "/etc/suzumail/storage-scanner.json"]
