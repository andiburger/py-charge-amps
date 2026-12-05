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

ENV ENV_PATH=/data/.env
EXPOSE 5000
CMD ["hypercorn", "app:app", "--bind", "0.0.0.0:5000"]
