# --- Build stage ---
FROM python:3.13-alpine AS build

RUN apk add --no-cache gcc musl-dev python3-dev libffi-dev

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# --- Final stage ---
FROM python:3.13-alpine

RUN apk add --no-cache libffi ca-certificates tzdata && mkdir -p /data

WORKDIR /app
COPY --from=build /install /usr/local
COPY . /app

ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
ENV ENV_PATH=/data/.env
ENV CFG_PATH=/data/cfg.ini
ENV LOG_LEVEL=INFO
ENV PYTHONUNBUFFERED=1
EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, ssl, urllib.request; s = 'https' if os.getenv('TLS_CERT_FILE') else 'http'; ctx = ssl._create_unverified_context() if s == 'https' else None; urllib.request.urlopen(f'{s}://127.0.0.1:5000/healthz', timeout=3, context=ctx)"

CMD ["sh", "-c", "if [ -n \"$TLS_CERT_FILE\" ] || [ -n \"$TLS_KEY_FILE\" ]; then if [ ! -f \"$TLS_CERT_FILE\" ] || [ ! -f \"$TLS_KEY_FILE\" ]; then echo \"ERROR: TLS certificate or key file not found (TLS_CERT_FILE='$TLS_CERT_FILE', TLS_KEY_FILE='$TLS_KEY_FILE'). Verify your /data volume mount.\" >&2; ls -la /data >&2 || true; exit 1; fi; exec hypercorn app:app --bind 0.0.0.0:5000 --certfile \"$TLS_CERT_FILE\" --keyfile \"$TLS_KEY_FILE\" --access-logfile - --error-logfile -; else exec hypercorn app:app --bind 0.0.0.0:5000 --access-logfile - --error-logfile -; fi"]
