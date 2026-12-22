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

USER_AGENT = "ProtainSellerBot/1.2 (https://t.me/ProtainSeller_bot; Telegram Shop Catalog)"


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


def _search_openfoodfacts(query: str, ssl_ctx) -> str | None:
    if not query.strip():
        return None
    q = urllib.parse.urlencode(
        {
            "search_terms": query.strip(),
            "search_simple": 1,
            "action": "process",
            "json": 1,
            "page_size": 8,
            "sort_by": "unique_scans_n",
            "fields": "product_name,brands,image_front_url,image_url",
        }
    )
    data = _http_get_json(f"https://world.openfoodfacts.org/cgi/search.pl?{q}", ssl_ctx, timeout=14)
    if data:
        for prod in data.get("products") or []:
            img = _pick_image_from_product(prod)
            if img:
                return img
    return None


def _search_wikimedia_commons(query: str, ssl_ctx) -> str | None:
    if not query.strip():
        return None
    params = urllib.parse.urlencode(
        {
            "action": "query",
            "generator": "search",
            "gsrnamespace": 6,
            "gsrsearch": query.strip(),
            "gsrlimit": 5,
            "prop": "imageinfo",
            "iiprop": "url|mime",
            "iiurlwidth": 800,
            "format": "json",
        }
    )
    data = _http_get_json(f"https://commons.wikimedia.org/w/api.php?{params}", ssl_ctx, timeout=14)
    pages = (data or {}).get("query", {}).get("pages") or {}
    for page in pages.values():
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


def resolve_product_photo_url(barcode_field: str = "", brand: str = "", title: str = "") -> str | None:
    prefer_ipv4()
    ssl_ctx = build_ssl_context()

    # 1. Tekshirilgan EAN/UPC shtrix-kodlar bo'yicha aniq qidiruv
    barcodes = [b.strip() for b in str(barcode_field or "").split("|") if b.strip().isdigit()]
    for bc in barcodes:
        for base in ("https://world.openfoodfacts.org", "https://world.openproductsfacts.org"):
            url = f"{base}/api/v2/product/{urllib.parse.quote(bc)}.json?fields=image_front_url,image_url,image_front_small_url"
            data = _http_get_json(url, ssl_ctx, timeout=10)
            if data and data.get("status") == 1:
                img = _pick_image_from_product(data.get("product") or {})
                if img:
                    return img

    # 2. Brend + to'liq nom bo'yicha OpenFoodFacts qidiruvi
    clean_title = re.sub(r"[()%]+", " ", title or "").strip()
    full_query = " ".join(p for p in [brand.strip(), clean_title] if p).strip()
    img = _search_openfoodfacts(full_query, ssl_ctx)
    if img:
        return img

    # 3. Qisqaroq (brend + 2-3 so'z) OpenFoodFacts qidiruvi
    short_words = [w for w in clean_title.split() if len(w) >= 2][:3]
    short_query = " ".join(p for p in [brand.strip(), " ".join(short_words)] if p).strip()
    if short_query and short_query != full_query:
        img = _search_openfoodfacts(short_query, ssl_ctx)
        if img:
            return img

    # 4. Wikimedia Commons zaxira qidiruvi
    if short_query:
        img = _search_wikimedia_commons(short_query, ssl_ctx)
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
) -> Path | None:
    """Mahsulotning real rasmini internetdan yuklab, data/images/<SKU>.<ext> ga saqlaydi."""
    images_dir.mkdir(parents=True, exist_ok=True)
    stem = _safe_filename_stem(sku, record_id)

    urls_to_try: list[str] = []
    if existing_url and existing_url.startswith(("http://", "https://")):
        urls_to_try.append(existing_url)

    resolved = resolve_product_photo_url(barcode_field=barcode_field, brand=brand, title=title)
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
    """
    Katalogdagi barcha rasmsiz (yoki faqat URL yozilgan) mahsulotlarning real rasmlarini
    data/images/<SKU>.<ext> ga yuklab oladi va CSV ga lokal yo'lini yozib qo'yadi.
    """
    records = catalog.list_all_records_with_meta()
    images_dir = catalog.images_dir
    images_dir.mkdir(parents=True, exist_ok=True)

    total_checked = 0
    saved_count = 0

    for idx, rec in enumerate(records, start=1):
        sku = (rec.get("sku") or "").strip()
        photo_ref = (rec.get("photo_ref") or "").strip()

        # Agar lokal rasm fayli allaqachon mavjud bo'lsa -> CSV ga yo'lini yozib, o'tkazib yuboramiz
        existing_local = catalog.find_local_image_path(sku=sku, photo_ref=photo_ref)
        if existing_local is not None:
            rel_ref = catalog.to_stored_photo_ref(existing_local)
            if photo_ref != rel_ref:
                catalog.set_record_photo(rec["record_id"], rel_ref)
            if verbose:
                print(f"[{idx}/{len(records)}] MAVJUD: {sku or rec['record_id']} -> {rel_ref}")
            continue

        # Agar Telegram file_id kiritilgan bo'lsa -> tegmaymiz
        if photo_ref and not photo_ref.startswith(("http://", "https://")) and "/" not in photo_ref and "\\" not in photo_ref:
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
        )
        if saved_path is not None:
            rel_ref = catalog.to_stored_photo_ref(saved_path)
            catalog.set_record_photo(rec["record_id"], rel_ref)
            saved_count += 1
            logger.info("Lokal rasm saqlandi [%s]: %s -> %s", rec["record_id"], rec["title"], rel_ref)
            if verbose:
                print(f"[{idx}/{len(records)}] OK: {sku or rec['record_id']} -> {rel_ref} ({saved_path.stat().st_size} bayt)")
        else:
            logger.info("Rasm topilmadi [%s]: %s", rec["record_id"], rec["title"])
            if verbose:
                print(f"[{idx}/{len(records)}] TOPILMADI: {sku or rec['record_id']} ({rec['title']})")

        if pause_sec > 0:
            time.sleep(pause_sec)

    return saved_count, total_checked
