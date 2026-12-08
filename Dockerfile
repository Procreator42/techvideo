FROM debian:bookworm-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    DENO_V8_FLAGS="--max-old-space-size=192"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    openssl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

# Install Python 3.15 and locked dependencies first for better layer caching.
COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --frozen --no-install-project

# Copy source and install the project.
COPY src ./src
RUN uv sync --frozen

RUN mkdir -p /app/data

CMD ["uv", "run", "--no-sync", "video-bot"]
