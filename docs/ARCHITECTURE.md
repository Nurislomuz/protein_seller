# Architecture

## Modules

| File | Responsibility |
|---|---|
| `bot.py` | Polling, per-user queues, admin panel, contact and location handling, channel posts |
| `gemini_agent.py` | Prompt assembly, tool calling, sessions, API key failover |
| `csv_catalog.py` | Catalog loading, search, XLSX conversion, `leads.csv` |
| `photo_resolver.py` | Finding and downloading product photos |
| `download_photos.py` | Bulk photo download |
| `store_profile.py` | Saved store settings and prompt |
| `tg_api.py` | Minimal Telegram Bot API client |
| `text_utils.py` | Text, price and phone normalization |
| `config.py` | Environment configuration |

## Order flow

```mermaid
sequenceDiagram
    participant U as Customer
    participant B as Bot
    participant G as Gemini
    participant O as Operator channel
    U->>B: Asks for a product
    B->>G: History + prompt + tools
    G->>B: search_catalog, send_product_photo
    B->>U: Photo and short reply
    U->>B: Phone number
    B->>G: Message
    G->>B: save_and_forward_lead
    B->>U: Asks for location
    U->>B: Location or address
    B->>O: Order details and map pin
    B->>U: Confirmation
```

## AI tools

| Tool | Purpose |
|---|---|
| `get_catalog_overview` | Describe loaded files and columns |
| `search_catalog` | Find products |
| `send_product_photo` | Send one product photo |
| `request_phone_button` | Show the share-contact button |
| `request_location_button` | Show the share-location button |
| `save_and_forward_lead` | Record the order |

## Behavior

- Updates from one user are processed in order. Up to 6 users are handled in parallel.
- Sessions live in memory: the last 16 history entries are kept and 12 are sent to the model.
- Keys that hit limits or server errors are paused, and invalid keys are disabled.
- If posting to the channel fails, the order is sent to the admins.
