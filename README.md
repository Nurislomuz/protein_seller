# Telegram AI Shop Bot

A lightweight, universal Telegram sales bot built with Python and the Google Gemini API. The bot reads product catalogs from CSV or Excel files, chats with customers in a natural way, sends product photos, collects phone numbers and delivery locations, and forwards orders to an operator Telegram channel.

It does not use heavy frameworks or external databases. Because it runs on the Python standard library and `certifi`, it uses around 25-30 MB of RAM and works smoothly on free Docker hosting platforms.

---

## Main Features

- **Universal Product Catalog (CSV and Excel):** Upload one or more `.csv` or `.xlsx` files through Telegram. The bot automatically detects columns such as product name, brand, price, stock, barcode, and photo link. Items with `0` stock are hidden automatically.
- **Prompt-Based Admin Panel (`/admin`):** Control how the bot talks and sells by sending a single custom prompt (as text or a `.txt` / `.md` file). Before saving, the bot analyzes your prompt, lists what it understood point by point, and waits for your confirmation.
- **Automatic API Key Switching (Failover):** Supports multiple Gemini API keys (`GEMINI_API_KEY_1` to `GEMINI_API_KEY_6`, or up to 20 keys). If one key hits its free quota (`429`) or stops working (`403` / `503`), the bot switches automatically to the next working key so customers never notice an error.
- **Automatic Product Photos:** When the bot recommends a product, it sends a clean product photo automatically. If a photo link is missing in the CSV, the bot looks it up via the OpenFoodFacts / Wikimedia APIs (using barcode or product name), downloads it if needed, and caches the Telegram `file_id` for fast future reuse. Admins can also attach photos manually in `/admin`.
- **Phone Number and Location Collection:** At the end of an order, the bot shows a one-tap **Share Phone Number** button (`request_contact`) and then a one-tap **Share Location** button (`request_location`) so the customer can send their exact GPS pin or type their address.
- **Clean Order Forwarding with Map Pin:** Once an order is complete, the bot saves it to `leads.csv`, posts a short 4-6 line order summary (with a Google Maps link) to the operator channel, and sends the Telegram map pin (`sendLocation`) directly to the channel for easy delivery.
- **GitHub-Safe Configuration:** No API keys or bot tokens are stored in the code. All secrets come from environment variables, and `.gitignore` protects `.env` and `data/leads.csv`.

---

## How the Bot Works

1. **Setup:** The admin uploads a `.csv` or `.xlsx` catalog and sets a custom sales prompt via `/admin` (a default catalog and prompt are also pre-loaded in `data/`).
2. **Customer Message:** A customer starts the bot with `/start` and writes what they are looking for.
3. **Catalog Search:** The bot sends the message and catalog overview to Gemini. Gemini calls `search_catalog` to find matching in-stock products from the CSV files. The bot only recommends real items from the catalog.
4. **Product Photo and Reply:** The bot picks the best matching product, sends its clean photo via `send_product_photo` (with an automatic fallback if the model skips the photo tool), and writes a short, human-like message.
5. **Phone Number Step:** When the customer decides to buy, the bot asks for their phone number and displays a one-tap contact button (`request_contact`).
6. **Location Step:** After receiving the phone number, the bot asks for the delivery location and shows a one-tap Telegram location button (`request_location`). The customer can either share their GPS pin or type their address as text.
7. **Forwarding to Operators:** The bot saves the order to `leads.csv`, posts a clean summary to the operator channel, and sends the GPS map pin right below it:

```text
Yangi buyurtma
Mijoz: Customer Name (@username)
Tel: +998901234567
Tovar: Product Name (Specs) — 430 000 so'm
Lokatsiya: https://maps.google.com/?q=41.311081,69.240562
```

---

## Project Structure

