"""DM-only Telethon bot that forwards YouTube downloads up to 2 GB to connected targets."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from pathlib import Path
from typing import Any

from telethon import Button, TelegramClient, events, utils
from telethon.errors import FloodWaitError, MessageNotModifiedError
from telethon.tl.types import (
    Channel,
    Chat,
    DocumentAttributeAudio,
    DocumentAttributeVideo,
)

from .config import Settings, load_settings
from .db import Database, TargetChat
from .fast_transfer import enable_fast_aes, fast_upload_file
from .youtube import (
    FormatOption,
    YouTubeError,
    download_format,
    extract_youtube_url,
    format_bytes,
    format_duration,
    inspect_youtube,
)

logger = logging.getLogger(__name__)

PROGRESS_INTERVAL_SECONDS = 3.5
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def _spawn_task(coro: Any) -> asyncio.Task[Any]:
    """Schedule a background coroutine and retain a strong reference until done."""
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


def _is_authorized(sender: Any, settings: Settings) -> bool:
    """Check whether the DM sender matches ALLOWED_USER_IDS."""
    if sender is None:
        return False
    sender_id = getattr(sender, "id", None)
    if sender_id in settings.allowed_user_ids:
        return True
    username = getattr(sender, "username", None)
    if isinstance(username, str) and username.lower() in settings.allowed_usernames:
        return True
    return False


async def _safe_edit(message: Any, text: str, buttons: Any = None) -> None:
    """Edit a Telegram message while ignoring benign rate/no-op errors."""
    try:
        await message.edit(text, buttons=buttons)
    except MessageNotModifiedError:
        pass
    except FloodWaitError as exc:
        logger.warning("FloodWait %ss while editing progress message", exc.seconds)
    except Exception as exc:
        logger.warning("Failed to edit status message: %s", exc)


def _build_option_buttons(
    job_id: str,
    options: list[FormatOption],
    active_target: TargetChat,
    target_count: int,
) -> list[list[Any]]:
    """Build inline buttons grouped into Audio (Low->High) and Video (Low->High)."""
    rows: list[list[Any]] = []
    audio_opts = [opt for opt in options if opt.kind == "audio"]
    video_opts = [opt for opt in options if opt.kind == "video"]

    for opt in audio_opts:
        rows.append([Button.inline(f"🎵 {opt.label}", data=f"dl:{job_id}:{opt.id}".encode())])

    for i in range(0, len(video_opts), 2):
        pair = video_opts[i : i + 2]
        rows.append(
            [
                Button.inline(f"🎬 {opt.label}", data=f"dl:{job_id}:{opt.id}".encode())
                for opt in pair
            ]
        )

    if target_count > 1:
        rows.append(
            [
                Button.inline(
                    f"📡 Target: {active_target.title[:28]} (Switch)",
                    data=f"tgmenu:{job_id}".encode(),
                )
            ]
        )

    rows.append([Button.inline("❌ Cancel", data=f"cancel:{job_id}".encode())])
    return rows


def _build_targets_message(targets: list[TargetChat]) -> tuple[str, list[list[Any]] | None]:
    """Render connected target chats list and management buttons."""
    if not targets:
        return (
            "No channels or groups are connected yet.\n\n"
            "1. Add this bot as an **Admin** in your channel or group.\n"
            "2. In this DM, send `/connect @channel_username`, `/connect -100...`, "
            "or **forward a post** from that channel.",
            None,
        )

    lines = ["**Connected Target Channels / Groups:**\n"]
    buttons: list[list[Any]] = []
    for t in targets:
        badge = "✅ Default" if t.is_default else "•"
        uname = f" (@{t.username})" if t.username else ""
        lines.append(f"{badge} **{t.title}**{uname} (`{t.chat_id}`, {t.chat_type})")

        row: list[Any] = []
        if not t.is_default:
            row.append(
                Button.inline(
                    f"Set Default: {t.title[:18]}",
                    data=f"def:{t.chat_id}".encode(),
                )
            )
        row.append(Button.inline(f"🗑 Remove {t.title[:14]}", data=f"rem:{t.chat_id}".encode()))
        buttons.append(row)

    return "\n".join(lines), buttons


async def _resolve_and_verify_target(
    client: TelegramClient,
    raw_ref: str | Channel | Chat | int,
) -> tuple[int, str, str | None, str]:
    """Resolve a channel/group entity and verify the bot can post media there."""
    target_ref: Any = raw_ref
    if isinstance(raw_ref, str):
        cleaned = raw_ref.strip()
        if cleaned.lstrip("-").isdigit():
            target_ref = int(cleaned)
        else:
            target_ref = cleaned

    entity = await client.get_entity(target_ref)
    if not isinstance(entity, (Channel, Chat)):
        raise ValueError("Target must be a channel or group, not a user chat.")

    peer_id = utils.get_peer_id(entity)
    title = getattr(entity, "title", None) or str(peer_id)
    username = getattr(entity, "username", None)
    is_broadcast = isinstance(entity, Channel) and bool(entity.broadcast)
    chat_type = "channel" if is_broadcast else "group"

    perms = await client.get_permissions(entity, "me")
    if is_broadcast:
        if not (perms.is_creator or (perms.is_admin and perms.post_messages)):
            raise PermissionError(
                f"Bot needs **Admin** with **Post Messages** permission in `{title}`."
            )
    else:
        if perms.is_banned or not (perms.is_creator or perms.is_admin or perms.send_media):
            raise PermissionError(
                f"Bot does not have permission to send media in `{title}`."
            )

    return peer_id, title, username, chat_type


async def _start_health_server(port: int) -> asyncio.AbstractServer:
    """Start a minimal HTTP health endpoint when PORT is provided by a PaaS host."""

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=2.0)
        except Exception:
            pass
        try:
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: 2\r\n"
                b"Connection: close\r\n\r\nok"
            )
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(_handle, host="0.0.0.0", port=port)
    logger.info("Health check server listening on 0.0.0.0:%s", port)
    return server


async def _ensure_user_targets(
    client: TelegramClient,
    db: Database,
    user_id: int,
    settings: Settings,
) -> list[TargetChat]:
    """Return user's saved targets, seeding DEFAULT_TARGET_CHAT if configured."""
    targets = db.list_targets(user_id)
    if targets or not settings.default_target_chat:
        return targets
    try:
        chat_id, title, username, chat_type = await _resolve_and_verify_target(
            client, settings.default_target_chat
        )
        db.upsert_target(
            user_id=user_id,
            chat_id=chat_id,
            title=title,
            username=username,
            chat_type=chat_type,
            set_default=True,
        )
        return db.list_targets(user_id)
    except Exception as exc:
        logger.warning("Could not auto-connect DEFAULT_TARGET_CHAT: %s", exc)
        return []


