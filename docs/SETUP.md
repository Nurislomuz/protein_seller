# Setup and deployment

## Prerequisites

- Python 3.11
- A bot token from [@BotFather](https://t.me/BotFather)
- At least one Gemini API key
- A private Telegram channel where the bot is an administrator

## Environment variables

Set them in the environment or in a `.env` file in the project root. Existing environment variables take priority.

| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_TOKEN` | Yes | Bot token. `TELEGRAM_BOT_TOKEN` and `BOT_TOKEN` also work. |
| `GEMINI_API_KEY_1` … `_20` | Yes | Used in order, with failover. `GEMINI_API_KEY` or comma-separated `GEMINI_API_KEYS` also work. |
| `ADMIN_IDS` | Set it | Comma-separated Telegram user IDs. |
| `OPERATOR_CHANNEL_ID` | Set it | Channel that receives orders. |
| `GEMINI_MODEL` | No | Default: `gemini-3.5-flash-lite`. |
| `PORT` | No | Starts a health-check HTTP server that replies `OK`. |
| `TMP_DATA_DIR` | No | Fallback data folder if `data/` is read-only. |

`config.py` contains default admin and channel IDs. Always set your own, or orders and admin access go to the defaults.

**Finding the channel ID:** add the bot to the channel as an administrator, then forward a channel post to the bot from an admin account.

## Docker

```bash
docker build -t protain-seller .
docker run -d --name protain-seller --env-file .env \
  -v protain-data:/app/data protain-seller
```

- The volume keeps orders, prompt changes, catalog uploads and photos across container rebuilds.
- There is no `.dockerignore`, so `COPY . .` would bake a local `.env` into the image. Add `.env` to `.dockerignore` before building.
- The build runs `download_photos.py` to fetch missing product photos. Failures are ignored.

## Run one instance only

Two processes polling with the same token cause `409 Conflict`. Stop the old one first. On startup the bot discards pending updates, so messages sent while it was offline are not processed.

## Verify

1. Send `/ping` to the bot.
2. Open `/admin` → **API & Diagnostika** and test the keys.
3. Press **Kanal test** to confirm the channel receives messages.
