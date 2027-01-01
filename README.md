# Discord Relay Bot

A small Discord bot that lets approved members send messages through a webhook. Once a member runs `/activate`, every message they post in a server channel is reposted by a channel webhook under their display name and avatar, and the original message is removed. Running `/deactivate` stops it for that member in that server.

Built with [discord.py](https://github.com/Rapptz/discord.py) 2.x, `aiosqlite` and Python 3.11+.

## How it works

For each `on_message` event the bot:

1. **Filters what it sees.** DMs, bot messages, webhook messages and system messages (joins, pins, boosts, ...) are ignored. Relayed messages are webhook messages, so they are never picked up again. A small LRU of recent message IDs also guards against duplicate gateway events.
2. **Checks activation.** It asks SQLite whether `(author_id, guild_id)` is active. If not, the message is left alone. A database error is logged and the message is still left alone.
3. **Captures the message first.** Content, display name, avatar URL, attachments and channel name are stored before anything is deleted.
4. **Prepares attachments.** Files are downloaded while the total fits `MAX_ATTACHMENT_BYTES` (8 MiB by default) and Discord's 10-file limit. Anything too large, over budget, beyond 10 files or failing to download is not uploaded; instead a link to the original file with a short reason is appended to the message text. Content plus notes is kept within Discord's 2000-character limit.
5. **Posts the replacement.** `webhook.send(...)` is called with the member's display name (sanitised for Discord's webhook username rules), avatar, content and files, with `AllowedMentions.none()` so mentions never ping anyone. If the webhook call fails, the error is logged with secrets redacted and the original message is kept.
6. **Deletes the original.** Only after the webhook post succeeded. If deletion fails (for example the bot is missing *Manage Messages*), the webhook post is deleted again so the message is neither duplicated nor lost. If the original is already gone (`NotFound`), the replacement stays and it's logged as relayed.

Messages with no text and no relayable attachment (a sticker-only message, for example) are left untouched. Each message runs in its own task with a per-channel `asyncio.Lock`, so a slow webhook or large file never blocks the gateway, messages in one channel stay in order, and different channels are handled concurrently. Per-message failures are caught and logged; they don't take the bot down.

## Architecture

```
discord-relay-bot/
├── bot.py            # RelayBot, RelayCog (/activate, /deactivate, on_message), main()
├── relay.py          # MessageRelay: eligibility, capture, attachments, webhook post, rollback
├── database.py       # SQLite store for per-server activation
├── config.py         # Env/.env loading, validation, secret redaction, logging setup
├── requirements.txt
├── .env.example
├── .gitignore
├── LICENSE
├── README.md
└── tests/            # unittest suite, no network or Discord needed
```

| Where | What it does |
|---|---|
| `bot.py` – `RelayBot` | Creates the client with four intents (`Guilds`, `Guild Members`, `Guild Messages`, `Message Content`), opens the database and webhook HTTP session in `setup_hook`, validates the webhook, adds the cog and syncs slash commands. |
| `bot.py` – `RelayCog` | `/activate` checks the required role and saves the activation. `/deactivate` clears it and needs no role. The `on_message` listener hands events to the relay without blocking. |
| `relay.py` – `MessageRelay` | The interception pipeline described above. |
| `database.py` – `Database` | Async SQLite wrapper (WAL mode, busy timeout) with `activate`, `deactivate`, `is_active`, `get_activation`, `list_active_users`. |
| `config.py` | Reads `.env` and environment variables, validates `WEBHOOK_URL`, and redacts secrets from all log output (including tracebacks). |

## Database

SQLite at `DATABASE_PATH` (default `data/relay.db`), created on first start:

```sql
CREATE TABLE IF NOT EXISTS active_users (
    user_id      INTEGER NOT NULL,
    guild_id     INTEGER NOT NULL,
    is_active    INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    activated_at TEXT,
    PRIMARY KEY (user_id, guild_id)
);
CREATE INDEX IF NOT EXISTS idx_active_users_guild_active
    ON active_users (guild_id, is_active);
```

- The primary key is `(user_id, guild_id)`, so activation is per server. The same person can be active in one server and inactive in another, and `/deactivate` only touches their row in the current server.
- `/deactivate` is a soft update: `is_active` becomes `0` and the row stays for history. Every check requires `is_active = 1`.
- `activated_at` is an ISO-8601 UTC timestamp, refreshed on each `/activate`.
- Changes are committed immediately, so activation survives restarts and reconnects.
- One `aiosqlite` connection with `journal_mode=WAL` and `busy_timeout=5000`. Queries are `await`ed, so disk I/O doesn't block the event loop.
- `sqlite3` errors are wrapped in `DatabaseError`. Commands reply with an ephemeral error, and message interception treats the member as not active.

## Discord API limitations

