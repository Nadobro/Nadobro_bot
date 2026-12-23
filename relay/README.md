# LOWIQPTS Relay Service

A FastAPI + Telethon relay that proxies DM conversations between Nadobro users and the @lowiqpts Telegram bot for points lookups.

## How It Works

1. Nadobro sends `POST /sessions/start` with a user's wallet address
2. The relay opens a DM with @lowiqpts and sends `/nado <wallet>`
3. @lowiqpts replies with points data
4. Nadobro polls `GET /events/poll` to receive those replies
5. When done, Nadobro sends `POST /sessions/close`

## Operational constraints

- **Nadobro side:** LOWIQPTS pending refresh state is stored in in-memory `bot_data`. Use **one running bot process per Telegram bot token** (single Fly Machine or one webhook worker group with sticky routing). Multiple unrelated processes backing the same token will drop pending rows so replies like `0` or inline **Yes** fall through to other handlers.

- **Relay side:** One Telethon account talks to @lowiqpts for every user, and replies carry no session id, so only **one conversation is open at a time**. Another user's `POST /sessions/start` gets `channel_busy` at once.
  - A message we sent keeps the channel until @lowiqpts answers it, even if the user cancelled, for at most `RELAY_ANSWER_WAIT_SECONDS`. The late answer to a cancelled conversation is dropped.
  - With nothing unanswered, a holder gives way to a waiting user after `RELAY_SESSION_IDLE_SECONDS` without a message or `RELAY_SESSION_MAX_SECONDS` in total. The next conversation can start `RELAY_SESSION_HANDOFF_SECONDS` after the last message.

- **Reply routing:** A reply that names the wallet of a finished conversation is dropped. Any message from @lowiqpts counts as the answer to the oldest unanswered message, so if it ever sends an interim "working on it" note, or answers after `RELAY_ANSWER_WAIT_SECONDS`, a report without a wallet address could still reach the next user. Raise the limits if that happens.

## Prerequisites

### 1. Get Telegram API Credentials

