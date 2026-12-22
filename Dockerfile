FROM ghcr.io/astral-sh/uv:python3.14-alpine AS builder

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache

FROM python:3.14-alpine

WORKDIR /app
ENV HOME=/tmp \
    PYTHONUNBUFFERED=1 \
    BUILDKIT_PROGRESS=plain

RUN apk add --no-cache \
    docker-cli \
    docker-cli-buildx \
    docker-cli-compose \
    git \
    openssh-client \
    && addgroup -g 1000 app \
    && adduser -D -u 1000 -G app -h /tmp app \
    && mkdir -p /data \
    && chown 1000:1000 /data

COPY --from=builder /app/.venv /app/.venv
COPY app app

USER app:app

CMD ["/app/.venv/bin/python", "-u", "-m", "app.main"]