- **A webhook post isn't a real user message.** It shows the member's display name and avatar, but clients still mark it as a webhook/bot message. It can't be replied to as that member or receive reactions on their account, and it has no ID link to the original.
- **One webhook posts to one channel.** Messages from every channel (and every member) land in the webhook's channel. The source channel is captured and written to the log rather than added to the message, so the text stays what the member wrote.
- **Deleting needs permissions.** Removing another member's message requires *Manage Messages* and *View Channel* in that channel. If deletion fails, the webhook post is rolled back and the problem is logged.
- **Content limits.** 2000 characters per message, 10 files per webhook post, and an upload limit that depends on the server's boost tier (8 MiB at tier 0, which is why `MAX_ATTACHMENT_BYTES` defaults to 8388608).
- **Webhook usernames** must be 1–80 characters and can't contain `clyde` or `discord`. Those words are stripped from display names, falling back to the account username or `User`.
- **Attachments and embeds.** Files are re-uploaded with the same filename, bytes and `SPOILER_` prefix. Stickers, bot embeds, polls, reply references and forwarded metadata are not recreated; messages are relayed as text plus files. Messages with nothing relayable are left untouched.
- **Rate limits.** discord.py handles HTTP 429 responses for webhook requests. Per-channel serialisation adds some pacing; a message that still fails keeps its original.
- **Privileged intents.** Reading message content requires *Message Content Intent*, and resolving roles/nicknames requires *Server Members Intent*. Both have to be enabled in the Developer Portal or Discord refuses the connection.
- **Gateway latency.** Relay happens after the gateway event and needs a webhook round-trip plus a deletion, so a message can be visible twice for a moment, and other bots may see the original first.
- **Slash commands.** Global commands can take up to an hour to show up. Set `GUILD_ID` while testing to sync to one server instantly.

## Setup

### 1. Requirements

- Python 3.11 or newer
- A Discord server where you can create a role, invite a bot and manage a channel webhook

### 2. Create the Discord application

1. Open <https://discord.com/developers/applications>, click **New Application**, then go to **Bot**.
2. Click **Reset Token** and copy the token; this is `DISCORD_TOKEN`.
3. Under **Privileged Gateway Intents**, enable **Server Members Intent** and **Message Content Intent**. The other two intents the bot asks for (`Guilds` and `Guild Messages`) are non-privileged and need no toggle.

   ```python
   intents = discord.Intents(guilds=True, members=True, guild_messages=True, message_content=True)
   ```

### 3. Invite the bot

Under **OAuth2 → URL Generator**, select scopes **bot** and **applications.commands** and these permissions:

