# Video Bot (YouTube → Telegram Channel/Group)

DM-only Telegram bot using `telethon` (MTProto, up to **2 GB** uploads), `yt-dlp`, and `ffmpeg`.

- **DM-only control:** Ignores all messages in groups and channels; only responds in private chat to `ALLOWED_USER_IDS`.
- **No permanent local storage:** Downloads to a temporary directory, uploads to the connected target channel/group, and immediately deletes the temporary files.
- **Audio & Video quality picker:** Shows inline buttons for Audio (64k / 128k / 320k MP3) and Video resolutions (Low → High) with estimated sizes.
- **Fast transfers:** Uses OpenSSL `libcrypto` C-speed AES-IGE encryption and 8-worker pipelined chunk uploads.

## Local Setup (Windows)

1. Copy `.env.example` to `.env` and fill in `BOT_TOKEN`, `API_ID`, `API_HASH`, and `ALLOWED_USER_IDS`.
2. Add your bot as an **Admin** (with permission to post messages/media) in your destination channel or group.
3. Run the bot:

```powershell
uv run video-bot
```

## Oracle Cloud (Always Free Ubuntu VPS) Deployment

1. **Create an Oracle Cloud VM:**
   - Choose **Ubuntu 24.04** (recommended: `VM.Standard.A1.Flex` Always Free ARM64, e.g., 2–4 OCPUs, 12–24 GB RAM, 50+ GB boot volume).
   - Download the SSH private key (`*.key`) and note your VM's public IP.
   - *(No inbound firewall ports are needed—MTProto connects outbound.)*

2. **Copy `video-bot` to the VM** (from PowerShell on your PC, excluding `.venv` and `data` or optionally copying `data/` to keep connected targets):
   ```powershell
   scp -i C:\path\to\oracle.key -r d:\tech\video-bot ubuntu@<VM_PUBLIC_IP>:~/video-bot
   ```
   *(If you already connected your channel locally and want to reuse the same session/targets, keep `data/` and `.env` when copying; otherwise create `.env` on the server.)*

3. **SSH into the VM and run setup:**
   ```bash
   ssh -i /path/to/oracle.key ubuntu@<VM_PUBLIC_IP>
   cd ~/video-bot
   rm -rf .venv
   chmod +x deploy/setup-ubuntu.sh
   ./deploy/setup-ubuntu.sh
   ```

4. **Test interactively first:**
   ```bash
   ~/.local/bin/uv run video-bot
   ```

5. **Run 24/7 in background with `systemd`:**
   ```bash
   sudo cp ~/video-bot/deploy/video-bot.service /etc/systemd/system/video-bot.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now video-bot
   sudo journalctl -u video-bot -f
   ```

6. **If YouTube asks to "Sign in to confirm you're not a bot" on Oracle Cloud:**
   - Export YouTube cookies from your browser (Netscape format `cookies.txt`), upload to `~/video-bot/data/cookies.txt`, and add `YT_COOKIES_FILE=data/cookies.txt` to `.env`, then restart (`sudo systemctl restart video-bot`).

## DM Commands

- `/start` or `/help` — Show status and usage instructions
- `/connect @channel` or `/connect -1001234567890` — Connect a target channel or group (or forward any post from a channel into the bot DM)
- `/targets` — List, switch default, or remove connected target channels/groups
- `/myid` — Display your numeric Telegram user ID
