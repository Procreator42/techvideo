#!/usr/bin/env bash
set -euo pipefail

# Setup script for Ubuntu (Oracle Cloud ARM64 / AMD64)
sudo apt-get update
sudo apt-get install -y ffmpeg curl ca-certificates openssl unzip

if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi

if ! command -v deno >/dev/null 2>&1; then
  curl -fsSL https://deno.land/install.sh | sh
fi

export PATH="$HOME/.deno/bin:$HOME/.local/bin:$PATH"

uv sync

echo ""
echo "Setup complete."
echo "1. Ensure .env exists in $(pwd)/.env"
echo "2. Test run: uv run video-bot"
echo "3. To run 24/7 with systemd, inspect deploy/video-bot.service"
