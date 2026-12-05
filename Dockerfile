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
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=3)"

CMD ["hypercorn", "app:app", "--bind", "0.0.0.0:5000", "--access-logfile", "-", "--error-logfile", "-"]
