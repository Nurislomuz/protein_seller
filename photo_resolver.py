from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from tg_api import build_ssl_context, prefer_ipv4

logger = logging.getLogger(__name__)

USER_AGENT = "ProtainSellerBot/1.3 (https://t.me/ProtainSeller_bot; Telegram Shop Catalog)"

# Mahsulot toifasi bo'yicha qat'iy tekshiruv (kreatin o'rniga whey, izolyat o'rniga geyner tushib qolmasligi uchun!)
CATEGORY_RULES: list[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = [
    # (title_triggers, required_any_in_candidate, forbidden_in_candidate)
    (("creatine", "kreatin"), ("creatine", "kreatin"), ("whey", "gainer", "serious mass", "bcaa", "casein", "amino", "omega", "vitamin")),
    (("gainer", "geyner", "serious mass", "mutant mass"), ("mass", "gainer", "geyner"), ("creatine", "bcaa", "casein", "omega", "vitamin", "isolate", "zero")),
    (("casein", "kazein"), ("casein", "kazein"), ("whey", "gainer", "creatine", "bcaa", "mass")),
    (("isolate", "izolyat", "iso 100", "iso whey"), ("iso", "isolate", "izolyat", "zero"), ("gainer", "mass", "creatine", "casein", "bcaa")),
    (("bcaa", "xtend"), ("bcaa", "xtend"), ("whey", "gainer", "mass", "creatine", "casein", "omega")),
    (("amino energy",), ("amino", "energy"), ("whey", "gainer", "mass", "creatine", "casein")),
    (("pre-workout", "preworkout", "c4"), ("c4", "pre-workout", "preworkout", "pre workout"), ("whey", "gainer", "mass", "creatine", "casein")),
    (("opti-men", "multivitamin", "vitamin"), ("opti-men", "optimen", "vitamin", "multi"), ("whey", "gainer", "mass", "creatine", "bcaa")),
    (("omega-3", "omega 3", "fish oil"), ("omega", "fish oil"), ("whey", "gainer", "mass", "creatine", "bcaa")),
    (("sheyker", "shaker", "blenderbottle"), ("shaker", "sheyker", "bottle"), ("powder", "gainer", "creatine", "capsule", "tablet")),
    (("whey", "protein", "protain"), ("whey", "protein"), ("gainer", "serious mass", "mutant mass", "creatine", "bcaa", "omega", "vitamin", "bar", "cookie", "drink", "ready to drink")),
]

# Qadoq og'irligi mosligini tekshirish (masalan 908g so'ralganda 450g qopchani rad etish)
WRONG_SMALL_PACK_HINTS = ("450 g", "450g", "454 g", "454g", "1 lb", "1lb", "sachet", "single", "sample", "bar", "bars")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (s or "").lower())).strip()


def _matches_product(candidate_name: str, candidate_brands: str, candidate_qty: str, brand: str, title: str, expected_weight: str = "") -> bool:
    """Topilgan rasm mahsuloti haqiqatan ham so'ralgan mahsulotga mos kelishini qat'iy tekshiradi."""
    cand_blob = _norm(f"{candidate_brands} {candidate_name} {candidate_qty}")
    if not cand_blob:
        return False

    title_low = (title or "").lower()
    brand_low = (brand or "").lower()

    # 1. Toifa qoidasi (kreatin != whey, geyner != izolyat va h.k.)
    for triggers, req_any, forbidden in CATEGORY_RULES:
        if any(t in title_low for t in triggers):
            if not any(r in cand_blob for r in req_any):
                return False
            if any(f in cand_blob for f in forbidden):
                return False
            break

    # 2. Brend mosligi (kamida 1 ta asosiy brend so'zi bo'lsin, masalan optimum/myprotein/mutant/dymatize/biotech/rule/muscletech/cellucor/now)
    brand_tokens = [w for w in _norm(brand_low).split() if len(w) >= 3 and w not in {"nutrition", "foods", "usa"}]
    if brand_tokens:
        # Scivation XTEND / Cellucor C4 / BlenderBottle hollari uchun title'dan ham brend-markerni olamiz
        extra_markers = []
        if "xtend" in title_low:
            extra_markers.append("xtend")
        if "c4" in title_low:
            extra_markers.append("c4")
        if "gold standard" in title_low:
            extra_markers.append("gold")
        if "serious mass" in title_low:
            extra_markers.append("serious")
        if "iso 100" in title_low or "iso100" in title_low:
            extra_markers.append("iso")
        if "rule" in brand_low:
            extra_markers.extend(["r1", "rule"])
        if "biotech" in brand_low:
            extra_markers.append("biotech")
        if "now" in brand_low:
            extra_markers.append("now")
        if not any(tok in cand_blob for tok in brand_tokens + extra_markers):
            return False

    # 3. Agar bizda 908 g / 1 kg / 2.27 kg bo'lsa, 450g (1 lb) yoki batonchik/sachet rasmini qabul qilmaymiz
    w_low = (expected_weight or "").lower()
    if any(big in w_low for big in ("908", "920", "1 kg", "1.82", "2.", "5.")):
        cand_raw_low = f"{candidate_name} {candidate_qty}".lower()
        if any(bad in cand_raw_low for bad in WRONG_SMALL_PACK_HINTS):
            return False

    return True


