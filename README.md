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

## Docker / PaaS Deployment (Render, Railway, Koyeb, Fly.io)

This repo includes a `Dockerfile` (with `ffmpeg`, `openssl`, `uv`, and Python 3.15) plus automatic `$PORT` HTTP health responses (`200 ok`) for Web Service platforms:

1. Connect your GitHub repository to **Render**, **Railway**, **Koyeb**, or **Fly.io** and select **Docker** runtime.
2. Add environment variables in the platform dashboard:
   - `BOT_TOKEN`
   - `API_ID`
   - `API_HASH`
   - `ALLOWED_USER_IDS`
   - *(Optional)* `DEFAULT_TARGET_CHAT` (e.g. `@your_channel` or `-1001234567890`) so your target reconnects automatically after ephemeral container restarts.
   - *(Recommended on cloud hosts)* Either add a **Secret File** named `cookies.txt` (mounted at `/etc/secrets/cookies.txt` on Render—detected automatically) **or** set `YT_COOKIES_B64` to the base64 string of your exported YouTube `cookies.txt` so YouTube does not block the server IP.
3. **Platform notes:**
   - **Render:** Select **Docker**; if using a Web Service, Render sets `PORT` automatically and the built-in health server responds `200 ok`. *(Note: Render Free Web Services sleep after 15 minutes of inactivity and only have 512 MB RAM—for large 1–2 GB videos, use Oracle Cloud or a paid worker/instance with more RAM and disk.)*

## Oracle Cloud (Always Free Ubuntu VPS) Deployment

1. **Create an Oracle Cloud VM:**
   - Choose **Ubuntu 24.04** (recommended: `VM.Standard.A1.Flex` Always Free ARM64, e.g., 2–4 OCPUs, 12–24 GB RAM, 50+ GB boot volume).
   - Download the SSH private key (`*.key`) and note your VM's public IP.
   - *(No inbound firewall ports are needed—MTProto connects outbound.)*

2. **SSH into the VM and clone your repo:**
   ```bash
   git clone https://github.com/Procreator42/techvideo.git ~/video-bot
   cd ~/video-bot
   chmod +x deploy/setup-ubuntu.sh
   ./deploy/setup-ubuntu.sh
   ```

3. **Copy `.env` (and optionally `data/` so connected targets carry over) from your Windows PC:**
   ```powershell
   scp -i C:\path\to\oracle.key d:\tech\video-bot\.env ubuntu@<VM_PUBLIC_IP>:~/video-bot/.env
   scp -i C:\path\to\oracle.key -r d:\tech\video-bot\data ubuntu@<VM_PUBLIC_IP>:~/video-bot/data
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

6. **If YouTube asks to "Sign in to confirm you're not a bot" on a cloud server:**
   - Export YouTube cookies from your browser (Netscape format `cookies.txt`), upload to `~/video-bot/data/cookies.txt`, and add `YT_COOKIES_FILE=data/cookies.txt` to `.env`, then restart (`sudo systemctl restart video-bot`).

## DM Commands

- `/start` or `/help` — Show status and usage instructions
- `/connect @channel` or `/connect -1001234567890` — Connect a target channel or group (or forward any post from a channel into the bot DM)
- `/targets` — List, switch default, or remove connected target channels/groups
- `/myid` — Display your numeric Telegram user ID
