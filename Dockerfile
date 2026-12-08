FROM debian:bookworm-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    curl \
    openssl \
    && ARCH="$(uname -m)" \
    && case "$ARCH" in \
         x86_64) QJS_ARCH="x86_64" ;; \
         aarch64|arm64) QJS_ARCH="aarch64" ;; \
         *) echo "Unsupported arch: $ARCH" >&2; exit 1 ;; \
       esac \
    && curl -fsSL -o /usr/local/bin/qjs "https://github.com/quickjs-ng/quickjs/releases/download/v0.18.0/qjs-linux-${QJS_ARCH}" \
    && chmod +x /usr/local/bin/qjs \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# Install Python 3.15 and locked dependencies first for better layer caching.
COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --frozen --no-install-project

# Copy source and install the project.
COPY src ./src
RUN uv sync --frozen

RUN mkdir -p /app/data

CMD ["uv", "run", "--no-sync", "video-bot"]