- View Channels
- Send Messages
- Manage Messages *(to delete members' original messages)*
- Attach Files *(to re-upload attachments)*
- Read Message History
- Embed Links

Or use this URL with your application ID filled in:

```
https://discord.com/api/oauth2/authorize?client_id=<APPLICATION_ID>&permissions=125952&scope=bot%20applications.commands
```

The bot needs View Channel and Manage Messages in every channel whose messages it should intercept.

### 4. Set up the required role

The built-in default role ID is **`1439566202581028966`**. Make sure that role exists in your server and give it to members who should be able to use `/activate` (turn on Developer Mode under User Settings → Advanced to copy role IDs). If your role has a different ID, set `REQUIRED_ROLE_ID` in `.env`; that value always wins over the default.

### 5. Create the webhook

1. Server Settings → **Integrations** → **Webhooks** → **New Webhook** (or Channel Settings → Integrations → Webhooks).
2. Pick the channel where relayed messages should appear.
3. Click **Copy Webhook URL**. It looks like `https://discord.com/api/webhooks/<id>/<token>`. This is `WEBHOOK_URL`.

### 6. Configure `.env`

```bash
cp .env.example .env      # Windows: copy .env.example .env
```

Edit `.env`:

```ini
DISCORD_TOKEN=your-bot-token
WEBHOOK_URL=https://discord.com/api/webhooks/123456789012345678/your-webhook-token
REQUIRED_ROLE_ID=1439566202581028966
DATABASE_PATH=data/relay.db
MAX_ATTACHMENT_BYTES=8388608
LOG_LEVEL=INFO
# GUILD_ID=123456789012345678   # optional, instant slash-command sync for one server
```

Real environment variables override values from `.env`. The token and webhook URL are never hardcoded and are redacted from all log output.

### 7. Install and run

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python bot.py
```

A virtual environment is recommended so the project gets a clean `discord.py 2.x` install. If you'd rather not activate it, call the interpreter directly (`.venv\Scripts\python.exe bot.py` on Windows, `.venv/bin/python bot.py` elsewhere).

Expected startup log:

```
Webhook validated (webhook id ..., channel id ...).
Synced 2 slash command(s) globally. Discord may take up to an hour to show them.
```

(With `GUILD_ID` set, the second line says `Synced 2 slash command(s) to guild ...` instead.)

If the webhook is invalid at startup, the bot logs an error without the URL and disables relaying: messages stay untouched, `/deactivate` still works, and `/activate` tells the member the relay is unavailable until `WEBHOOK_URL` is fixed.

## Usage

- **`/activate`** (ephemeral reply)
  - Without the required role: *"You don't have the required role to activate this feature."*
  - With the role: stored in SQLite as active for this server and confirmed.
- **`/deactivate`** (ephemeral reply, works even if the member lost the role)
  - Marks the member inactive for this server: *"Your message relay has been deactivated. Your messages will now appear normally."* Other members and other servers are not affected.
- While active, every message the member sends in an accessible server text channel is replaced through the webhook.

### Error handling

| Situation | What happens |
|---|---|
| Unauthorized `/activate` | Ephemeral denial, nothing saved |
| Missing delete permission | Webhook post rolled back, original kept, error logged |
| Original already deleted | Replacement stays, logged as relayed |
| Webhook delivery failure | Original kept, error logged, bot keeps running |
| Invalid webhook at startup | Relay disabled, error logged without the URL, commands still work |
| Database error | Ephemeral error in commands; message left untouched during interception |
| Large / too many attachments | Not uploaded; original link added to the relayed content |
| Rate limit (429) | Retried by discord.py; per-channel queue avoids most of them |
| Bot restart | Activations persist in SQLite; webhook is validated again |

## Tests

The suite uses only the standard library (`unittest`) and fake Discord objects, so it needs no token, network or server:

```bash
python -m unittest discover -v
```

It covers authorized and unauthorized `/activate` (including missing role, wrong role, DM usage and database errors), `/deactivate` (without role, per-server, other members unaffected), message interception and webhook replacement, non-activated members, several activated members at once, loop prevention for bots/webhooks/duplicate events, webhook failures, rollback when deletion fails, attachments (multiple files, oversized, budget, download failure, 10-file limit, long content), webhook validation at startup, concurrency and ordering, DB persistence across restarts, config validation and secret redaction in logs.

## Troubleshooting

- **`ImportError: cannot import name 'MissingApplicationID' from 'discord.errors'`** – an incompatible package (usually `discord.py-self`) is installed in the same Python environment and overwrote files in the shared `discord` folder. Run the bot and tests from the project virtual environment instead (`.venv\Scripts\python.exe bot.py`, `.venv\Scripts\python.exe -m unittest discover -v` on Windows) and never install `discord.py-self` into it. PowerShell script activation can be blocked by execution policy; calling `.venv\Scripts\python.exe` directly always works. To repair a global Python you don't need `discord.py-self` in: `python -m pip uninstall -y discord.py-self discord.py`, then `python -m pip install "discord.py>=2.3,<3.0" aiohttp aiosqlite python-dotenv`.
- **Slash commands fail with "The application did not respond" and the startup log says "Application has an interaction endpoint URL set"** – the Discord application has an Interactions Endpoint URL configured (Developer Portal → General Information). Discord sends slash-command interactions to that URL instead of the bot's gateway connection, so the bot never sees them. Clear the field, save, and restart the bot.
- **Bot exits with "Privileged intents are disabled"** – enable *Server Members Intent* and *Message Content Intent* in the Developer Portal (Bot → Privileged Gateway Intents).
- **`Configuration error: WEBHOOK_URL is not set / not a valid Discord webhook URL`** – copy the URL again from Channel Settings → Integrations → Webhooks. It needs the 17–20 digit webhook ID and the full token.
- **`/activate` says the required role could not be found** – the role ID in `REQUIRED_ROLE_ID` doesn't exist in that server. Put your role's ID in `.env` as `REQUIRED_ROLE_ID=...` and restart. `.env` overrides the built-in default `1439566202581028966`; a stale real environment variable would override `.env`.
- **Slash commands don't show up** – wait up to an hour for global commands, restart Discord, or set `GUILD_ID` and restart the bot for an instant guild sync. Run only one bot instance at a time: two instances would each relay the same message and create duplicates.
- **Messages aren't being replaced** – check that the member ran `/activate` successfully, the bot can View Channel and Manage Messages in the source channel, and the log shows no webhook or delete errors.
- **A message stayed visible** – that's intentional when webhook delivery failed. Check the log (try `LOG_LEVEL=DEBUG`; secrets are redacted).
- **An attachment shows up as a link** – it was over `MAX_ATTACHMENT_BYTES` (8 MiB by default) or over the 10-file/combined-size budget for that message. Raise the limit if your server's upload limit allows it.

## Security notes

- Keep `.env` out of git; it's already in `.gitignore`.
- Never share the webhook URL; anyone with it can post to that channel. Delete and recreate the webhook, then update `.env`, if it leaks.
- The bot never sends the webhook URL or tokens to Discord. All log output goes through `RedactingFormatter`, which strips the bot token, the webhook URL and any `api/webhooks/<id>/<token>` fragment, including inside error messages and tracebacks.

## License

MIT – see [LICENSE](LICENSE).
