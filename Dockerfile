FROM ghcr.io/astral-sh/uv:python3.14-alpine

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    HOME=/tmp \
    PYTHONUNBUFFERED=1

RUN apk add --no-cache \
    docker-cli \
    docker-cli-buildx \
    docker-cli-compose \
    git \
    openssh-client \
    tzdata \
    && addgroup -g 1000 app \
    && adduser -D -u 1000 -G app -h /tmp app \
    && mkdir -p /data \
    && chown 1000:1000 /data

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache

COPY app app

USER app:app

CMD ["/app/.venv/bin/python", "-u", "-m", "app.main"]