def _http_get_json(url: str, ssl_ctx, timeout: int = 12) -> dict[str, Any] | None:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        logger.debug("JSON fetch failed (%s): %s", url, exc)
        return None


def download_image_bytes(url: str, max_bytes: int = 8 * 1024 * 1024, timeout: int = 20) -> tuple[bytes, str] | None:
    prefer_ipv4()
    ssl_ctx = build_ssl_context()
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            data = resp.read(max_bytes + 1)
            if not data or len(data) < 512 or len(data) > max_bytes:
                return None
            is_magic = (
                data.startswith(b"\xff\xd8\xff")
                or data.startswith(b"\x89PNG\r\n\x1a\n")
                or (data.startswith(b"RIFF") and b"WEBP" in data[:16])
                or data.startswith(b"GIF8")
            )
            if not is_magic and not ctype.startswith("image/"):
                return None
            if data.startswith(b"\x89PNG"):
                ext = "png"
            elif b"WEBP" in data[:16]:
                ext = "webp"
            else:
                ext = "jpg"
            return data, ext
    except Exception as exc:
        logger.debug("Image download failed (%s): %s", url, exc)
        return None


def _pick_image_from_product(product: dict[str, Any]) -> str | None:
    for key in ("image_front_url", "image_url", "image_front_small_url", "image_small_url"):
        val = str(product.get(key) or "").strip()
        if val.startswith(("http://", "https://")):
            return val
    return None


def _search_openfoodfacts(query: str, brand: str, title: str, weight: str, ssl_ctx) -> str | None:
    if not query.strip():
        return None
    q = urllib.parse.urlencode(
        {
            "search_terms": query.strip(),
            "search_simple": 1,
            "action": "process",
            "json": 1,
            "page_size": 12,
            "fields": "product_name,brands,quantity,image_front_url,image_url",
        }
    )
    data = _http_get_json(f"https://world.openfoodfacts.org/cgi/search.pl?{q}", ssl_ctx, timeout=14)
    if data:
        for prod in data.get("products") or []:
            img = _pick_image_from_product(prod)
            if not img:
                continue
            pname = str(prod.get("product_name") or "")
            pbrands = str(prod.get("brands") or "")
            pqty = str(prod.get("quantity") or "")
            if _matches_product(pname, pbrands, pqty, brand, title, expected_weight=weight):
                return img
    return None


def _search_wikimedia_commons(query: str, brand: str, title: str, weight: str, ssl_ctx) -> str | None:
    if not query.strip():
        return None
    params = urllib.parse.urlencode(
        {
            "action": "query",
            "generator": "search",
            "gsrnamespace": 6,
            "gsrsearch": query.strip(),
            "gsrlimit": 6,
            "prop": "imageinfo",
            "iiprop": "url|mime",
            "iiurlwidth": 800,
            "format": "json",
        }
    )
    data = _http_get_json(f"https://commons.wikimedia.org/w/api.php?{params}", ssl_ctx, timeout=14)
    pages = (data or {}).get("query", {}).get("pages") or {}
    for page in pages.values():
        file_title = str(page.get("title") or "")
        if not _matches_product(file_title, "", "", brand, title, expected_weight=weight):
            continue
        infos = page.get("imageinfo") or []
        if not infos:
            continue
        info = infos[0]
        mime = str(info.get("mime") or "").lower()
        if mime not in {"image/jpeg", "image/png", "image/webp"}:
            continue
        url = str(info.get("thumburl") or info.get("url") or "").strip()
        if url.startswith("https://"):
            return url
    return None


