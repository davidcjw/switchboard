# switchboard gateway image — uv-based, src layout, runs uvicorn.
FROM python:3.12-slim

# uv for fast, locked installs (matches the repo's uv workflow).
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

# Install dependencies first (cached until the lockfile changes), then the project.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

COPY src ./src
RUN uv sync --frozen --no-dev

EXPOSE 8000

# Bind 0.0.0.0 so Caddy (on the compose network) can reach it; the port is
# NOT published to the host — only Caddy fronts it.
CMD ["uv", "run", "--no-dev", "uvicorn", "switchboard.app:app", "--host", "0.0.0.0", "--port", "8000"]