async def _run_bot(settings: Settings) -> None:
    enable_fast_aes()
    if settings.cookies_file and settings.cookies_file.is_file():
        logger.info(
            "YouTube cookies loaded: %s (%d bytes)",
            settings.cookies_file,
            settings.cookies_file.stat().st_size,
        )
    else:
        logger.warning(
            "YouTube cookies: NOT configured (set YT_COOKIES_B64, YT_COOKIES_FILE, or /etc/secrets/cookies.txt)"
        )
    db = Database(settings.db_path)
    transfer_semaphore = asyncio.Semaphore(2)
    health_server: asyncio.AbstractServer | None = None
    if settings.health_port is not None:
        health_server = await _start_health_server(settings.health_port)

    client = TelegramClient(
        str(settings.session_path),
        settings.api_id,
        settings.api_hash,
    )

    try:
        while True:
            try:
                await client.start(bot_token=settings.bot_token)
                break
            except FloodWaitError as exc:
                wait_seconds = max(1, int(exc.seconds)) + 2
                logger.warning(
                    "Telegram FloodWait during bot sign-in; waiting %ss before retrying...",
                    wait_seconds,
                )
                await asyncio.sleep(wait_seconds)

        me = await client.get_me()
        logger.info("Bot started as @%s (id=%s)", getattr(me, "username", "unknown"), me.id)
    except Exception:
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()
        raise

    async def _require_dm_user(event: Any) -> Any | None:
        if not event.is_private:
            return None
        sender = await event.get_sender()
        if not _is_authorized(sender, settings):
            logger.warning("Ignored unauthorized DM from user_id=%s", getattr(sender, "id", None))
            return None
        return sender

    @client.on(events.NewMessage(incoming=True))
    async def on_dm_message(event: events.NewMessage.Event) -> None:
        # Strict DM-only policy: never respond inside groups or channels.
        sender = await _require_dm_user(event)
        if sender is None:
            return

        user_id: int = sender.id
        text = (event.raw_text or "").strip()

        # Handle forwarded channel/group post for easy connection in DM.
        if event.forward is not None:
            fwd_chat = await event.forward.get_chat()
            if isinstance(fwd_chat, (Channel, Chat)):
                try:
                    chat_id, title, username, chat_type = await _resolve_and_verify_target(
                        client, fwd_chat
                    )
                    target = db.upsert_target(
                        user_id=user_id,
                        chat_id=chat_id,
                        title=title,
                        username=username,
                        chat_type=chat_type,
                        set_default=True,
                    )
                    await event.reply(
                        f"✅ Connected **{target.title}** (`{target.chat_id}`, {target.chat_type}) "
                        "and set it as your default target."
                    )
                except Exception as exc:
                    await event.reply(f"❌ Could not connect forwarded chat: {exc}")
                return
            await event.reply(
                "❌ Could not detect a channel or group from that forwarded message. "
                "Try `/connect @channel` or `/connect -100...` instead."
            )
            return

        if text.startswith("/start") or text.startswith("/help"):
            targets = await _ensure_user_targets(client, db, user_id, settings)
            default_target = targets[0] if targets else None
            target_line = (
                f"Active target: **{default_target.title}** (`{default_target.chat_id}`)"
                if default_target
                else "Active target: **None connected yet**"
            )
            await event.reply(
                "👋 **YouTube → Channel Bot (DM-Only, up to 2 GB)**\n\n"
                f"{target_line}\n\n"
                "**Commands (DM only):**\n"
                "• `/connect @channel` or `/connect -100...` — connect a target channel/group\n"
                "• Or **forward a post** from a channel here to connect it\n"
                "• `/targets` — view, switch default, or remove connected targets\n"
                "• `/myid` — show your numeric Telegram user ID\n\n"
                "**Send any YouTube link** here to pick Video or Audio quality and post directly to your target."
            )
            return

        if text.startswith("/myid"):
            uname = f" (@{sender.username})" if getattr(sender, "username", None) else ""
            await event.reply(f"Your numeric Telegram User ID is: `{user_id}`{uname}")
            return

        if text.startswith("/connect"):
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                await event.reply(
                    "Usage: `/connect @channel_username` or `/connect -1001234567890`\n"
                    "Make sure the bot is already an **Admin** in that channel/group."
                )
                return
            try:
                chat_id, title, username, chat_type = await _resolve_and_verify_target(
                    client, parts[1].strip()
                )
                target = db.upsert_target(
                    user_id=user_id,
                    chat_id=chat_id,
                    title=title,
                    username=username,
                    chat_type=chat_type,
                    set_default=True,
                )
                await event.reply(
                    f"✅ Connected **{target.title}** (`{target.chat_id}`, {target.chat_type}) "
                    "and set it as your active target."
                )
            except Exception as exc:
                await event.reply(
                    f"❌ Could not connect target: {exc}\n\n"
                    "Tip: Verify the bot is an Admin in the channel/group, or forward a post from the channel here."
                )
            return

        if text.startswith("/targets"):
            targets = await _ensure_user_targets(client, db, user_id, settings)
            msg_text, buttons = _build_targets_message(targets)
            await event.reply(msg_text, buttons=buttons)
            return

        url = extract_youtube_url(text)
        if not url:
            if text.startswith("/"):
                await event.reply("Unknown command. Send `/help` to see available commands.")
            else:
                await event.reply("Send a valid YouTube link or `/help`.")
            return

        targets = await _ensure_user_targets(client, db, user_id, settings)
        if not targets:
            await event.reply(
                "⚠️ No target channel or group connected yet.\n"
                "Add this bot as Admin to your target channel/group, then run `/connect @channel` "
                "or forward a channel post here."
            )
            return

        active_target = targets[0]
        logger.info("Received YouTube URL from user=%s (target=%s): %s", user_id, active_target.chat_id, url)
        status_msg = await event.reply("🔍 Inspecting YouTube link and available qualities...")

        _spawn_task(
            _inspect_and_prompt(
                db=db,
                settings=settings,
                status_msg=status_msg,
                user_id=user_id,
                url=url,
                active_target=active_target,
                target_count=len(targets),
            )
        )

    @client.on(events.CallbackQuery())
    async def on_callback(event: events.CallbackQuery.Event) -> None:
        sender = await _require_dm_user(event)
        if sender is None:
            return

        user_id: int = sender.id
        data = event.data.decode("utf-8", errors="replace")

        if data.startswith("def:"):
            chat_id = int(data.split(":", 1)[1])
            if db.set_default_target(user_id, chat_id):
                await event.answer("Default target updated.")
            else:
                await event.answer("Target not found.", alert=True)
            targets = db.list_targets(user_id)
            msg_text, buttons = _build_targets_message(targets)
            msg = await event.get_message()
            await _safe_edit(msg, msg_text, buttons=buttons)
            return

        if data.startswith("rem:"):
            chat_id = int(data.split(":", 1)[1])
            if db.remove_target(user_id, chat_id):
                await event.answer("Target removed.")
            else:
                await event.answer("Target not found.", alert=True)
            targets = db.list_targets(user_id)
            msg_text, buttons = _build_targets_message(targets)
            msg = await event.get_message()
            await _safe_edit(msg, msg_text, buttons=buttons)
            return

        if data.startswith("cancel:"):
            job_id = data.split(":", 1)[1]
            db.delete_job(job_id)
            await event.answer("Cancelled.")
            msg = await event.get_message()
            await _safe_edit(msg, "❌ Cancelled.", buttons=None)
            return

        if data.startswith("tgmenu:"):
            job_id = data.split(":", 1)[1]
            job = db.get_job(job_id, user_id)
            if job is None:
                await event.answer("This link selection expired. Send the link again.", alert=True)
                return
            targets = db.list_targets(user_id)
            rows = [
                [
                    Button.inline(
                        f"{'✅ ' if t.chat_id == job.target_chat_id else ''}{t.title[:30]}",
                        data=f"tgset:{job_id}:{t.chat_id}".encode(),
                    )
                ]
                for t in targets
            ]
            rows.append([Button.inline("⬅️ Back", data=f"tgback:{job_id}".encode())])
            await event.answer()
            msg = await event.get_message()
            await _safe_edit(msg, f"📡 Choose target channel/group for:\n**{job.title}**", buttons=rows)
            return

        if data.startswith("tgset:") or data.startswith("tgback:"):
            parts = data.split(":")
            job_id = parts[1]
            job = db.get_job(job_id, user_id)
            if job is None:
                await event.answer("This link selection expired. Send the link again.", alert=True)
                return
            if data.startswith("tgset:"):
                chosen_chat_id = int(parts[2])
                db.update_job_target(job_id, user_id, chosen_chat_id)
                job = db.get_job(job_id, user_id)
                assert job is not None
                await event.answer("Target selected for this video.")
            else:
                await event.answer()

            targets = db.list_targets(user_id)
            target = (
                db.get_target(user_id, job.target_chat_id)
                if job.target_chat_id is not None
                else None
            ) or db.get_default_target(user_id)
            if target is None:
                await event.answer("No connected targets found.", alert=True)
                return

            options = [FormatOption.from_dict(item) for item in job.formats]
            buttons = _build_option_buttons(
                job_id=job.job_id,
                options=options,
                active_target=target,
                target_count=len(targets),
            )
            msg = await event.get_message()
            await _safe_edit(
                msg,
                f"🎬 **{job.title}**\n"
                f"⏱ Duration: `{format_duration(job.duration)}`\n"
                f"📡 Target: **{target.title}**\n\n"
                "Select Audio or Video quality (Low → High):",
                buttons=buttons,
            )
            return

        if data.startswith("dl:"):
            _, job_id, option_id = data.split(":", 2)
            job = db.get_job(job_id, user_id)
            if job is None:
                await event.answer("This link selection expired. Send the link again.", alert=True)
                return

            options = [FormatOption.from_dict(item) for item in job.formats]
            option = next((opt for opt in options if opt.id == option_id), None)
            if option is None:
                await event.answer("Selected quality option was not found.", alert=True)
                return

            target = (
                db.get_target(user_id, job.target_chat_id)
                if job.target_chat_id is not None
                else None
            ) or db.get_default_target(user_id)
            if target is None:
                await event.answer("No connected target channel/group found.", alert=True)
                return

            # Consume the job immediately so double-clicks don't duplicate transfers.
            db.delete_job(job.job_id)
            await event.answer("Starting transfer...")

            status_msg = await event.get_message()
            await _safe_edit(
                status_msg,
                f"⏳ Queued **{job.title}**\nOption: `{option.label}`\nTarget: **{target.title}**",
                buttons=None,
            )

            _spawn_task(
                _process_transfer(
                    client=client,
                    settings=settings,
                    transfer_semaphore=transfer_semaphore,
                    status_msg=status_msg,
                    url=job.url,
                    title=job.title,
                    option=option,
                    target=target,
                )
            )

    try:
        await client.run_until_disconnected()
    finally:
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()


