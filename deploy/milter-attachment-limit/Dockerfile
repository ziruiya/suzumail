FROM python:3-alpine

WORKDIR /app
COPY attach_limit_milter.py /app/attach_limit_milter.py

ENV ATTACH_LIMIT_HOST=0.0.0.0 \
    ATTACH_LIMIT_PORT=7360 \
    ATTACH_LIMIT_BYTES=26214400 \
    PYTHONUNBUFFERED=1

USER nobody
EXPOSE 7360

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python3 -c "import socket; socket.create_connection(('127.0.0.1', 7360), 3).close()"

CMD ["python3", "/app/attach_limit_milter.py"]
