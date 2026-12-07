"""Entry point for the Telegram YouTube-to-Channel video bot."""

from __future__ import annotations

from .bot import run


def main() -> None:
    """Start the DM-only Telegram video bot."""
    run()


if __name__ == "__main__":
    main()