async def _inspect_and_prompt(
    db: Database,
    settings: Settings,
    status_msg: Any,
    user_id: int,
    url: str,
    active_target: TargetChat,
    target_count: int,
) -> None:
    """Inspect a YouTube link with timeout/logging and present quality buttons."""
    t0 = time.monotonic()
    logger.info("Inspecting URL for user=%s: %s", user_id, url)
    try:
        inspection = await asyncio.wait_for(
            inspect_youtube(
                url,
                max_bytes=settings.max_upload_bytes,
                cookies_file=settings.cookies_file,
                cache_dir=settings.data_dir / "ytdlp-cache",
            ),
            timeout=180.0,
        )
    except asyncio.TimeoutError:
        logger.error("Inspection timed out after 180s for %s", url)
        await _safe_edit(
            status_msg,
            "❌ YouTube inspection timed out after 180s. Please try again in a moment.",
        )
        return
    except YouTubeError as exc:
        logger.warning("Inspection failed for %s: %s", url, exc)
        await _safe_edit(status_msg, f"❌ {exc}")
        return
    except Exception as exc:
        logger.exception("Unexpected error inspecting %s", url)
        await _safe_edit(status_msg, f"❌ Unexpected error inspecting link: {exc}")
        return

    logger.info(
        "Inspected '%s' (%d options) in %.1fs",
        inspection.title,
        len(inspection.options),
        time.monotonic() - t0,
    )

    job_id = db.create_job(
        user_id=user_id,
        url=inspection.url,
        title=inspection.title,
        duration=inspection.duration,
        formats=[opt.to_dict() for opt in inspection.options],
        target_chat_id=active_target.chat_id,
    )

    duration_str = format_duration(inspection.duration)
    uploader_line = f"👤 {inspection.uploader}\n" if inspection.uploader else ""
    buttons = _build_option_buttons(
        job_id=job_id,
        options=inspection.options,
        active_target=active_target,
        target_count=target_count,
    )
    await _safe_edit(
        status_msg,
        f"🎬 **{inspection.title}**\n"
        f"{uploader_line}"
        f"⏱ Duration: `{duration_str}`\n"
        f"📡 Target: **{active_target.title}**\n\n"
        "Select Audio or Video quality (Low → High):",
        buttons=buttons,
    )


