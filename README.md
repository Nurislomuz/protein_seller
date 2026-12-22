# Protain Seller

A Telegram sales bot for a sports-nutrition shop in Tashkent. It chats with customers in Uzbek, recommends products from a CSV catalog, sends product photos, collects a phone number and location, and posts the order to a private operator channel. A call-center specialist then contacts the customer. Bot link: https://t.me/ProtainSeller_bot

Built with plain Python 3.11, the Telegram Bot API (long polling) and Google Gemini function calling. The only third-party package is `certifi`.

## How it works

```mermaid
flowchart LR
    A[Customer] --> B[Telegram bot]
    B <--> C[Gemini agent]
    C <--> D[(CSV catalog)]
    C --> E[Phone + location]
    E --> F[(leads.csv)]
    E --> G[Operator channel]
    G --> H[Call center]
```

## Walkthrough

Phone number, username and location are blurred in these screenshots.

| 1. Recommendation | 2. Upsell and total |
|---|---|
| <img src="docs/images/01-recommendation.png" width="360" alt="Bot sends a whey protein photo and price"> | <img src="docs/images/02-upsell.png" width="360" alt="Bot adds creatine and states the total"> |
| **3. Checkout** | **4. Operator channel** |
| <img src="docs/images/03-checkout.png" width="360" alt="Customer shares phone and location"> | <img src="docs/images/04-operator-channel.png" width="360" alt="New order posted to the operator channel"> |

> **Note:** screenshot 4 shows a real defect. The customer agreed to Impact Whey (430,000 so'm), but the order lists ISO 100 (1,290,000 so'm). See [Known issues](docs/KNOWN_ISSUES.md).

## Features

- Natural-language product search with price filters and sorting
- Product photos, resolved from local files, Telegram `file_id`s, URLs or public image databases
- Lead capture: phone, then location or typed address
- Telegram admin panel for the prompt, catalog, photos, diagnostics and backups
- Rotation across several Gemini API keys on rate limits and server errors

## Quick start

```bash
git clone https://github.com/Nurislomuz/protein_seller.git
cd protein_seller
pip install -r requirements.txt
printf 'TELEGRAM_TOKEN=...\nGEMINI_API_KEY_1=...\nADMIN_IDS=...\nOPERATOR_CHANNEL_ID=...\n' > .env
python bot.py
```

## Documentation

| Document | Contents |
|---|---|
| [Setup and deployment](docs/SETUP.md) | Environment variables, Docker, persistence |
| [Admin guide](docs/ADMIN_GUIDE.md) | Commands and admin panel |
| [Catalog format](docs/CATALOG.md) | CSV columns, search, photos |
| [Architecture](docs/ARCHITECTURE.md) | Modules, message flow, AI tools |
| [Known issues](docs/KNOWN_ISSUES.md) | Defects, limitations, privacy |
