# Protain Seller

A Telegram sales bot for a sports-nutrition shop in Tashkent. It advises customers in Uzbek, keeps a cart, takes the order and lets staff track it.

**Bot:** [@ProtainSeller_bot](https://t.me/ProtainSeller_bot)  
**Stack:** Python 3.11 · Google Gemini function calling · Telegram Bot API · Docker

```mermaid
flowchart LR
    A[Customer] --> B[Bot]
    B <--> C[Gemini]
    C <--> D[(CSV catalog)]
    B <--> E[(Cart)]
    E --> F[Order]
    F --> G[Operator channel]
    G -- status --> A
```

## How it works

The screenshots come from one real test order. The customer's name, phone number and address are blurred.

### 1. Consultation and recommendation

<img src="docs/images/01-recommendation.png" width="320" alt="Recommendation from height and weight">

`/start` opens a new conversation and asks for height, weight and goal. Here the customer sends 172 cm and 59 kg and asks for protein.

Gemini follows the sales prompt, which includes body-mass rules, and calls `search_catalog` to find a product in the CSV catalog. It then calls `send_product_photo` and replies with a short recommendation and the price.

### 2. Cart and upsell

<img src="docs/images/02-cart.png" width="320" alt="Cart and creatine offer">

When the customer agrees, the model calls `add_to_cart`. The bot builds the cart card itself, using names and prices from the catalog, so the model does not calculate the total.

The bot then offers a matching product, here creatine. `/savat` shows the cart at any time.

### 3. Checkout

<img src="docs/images/03-checkout.png" width="320" alt="Cart total and phone request">

After the second item the total is 1,050,000 + 310,000 = **1,360,000 so'm**. The customer declines the shaker with "shuni o'zi yetadi" ("that is enough").

From this point, program code leads the checkout. It asks for a phone number (typed or shared as a contact), then a location or written address. Returning customers can reuse their saved details.

### 4. Confirmation and notifications

<img src="docs/images/04-confirmation.png" width="320" alt="Order number and status notification">

The order is created from the stored cart and gets a number, here `#PS-1002`. The customer sees the number and total, and the cart is emptied.

Each status change sends the customer a message. `/orders` lists their recent orders.

### 5. Operator channel

<img src="docs/images/05-operator-channel.png" width="320" alt="Order card with status buttons">

The channel receives an order card with the customer details, items, total and a map link, followed by a location pin when one was shared. The items and total match the customer's cart.

Admins move the order through **accepted → preparing → on the way → delivered**, or cancel it. The card records who changed it and when.

## Admin panel

`/admin` is limited to the IDs in `ADMIN_IDS`. It can:

- edit the sales prompt
- upload CSV or Excel catalogs and product photos
- view orders
- test API keys and the channel
- download a backup

## Data and reliability

| File | Contents |
|---|---|
| `data/carts.json` | Current carts |
| `data/orders.json` | Orders and status history |
| `data/customers.json` | Saved contact details |
| `data/leads.csv` | Order list for spreadsheets |

If one Gemini key or model reaches its limit, the bot tries another. If the channel is unreachable, the order goes to the admins.

## Quick start

```bash
git clone https://github.com/Nurislomuz/protein_seller.git
cd protein_seller
pip install -r requirements.txt
cp .env.example .env   # add your token, API keys, admin and channel IDs
python bot.py
```

## Known limitations

- `/start` does not empty the cart.
- Stock quantity is not checked.
- A checkout in progress is lost on restart.
