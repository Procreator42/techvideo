"""Application configuration loaded from environment variables and .env files."""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Telegram MTProto SaveBigFilePart supports up to 4000 parts * 512 KiB = 2000 MiB.
# Keep a small safety buffer below the hard ceiling.
MAX_TELEGRAM_UPLOAD_BYTES = 1990 * 1024 * 1024

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent.parent
WORKSPACE_ROOT = PROJECT_ROOT.parent


def _resolve_env_file() -> Path | None:
    """Return the first existing .env file in project root or workspace root."""
    for candidate in (PROJECT_ROOT / ".env", WORKSPACE_ROOT / ".env"):
        if candidate.is_file():
            return candidate
    return None


def _require_env(name: str) -> str:
    """Read a required non-empty environment variable."""
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def _parse_int(name: str, raw: str) -> int:
    """Parse a positive integer environment variable."""
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _parse_allowed_users(raw: str) -> tuple[frozenset[int], frozenset[str]]:
    """Parse comma-separated Telegram numeric user IDs or @usernames."""
    ids: set[int] = set()
    usernames: set[str] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        if item.lstrip("-").isdigit():
            user_id = int(item)
            if user_id <= 0:
                raise ValueError(f"ALLOWED_USER_IDS numeric IDs must be positive, got {item!r}")
            ids.add(user_id)
        else:
            username = item.lstrip("@").lower()
            if not username:
                raise ValueError(f"Invalid entry in ALLOWED_USER_IDS: {item!r}")
            usernames.add(username)
    if not ids and not usernames:
        raise ValueError("ALLOWED_USER_IDS must include at least one Telegram user ID or @username")
    return frozenset(ids), frozenset(usernames)


def _resolve_cookies_file(data_dir: Path) -> Path | None:
    """Resolve YouTube cookies from YT_COOKIES_B64, YT_COOKIES_FILE, or Render secrets."""
    dest = data_dir / "cookies.txt"
    b64_cookies = os.getenv("YT_COOKIES_B64", "").strip()
    if b64_cookies:
        try:
            decoded = base64.b64decode(b64_cookies, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("YT_COOKIES_B64 is not valid base64.") from exc
        dest.write_bytes(decoded.replace(b"\r\n", b"\n"))
        return dest

    raw_cookies = os.getenv("YT_COOKIES_FILE", "").strip()
    candidates: list[Path] = []
    if raw_cookies:
        candidate = Path(raw_cookies)
        if not candidate.is_absolute():
            candidate = PROJECT_ROOT / candidate
        candidates.append(candidate)
    else:
        candidates.append(Path("/etc/secrets/cookies.txt"))

    for src in candidates:
        if src.is_file():
            raw_bytes = src.read_bytes().replace(b"\r\n", b"\n")
            dest.write_bytes(raw_bytes)
            return dest
    return None


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated runtime settings for the Telegram video bot."""

    bot_token: str
    api_id: int
    api_hash: str
    allowed_user_ids: frozenset[int]
    allowed_usernames: frozenset[str]
    data_dir: Path
    db_path: Path
    session_path: Path
    env_file: Path | None
    cookies_file: Path | None = None
    health_port: int | None = None
    default_target_chat: str | None = None
    max_upload_bytes: int = MAX_TELEGRAM_UPLOAD_BYTES


def load_settings() -> Settings:
    """Load and validate bot settings from .env and process environment."""
    env_file = _resolve_env_file()
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)

    bot_token = _require_env("BOT_TOKEN")
    if ":" not in bot_token:
        raise ValueError("BOT_TOKEN does not look like a valid BotFather token (expected '<id>:<secret>')")

    api_id = _parse_int("API_ID", _require_env("API_ID"))
    api_hash = _require_env("API_HASH")
    allowed_user_ids, allowed_usernames = _parse_allowed_users(_require_env("ALLOWED_USER_IDS"))

    data_dir = PROJECT_ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    cookies_file = _resolve_cookies_file(data_dir)

    raw_port = os.getenv("PORT", "").strip()
    health_port = _parse_int("PORT", raw_port) if raw_port else None
    default_target_chat = os.getenv("DEFAULT_TARGET_CHAT", "").strip() or None

    return Settings(
        bot_token=bot_token,
        api_id=api_id,
        api_hash=api_hash,
        allowed_user_ids=allowed_user_ids,
        allowed_usernames=allowed_usernames,
        data_dir=data_dir,
        db_path=data_dir / "bot.db",
        session_path=data_dir / "bot",
        env_file=env_file,
        cookies_file=cookies_file,
        health_port=health_port,
        default_target_chat=default_target_chat,
    )