async def _process_transfer(
    client: TelegramClient,
    settings: Settings,
    transfer_semaphore: asyncio.Semaphore,
    status_msg: Any,
    url: str,
    title: str,
    option: FormatOption,
    target: TargetChat,
) -> None:
    """Download to an isolated temp folder, upload to target, and immediately delete temp files."""
    loop = asyncio.get_running_loop()
    last_update = 0.0
    notified_postprocess = False

    def _schedule_progress(phase: str, done_bytes: int, total_bytes: int | None) -> None:
        nonlocal last_update
        now = time.monotonic()
        if now - last_update < PROGRESS_INTERVAL_SECONDS:
            return
        last_update = now
        if total_bytes and total_bytes > 0:
            pct = min(100.0, (done_bytes / total_bytes) * 100.0)
            detail = f"{pct:.0f}% ({format_bytes(done_bytes)} / {format_bytes(total_bytes)})"
        else:
            detail = format_bytes(done_bytes)
        text = (
            f"{phase} **{title}**\n"
            f"Option: `{option.label}`\n"
            f"Target: **{target.title}**\n"
            f"Progress: `{detail}`"
        )
        loop.call_soon_threadsafe(_spawn_task, _safe_edit(status_msg, text))

    def _schedule_postprocess() -> None:
        nonlocal notified_postprocess
        if notified_postprocess:
            return
        notified_postprocess = True
        action_label = "🔄 Converting audio..." if option.kind == "audio" else "🔄 Merging video & audio..."
        text = (
            f"{action_label}\n"
            f"**{title}**\n"
            f"Option: `{option.label}`\n"
            f"Target: **{target.title}**"
        )
        loop.call_soon_threadsafe(_spawn_task, _safe_edit(status_msg, text))

    async with transfer_semaphore:
        try:
            with tempfile.TemporaryDirectory(prefix="videobot_") as tmp_dir:
                await _safe_edit(
                    status_msg,
                    f"⬇️ Downloading **{title}** (`{option.label}`)...",
                )
                media = await download_format(
                    url=url,
                    option=option,
                    temp_dir=Path(tmp_dir),
                    max_bytes=settings.max_upload_bytes,
                    progress_callback=lambda d, t: _schedule_progress("⬇️ Downloading", d, t),
                    postprocess_callback=_schedule_postprocess,
                    cookies_file=settings.cookies_file,
                    cache_dir=settings.data_dir / "ytdlp-cache",
                )

                await _safe_edit(
                    status_msg,
                    f"⬆️ Uploading **{media.title}** ({format_bytes(media.size_bytes)}) "
                    f"to **{target.title}**...",
                )

                if media.kind == "audio":
                    attributes = [
                        DocumentAttributeAudio(
                            duration=media.duration,
                            title=media.title,
                            performer=media.uploader,
                        )
                    ]
                    mime_type = "audio/mpeg"
                    supports_streaming = False
                else:
                    attributes = [
                        DocumentAttributeVideo(
                            duration=float(media.duration),
                            w=media.width or 1280,
                            h=media.height or 720,
                            supports_streaming=True,
                        )
                    ]
                    mime_type = "video/mp4"
                    supports_streaming = True

                last_upload_update = 0.0

                def _upload_progress(sent: int, total: int) -> None:
                    nonlocal last_upload_update
                    now = time.monotonic()
                    if now - last_upload_update < PROGRESS_INTERVAL_SECONDS and sent < total:
                        return
                    last_upload_update = now
                    pct = min(100.0, (sent / total) * 100.0) if total else 0.0
                    text = (
                        f"⬆️ Uploading **{media.title}** to **{target.title}**\n"
                        f"Progress: `{pct:.0f}% ({format_bytes(sent)} / {format_bytes(total)})`"
                    )
                    asyncio.create_task(_safe_edit(status_msg, text))

                uploaded_handle = await fast_upload_file(
                    client,
                    media.file_path,
                    progress_callback=_upload_progress,
                    concurrency=8,
                )

                sent_msg = await client.send_file(
                    target.chat_id,
                    uploaded_handle,
                    caption=media.title,
                    mime_type=mime_type,
                    attributes=attributes,
                    thumb=str(media.thumb_path) if media.thumb_path else None,
                    supports_streaming=supports_streaming,
                )

            # TemporaryDirectory has now been deleted; nothing remains locally.
            msg_link = ""
            if target.username and getattr(sent_msg, "id", None):
                msg_link = f"\n🔗 https://t.me/{target.username}/{sent_msg.id}"

            await _safe_edit(
                status_msg,
                f"✅ Sent **{media.title}** ({format_bytes(media.size_bytes)}) "
                f"to **{target.title}**.\n"
                f"🧹 Temporary local file deleted.{msg_link}",
            )
        except Exception as exc:
            logger.exception("Transfer failed for %s", url)
            await _safe_edit(
                status_msg,
                f"❌ Transfer failed for **{title}**: {exc}\n"
                "🧹 Any temporary files have been cleaned up.",
            )


def run() -> None:
    """Configure logging, load settings, and run the Telegram bot."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    settings = load_settings()
    asyncio.run(_run_bot(settings))
