# Known issues

Found by reading the code and the README screenshots. The bot was not run.

## High priority

**Order can differ from what the customer agreed to.** In screenshot 4 the chat offered Impact Whey + creatine (740,000 so'm), but the order lists ISO 100 + creatine (1,600,000 so'm). `save_and_forward_lead` accepts whatever record IDs the model passes, without checking them. The likely cause is a wrong ID from the model. Possible fix: keep a server-side cart, show it to the customer for confirmation, and build the order only from that cart.

**Orders are delayed or lost without a location.** After the phone number, the order waits in memory until the customer sends a location or any text. It is not written to `leads.csv` or posted before that, and a restart or `/start` drops it.

**Contact button keeps one product.** Sharing a phone with the button records only the last shown product.

## Medium priority

- "Most expensive creatine" was answered with the 310,000 so'm product, although the catalog has one at 340,000. The bundled prompt favors a default product.
- The photo in screenshot 2 shows a 270 g creatine, while the order says 300 g.
- The bundled prompt says to state prices only when asked, but the bot volunteered them.
- The channel message lists at most two products.
- The bundled prompt tells the bot to deny being a bot or AI. This misleads customers and should be changed.

## Privacy and security

- Orders contain names, phone numbers and locations. Restrict access to the channel, `leads.csv` and backups.
- Customer messages are sent to Google's Gemini API. Tell customers how their data is used.
- `/ping` is public and reveals configuration details, including the last 4 characters of the active API key.
- Admin and channel IDs are hard-coded as defaults in `config.py`.