def resolve_product_photo_url(barcode_field: str = "", brand: str = "", title: str = "", weight: str = "") -> str | None:
    prefer_ipv4()
    ssl_ctx = build_ssl_context()

    # 1. Tekshirilgan EAN/UPC shtrix-kodlar (nom va toifasi mos kelishini tekshirib!)
    barcodes = [b.strip() for b in str(barcode_field or "").split("|") if b.strip().isdigit()]
    for bc in barcodes:
        for base in ("https://world.openfoodfacts.org", "https://world.openproductsfacts.org"):
            url = (
                f"{base}/api/v2/product/{urllib.parse.quote(bc)}.json"
                "?fields=product_name,brands,quantity,image_front_url,image_url,image_front_small_url"
            )
            data = _http_get_json(url, ssl_ctx, timeout=10)
            if data and data.get("status") == 1:
                prod = data.get("product") or {}
                img = _pick_image_from_product(prod)
                if img:
                    pname = str(prod.get("product_name") or "")
                    pbrands = str(prod.get("brands") or "")
                    pqty = str(prod.get("quantity") or "")
                    if not pname or _matches_product(pname, pbrands, pqty, brand, title, expected_weight=weight):
                        return img

    # 2. Brend + to'liq nom bo'yicha tekshirilgan OpenFoodFacts qidiruvi
    clean_title = re.sub(r"[()%]+", " ", title or "").strip()
    full_query = " ".join(p for p in [brand.strip(), clean_title] if p).strip()
    img = _search_openfoodfacts(full_query, brand, title, weight, ssl_ctx)
    if img:
        return img

    # 3. Qisqaroq (brend + 2-3 so'z) OpenFoodFacts qidiruvi
    short_words = [w for w in clean_title.split() if len(w) >= 2][:3]
    short_query = " ".join(p for p in [brand.strip(), " ".join(short_words)] if p).strip()
    if short_query and short_query != full_query:
        img = _search_openfoodfacts(short_query, brand, title, weight, ssl_ctx)
        if img:
            return img

    # 4. Wikimedia Commons tekshirilgan zaxira qidiruvi
    if short_query:
        img = _search_wikimedia_commons(short_query, brand, title, weight, ssl_ctx)
        if img:
            return img

    return None


def _safe_filename_stem(sku: str, record_id: str) -> str:
    raw = (sku or record_id or "item").strip()
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw).strip("_")
    return cleaned or "item"


def download_and_save_local_photo(
    images_dir: Path,
    sku: str,
    record_id: str,
    existing_url: str = "",
    barcode_field: str = "",
    brand: str = "",
    title: str = "",
    weight: str = "",
) -> Path | None:
    """Mahsulotning tekshirilgan real rasmini internetdan yuklab, data/images/<SKU>.<ext> ga saqlaydi."""
    images_dir.mkdir(parents=True, exist_ok=True)
    stem = _safe_filename_stem(sku, record_id)

    urls_to_try: list[str] = []
    if existing_url and existing_url.startswith(("http://", "https://")):
        urls_to_try.append(existing_url)

    resolved = resolve_product_photo_url(barcode_field=barcode_field, brand=brand, title=title, weight=weight)
    if resolved and resolved not in urls_to_try:
        urls_to_try.append(resolved)

    for url in urls_to_try:
        dl = download_image_bytes(url)
        if dl:
            img_bytes, ext = dl
            target = images_dir / f"{stem}.{ext}"
            target.write_bytes(img_bytes)
            return target
    return None


def resolve_missing_catalog_photos(catalog, pause_sec: float = 0.35, verbose: bool = False) -> tuple[int, int]:
    records = catalog.list_all_records_with_meta()
    images_dir = catalog.images_dir
    images_dir.mkdir(parents=True, exist_ok=True)

    total_checked = 0
    saved_count = 0

    for idx, rec in enumerate(records, start=1):
        sku = (rec.get("sku") or "").strip()
        photo_ref = (rec.get("photo_ref") or "").strip()

        existing_local = catalog.find_local_image_path(sku=sku, photo_ref=photo_ref)
        if existing_local is not None:
            rel_ref = catalog.to_stored_photo_ref(existing_local)
            if photo_ref != rel_ref:
                catalog.set_record_photo(rec["record_id"], rel_ref)
            if verbose:
                print(f"[{idx}/{len(records)}] MAVJUD: {sku or rec['record_id']} -> {rel_ref}")
            continue

        if photo_ref and not photo_ref.startswith(("http://", "https://")) and "/" not in photo_ref and chr(92) not in photo_ref:
            continue

        total_checked += 1
        saved_path = download_and_save_local_photo(
            images_dir=images_dir,
            sku=sku,
            record_id=rec["record_id"],
            existing_url=photo_ref if photo_ref.startswith(("http://", "https://")) else "",
            barcode_field=rec.get("barcode") or "",
            brand=rec.get("brand") or "",
            title=rec.get("title") or "",
            weight=rec.get("weight") or "",
        )
        if saved_path is not None:
            rel_ref = catalog.to_stored_photo_ref(saved_path)
            catalog.set_record_photo(rec["record_id"], rel_ref)
            saved_count += 1
            logger.info("Lokal rasm saqlandi [%s]: %s -> %s", rec["record_id"], rec["title"], rel_ref)
            if verbose:
                print(f"[{idx}/{len(records)}] OK: {sku or rec['record_id']} -> {rel_ref} ({saved_path.stat().st_size} bayt)")
        else:
            logger.info("Mos rasm topilmadi [%s]: %s", rec["record_id"], rec["title"])
            if verbose:
                print(f"[{idx}/{len(records)}] TOPILMADI: {sku or rec['record_id']} ({rec['title']})")

        if pause_sec > 0:
            time.sleep(pause_sec)

    return saved_count, total_checked