1. Go to [https://my.telegram.org](https://my.telegram.org)
2. Log in with the phone number of the Telegram account that will DM @lowiqpts
3. Go to **API development tools**
4. Create a new application (any name/description)
5. Copy your **API ID** (a number) and **API Hash** (a hex string)

### 2. First-Time Telethon Login

Before deploying, you need to create a session file by logging in once locally:

```bash
cd relay
pip install telethon

export TELEGRAM_API_ID="your_api_id_number"
export TELEGRAM_API_HASH="your_api_hash_string"
python3 scripts/first_login.py
```

**Or** a one-liner (replace placeholders):

```bash
python -c "
from telethon.sync import TelegramClient
client = TelegramClient('relay_session', YOUR_API_ID, 'YOUR_API_HASH')
client.start()
print('Logged in as:', client.get_me().username)
client.disconnect()
"
```

This will prompt for your phone number and a verification code (and 2FA password if enabled). It creates a `relay_session.session` file in the `relay/` folder by default — this is your persistent login. For Fly.io, copy or mount this file to the path in `SESSION_PATH` (default `/data/relay.session`).

### 3. Verify DM Works

```bash
python -c "
from telethon.sync import TelegramClient
client = TelegramClient('relay_session', YOUR_API_ID, 'YOUR_API_HASH')
client.start()
entity = client.get_entity('lowiqpts')
client.send_message(entity, '/nado 0x0000000000000000000000000000000000000000')
print('Message sent!')
client.disconnect()
"
```

## Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `TELEGRAM_API_ID` | Yes | — | From my.telegram.org |
| `TELEGRAM_API_HASH` | Yes | — | From my.telegram.org |
| `DATABASE_URL` | Yes | — | PostgreSQL connection string (your Supabase URL) |
| `RELAY_AUTH_TOKEN` | Yes | — | Shared secret for Bearer auth (same as `LOWIQPTS_RELAY_AUTH_TOKEN` in Nadobro) |
| `LOWIQPTS_USERNAME` | No | `lowiqpts` | Telegram username to DM |
| `SESSION_PATH` | No | `/data/relay.session` | Path to Telethon session file |
| `RELAY_ANSWER_WAIT_SECONDS` | No | `1800` | How long an unanswered message keeps the channel (@lowiqpts can take 20+ minutes) |
| `RELAY_SESSION_IDLE_SECONDS` | No | `300` | Silence after which a conversation with nothing unanswered gives way to a waiting user |
| `RELAY_SESSION_MAX_SECONDS` | No | `900` | Total time after which a conversation with nothing unanswered gives way to a waiting user |
| `RELAY_SESSION_HANDOFF_SECONDS` | No | `10` | Quiet time between two users' conversations |
| `PORT` | No | `8080` | HTTP server port |

## Deploy to Fly.io

Run every `fly` command from the **repo root**: `relay/fly.toml` builds with the repo root as the Docker context. Keep the Telethon session file and token files out of the image. Both `.dockerignore` files exclude them, and the relay reads its session from the `/data` volume.

### One-time setup

```bash
# Create the Fly app
fly apps create nadobro-relay

# Create a persistent volume for the Telethon session file
fly volumes create relay_data --size 1 --region ams --app nadobro-relay

# Set secrets
fly secrets set --app nadobro-relay \
  TELEGRAM_API_ID="your_api_id" \
  TELEGRAM_API_HASH="your_api_hash" \
  DATABASE_URL="postgresql://user:pass@host:port/db" \
  RELAY_AUTH_TOKEN="your_shared_secret"

# Upload your session file to the volume
# Option A: Deploy first, then SSH in and copy the file
fly deploy . --config relay/fly.toml
fly ssh console --app nadobro-relay
# Inside the machine:
# mkdir -p /data
# then paste/upload your .session file to /data/relay.session

# Option B: Use Telethon StringSession (advanced)
# Generate a string session locally, set it as TELETHON_STRING_SESSION env var,
# and modify telegram_client.py to use StringSession instead of file-based session.
# See Telethon docs: https://docs.telethon.dev/en/stable/concepts/sessions.html
```

### Deploy

```bash
fly deploy . --config relay/fly.toml
```

### Check the image for leaked logins

Images built before the root `.dockerignore` excluded these files may contain them:

```bash
fly ssh console --app nadobro-relay -C "ls -a /app/relay"
```

If a `.session` or `.relay_auth_token_generated` file is listed, end that Telegram session from the account's device list, log in again, and rotate `RELAY_AUTH_TOKEN`.

### Verify

```bash
curl https://nadobro-relay.fly.dev/health
# {"ok":true,"service":"lowiqpts-relay"}
```

## Configure Nadobro

Set these environment variables on your Nadobro bot:

```
LOWIQPTS_RELAY_BASE_URL=https://nadobro-relay.fly.dev
LOWIQPTS_RELAY_AUTH_TOKEN=your_shared_secret
LOWIQPTS_RELAY_TIMEOUT_SECONDS=15
LOWIQPTS_RELAY_POLL_SECONDS=2
```

## Local Development

Run from the **repo root** (not from inside `relay/`):

```bash
pip install -r relay/requirements.txt

export TELEGRAM_API_ID="..."
export TELEGRAM_API_HASH="..."
export DATABASE_URL="postgresql://..."
export RELAY_AUTH_TOKEN="dev-token"
export SESSION_PATH="./relay_session.session"

python -m uvicorn relay.main:app --host 0.0.0.0 --port 8080 --reload
```

## API Endpoints

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `GET` | `/health` | No | Health check |
| `POST` | `/sessions/start` | Yes | Start a new DM session with @lowiqpts |
| `POST` | `/sessions/reply` | Yes | Send user reply into active DM |
| `GET` | `/events/poll` | Yes | Poll buffered @lowiqpts messages |
| `POST` | `/sessions/close` | Yes | Close a session |

## Architecture Notes

- **Single instance only** — Telethon MTProto sessions conflict if multiple instances connect with the same account. `fly.toml` is configured with `min_machines_running = 1` and `auto_stop_machines = "off"`.
- **Session persistence** — The Telethon `.session` file is stored on a Fly volume at `/data/`. If the volume is lost, you'll need to log in again.
- **Idle cleanup** — Sessions inactive for >5 minutes are automatically marked as expired.
- **Event buffer** — All @lowiqpts messages are stored in PostgreSQL and served via cursor-based pagination. Events are never deleted (for audit), but idle session cleanup prevents indefinite growth.
