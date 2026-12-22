# Admin guide

## Commands

| Command | Who | Action |
|---|---|---|
| `/start` | Everyone | Resets the conversation and greets the customer |
| `/ping` | Everyone | Shows bot status |
| `/admin` | Admins | Opens the admin panel |
| `/cancel` | Admins | Cancels the current admin step |

## Admin panel

Button labels are in Uzbek.

| Button | Action |
|---|---|
| Prompt kiritish / almashtirish | Enter or replace the sales prompt (text, `.txt` or `.md`) |
| Promptni ko'rish | View the active prompt |
| Qo'shimcha qo'shish | Append rules to the prompt |
| Tushunganini ko'rish | View the AI's summary of the prompt |
| CSV / Excel yuklash | Upload a `.csv` or `.xlsx` catalog |
| CSV boshqarish | List or delete catalog files |
| Rasmlar qo'shish | Attach a photo to a product |
| Rasmlarni internetdan avto-topish | Search online for missing photos |
| API & Diagnostika | Test keys and channel, reset sessions |
| Zaxira (Backup) | Receive prompt, settings, catalogs and orders as files |
| Namuna CSV | Download a sample catalog |
| Mijoz rejimi (Yopish) | Close the panel and test as a customer |

## Updating the sales prompt

1. Press **Prompt kiritish** or **Promptni almashtirish**.
2. Send the text, in several messages if needed, then press **Tahlil qilish**. A file is analyzed immediately.
3. Read the summary of what the AI understood.
4. Press **Tasdiqlash va saqlash**. All customer conversations are reset.
