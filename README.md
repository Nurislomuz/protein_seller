# Protain Seller

A Telegram sales bot for a sports-nutrition shop in Tashkent. It chats in Uzbek, recommends products, keeps a cart and delivers numbered orders to an operator channel.

**Try it:** [@ProtainSeller_bot](https://t.me/ProtainSeller_bot)

**Stack:** Python 3.11 · Google Gemini function calling · Telegram Bot API · Docker

## How it works, with proof

Real screenshots from one test order. Phone numbers, username and locations are blurred.

<table>
<tr>
<td width="300"><img src="docs/images/01-recommendation.png" width="280" alt="Product recommendation"></td>
<td><h3>1. Personal recommendation</h3>The customer gives height and weight (172 cm, 59 kg). The bot replies with a whey protein, its photo and price.</td>
</tr>
<tr>
<td><img src="docs/images/02-cart.png" width="280" alt="Cart and upsell"></td>
<td><h3>2. Cart and upsell</h3>The product is added only after the customer agrees. The bot shows the cart and offers creatine.</td>
</tr>
<tr>
<td><img src="docs/images/03-checkout.png" width="280" alt="Checkout"></td>
<td><h3>3. Checkout</h3>Total: 1,050,000 + 310,000 = 1,360,000 so'm. The customer declines a shaker, and the bot asks for a phone number and location.</td>
</tr>
<tr>
<td><img src="docs/images/04-confirmation.png" width="280" alt="Confirmation and status"></td>
<td><h3>4. Order number and status</h3>The customer gets order <code>#PS-1002</code> and a notification when it is accepted.</td>
</tr>
<tr>
<td><img src="docs/images/05-operator-channel.png" width="280" alt="Operator channel"></td>
<td><h3>5. Operator channel</h3>Order <code>#PS-1002</code> has the same two items and total as the cart. Admins update its status with buttons.</td>
</tr>
</table>

## Also included

- `/savat` shows the cart, `/orders` shows order history
- `/admin` manages the sales prompt, catalog, photos and orders
- Saved contact details for repeat orders
- Failover across several Gemini API keys and models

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
