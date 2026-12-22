# Catalog format

The bundled catalog is `data/csv/protain_store_catalog.csv`. Upload others from the admin panel.

## Columns

Columns are detected by name, so Uzbek, English and Russian headers work.

| Bundled column | Meaning |
|---|---|
| `sku` | Product code, also used as the photo file name |
| `nomi` | Product name |
| `brend` | Brand |
| `kategoriya`, `maqsad` | Category and training goal |
| `tam`, `vazn`, `porsiya_soni` | Flavor, weight, servings |
| `narxi` | Price in so'm |
| `qoldiq` | Stock quantity |
| `barcode` | One or more barcodes separated by `\|` |
| `rasm_url` | Photo URL, local path or Telegram `file_id` |
| `tavsif` | Description |
| `kalit_sozlar` | Search keywords, including common misspellings |

Comma, semicolon, tab and pipe delimiters are supported.

## Search

The AI can search by text, column filters and price range, then sort the results. Out-of-stock products are skipped. Records are identified as `<file name>:<row number>`, so reordering rows changes their IDs.

## Photos

The bot tries, in order:

1. A Telegram `file_id` cached in memory
2. A local file in `data/images/`
3. A `file_id` stored in the catalog
4. A download from the catalog URL, Open Food Facts, Open Products Facts or Wikimedia Commons

Automatically found photos may show a different size or variant. Check them and upload your own where needed.
