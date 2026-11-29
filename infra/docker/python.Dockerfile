FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.6 /uv /usr/local/bin/uv
RUN groupadd --system --gid 10001 argus \
    && useradd --system --uid 10001 --gid argus --home-dir /nonexistent --shell /usr/sbin/nologin argus
WORKDIR /app
COPY pyproject.toml uv.lock* ./
RUN uv sync --no-dev
COPY . .
ENV PYTHONPATH=/app/apps/api:/app/apps/worker:/app/apps/demo-agent:/app/packages/argus-sdk/src
ENV HOME=/tmp UV_CACHE_DIR=/tmp/uv-cache
USER 10001:10001