```text
.
├── bot.py                # Main Telegram polling loop, admin panel, contact & location handlers
├── gemini_agent.py       # Gemini REST API client, tool calling, auto-photo fallback & multi-key failover
├── csv_catalog.py        # Universal CSV and XLSX parser, search engine, and lead storage
├── photo_resolver.py     # Automatic product photo lookup & local saver (OpenFoodFacts & Wikimedia)
├── download_photos.py    # Downloads real product photos into data/images/<SKU>.jpg and updates CSV
├── store_profile.py      # Saves and loads the custom prompt and store settings
├── tg_api.py             # Lightweight Telegram Bot API client (sendMessage, sendPhoto, sendLocation)
├── config.py             # Environment variable loader and multi-key collector
├── text_utils.py         # Text normalization, Cyrillic/Latin support, and phone formatting
├── data/
│   ├── csv/              # Pre-loaded CSV catalog files
│   ├── images/           # Local product photos named by SKU (e.g. WP-ON-CHOC-227.jpg)
│   ├── custom_prompt.txt # Default sales prompt
│   └── store_config.json # Default store metadata
├── Dockerfile            # Ready-to-use Docker container configuration
├── requirements.txt      # Minimal dependency list (certifi only)
├── .env.example          # Example environment variables template
└── .gitignore            # Keeps .env and leads.csv out of GitHub
```

---

## Environment Variables

Add these variables in your hosting platform (such as Tranger Cloud) or in a local `.env` file:

| Variable | Required | Description |
| :--- | :--- | :--- |
| `TELEGRAM_TOKEN` | Yes | Bot token from `@BotFather` |
| `GEMINI_API_KEY_1` .. `GEMINI_API_KEY_6` | Yes | Up to 6 (or 20) Google AI Studio API keys for automatic failover |
| `GEMINI_API_KEYS` | Optional | Alternative way to provide multiple keys in one comma-separated line |
| `ADMIN_IDS` | Recommended | Admin Telegram user ID (comma-separated for multiple admins) |
| `OPERATOR_CHANNEL_ID` | Recommended | Target Telegram channel ID for orders (starts with `-100...`) |
| `GEMINI_MODEL` | Optional | Fixed Gemini model (default: `gemini-3.5-flash-lite`; no fallback to other models) |

---

## Running Locally

1. Clone the repository:
   ```bash
   git clone https://github.com/your-username/your-repo-name.git
   cd your-repo-name
   ```

2. Create a virtual environment and install dependencies:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

3. Copy the example file to `.env` and fill in your real token and API keys:
   ```bash
   cp .env.example .env
   ```

4. Download real product photos into `data/images/` (runs automatically in Docker too):
   ```bash
   python download_photos.py
   ```

5. Run the bot:
   ```bash
   python bot.py
   ```

---

## Deploying with Docker (Tranger Cloud or Any VPS)

This repository includes a `Dockerfile` at the root directory.

1. Zip the project files (without `.env`) or upload the repository to your Docker host.
2. Add `TELEGRAM_TOKEN`, `GEMINI_API_KEY_1`..`GEMINI_API_KEY_6`, `ADMIN_IDS`, and `OPERATOR_CHANNEL_ID` in the **Environment Variables** section.
3. Add the bot as an **Administrator** (with permission to post messages) in your operator channel.
4. Deploy the app. The container starts with `python -u bot.py` and switches automatically to `/tmp` if the container filesystem is read-only.

---

## Bot Commands

The Telegram bot menu includes only 3 commands:

- `/start` — Starts a new chat and introduces the store products.
- `/ping` — Shows bot health, RAM usage, loaded CSV count, photo count, active API key slot, and active Gemini model.
- `/admin` — Opens the admin panel (admins only):
  - Set, view, or update the custom AI prompt (with point-by-point review)
  - Upload or delete `.csv` / `.xlsx` product catalogs
  - Auto-fetch product photos from the internet or attach photos manually
  - Test all Gemini API keys at once and test the operator channel
  - Download a backup of your prompt, config, catalog, and leads
