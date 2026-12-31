from __future__ import annotations

import collections
import concurrent.futures
import html
import http.server
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any

from config import (
    EXPECTED_BOT_ID,
    EXPECTED_BOT_USERNAME,
    Settings,
    get_ram_mb,
    load_settings,
)
from csv_catalog import UniversalCSVCatalog
from order_store import (
    OrderStore,
    build_channel_order_keyboard,
    format_channel_order_message,
    format_customer_orders_list,
    format_customer_status_notice,
    status_label,
)
from gemini_agent import UniversalGeminiSalesAgent, format_prompt_analysis_message
from photo_resolver import (
    download_and_save_local_photo,
    download_image_bytes,
    resolve_missing_catalog_photos,
)
from store_profile import StoreProfile, StoreProfileManager
from text_utils import clean_phone_number, decode_text_bytes, split_telegram_text
from tg_api import TelegramAPIError, TelegramClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("shopbot")

CANCEL_TEXT = "Bekor qilish"
ANALYZE_PROMPT_TEXT = "Tahlil qilish"
FINISH_CSV_TEXT = "CSV yuklashni yakunlash"
TYPE_ADDRESS_TEXT = "✍️ Manzilni yozib yuborish"
CHECKOUT_CANCEL_TEXT = "❌ Bekor qilish"

REMOVE_KB = {"remove_keyboard": True}
PHONE_KB = {
    "keyboard": [[{"text": "📞 Raqamni yuborish", "request_contact": True}]],
    "resize_keyboard": True,
    "one_time_keyboard": True,
}
LOCATION_KB = {
    "keyboard": [[{"text": "📍 Lokatsiya yuborish", "request_location": True}]],
    "resize_keyboard": True,
    "one_time_keyboard": True,
}

YES_WORDS = {
    "ha", "xa", "haa", "xaa", "tasdiqlayman", "tasdiqlash", "tasdiqla",
    "bo'ldi", "boldi", "mayli", "xo'p", "xop", "ok", "okay", "yes",
    "да", "подтверждаю", "ок", "хорошо", "+", "to'g'ri", "togri", "shu",
}
NO_OR_NEW_WORDS = {
    "yo'q", "yoq", "yangi", "boshqa", "qayta", "o'zgartirish", "ozgartirish",
    "almashtirish", "no", "нет", "другой", "изменить",
}
CANCEL_WORDS = {
    "bekor", "bekor qilish", "otmena", "отмена", "cancel", "/cancel",
    CHECKOUT_CANCEL_TEXT.lower(), CANCEL_TEXT.lower(),
}


CHECKOUT_TRIGGER_PHRASES = (
    "shuni o'zi yetadi", "shu o'zi yetadi", "shuning o'zi yetadi",
    "shu yetadi", "shular yetadi", "shularni o'zi yetadi", "shu yetarli",
    "yetadi", "yetarli", "bo'ldi shu", "boldi shu", "bo'ldi yetadi", "boldi yetadi",
    "hammasi shu", "boshqa kerak emas", "boshqa hech narsa", "kerak emas boshqa",
    "yo'q yetadi", "yoq yetadi", "yo'q yetarli", "yoq yetarli",
    "yo'q bo'ldi", "yoq boldi", "yo'q shuni o'zi", "yoq shuni ozi",
    "buyurtma", "rasmiylashtir", "zakaz", "sotib olaman", "jo'nating", "jonating",
    "yetkazib bering", "olib keling", "dostavka qiling",
    "хватит", "достаточно", "оформить", "оформляй", "заказать", "заказ", "больше ничего", "это всё", "это все",
)

PRODUCT_HINT_WORDS = (
    "whey", "protain", "protein", "geyner", "gainer", "kreatin", "creatine",
    "izolyat", "isolate", "kazein", "casein", "bcaa", "amino", "omega",
    "vitamin", "sheyker", "shaker", "c4", "pre-workout", "preworkout", "mutant",
    "optimum", "dymatize", "myprotein", "biotech", "rule", "xtend", "muscletech",
)


def _norm_uz(text: str) -> str:
    s = (text or "").strip().lower()
    s = s.replace("’", "'").replace("`", "'").replace("ʻ", "'").replace("‘", "'")
    s = " ".join(s.split()).strip(".,! ")
    return s


def _match_intent(text: str, words: set[str]) -> bool:
    clean = _norm_uz(text).strip("? ")
    if not clean:
        return False
    if clean in words:
        return True
    first = clean.split()[0]
    return first in words


def _is_checkout_trigger_phrase(text: str) -> bool:
    """Savat bo'sh bo'lmaganda mijoz 'shuni o'zi yetadi / yetarli / buyurtma' desa darhol checkout boshlash."""
    raw = (text or "").strip()
    if not raw or "?" in raw or len(raw) > 70:
        return False
    low = _norm_uz(raw)
    if not low:
        return False
    # Agar mahsulot nomi tilga olingan bo'lsa (masalan "kreatin qo'shing" yoki "kreatin kerak emas"), AI ga beramiz
    if any(w in low for w in PRODUCT_HINT_WORDS):
        return False
    if low in {"bo'ldi", "boldi", "yetadi", "yetarli", "hammasi", "shu"}:
        return True
    return any(p in low for p in CHECKOUT_TRIGGER_PHRASES)


def _kb_cancel() -> dict[str, Any]:
    return {"keyboard": [[{"text": CANCEL_TEXT}]], "resize_keyboard": True, "one_time_keyboard": True}


def _kb_prompt_entry() -> dict[str, Any]:
    return {
        "keyboard": [[{"text": ANALYZE_PROMPT_TEXT}], [{"text": CANCEL_TEXT}]],
        "resize_keyboard": True,
    }


def _kb_csv_upload() -> dict[str, Any]:
    return {
        "keyboard": [[{"text": FINISH_CSV_TEXT}], [{"text": CANCEL_TEXT}]],
        "resize_keyboard": True,
    }


def _admin_main_kb(has_prompt: bool, has_csvs: bool, has_summary: bool) -> dict[str, Any]:
    prompt_btn = "Promptni almashtirish" if has_prompt else "Prompt kiritish (Boshlash)"
    rows: list[list[dict[str, str]]] = [
        [{"text": prompt_btn, "callback_data": "adm:prompt_new"}],
    ]
    if has_prompt:
        rows.append([
            {"text": "Promptni ko'rish", "callback_data": "adm:prompt_view"},
            {"text": "Qo'shimcha qo'shish", "callback_data": "adm:prompt_append"},
        ])
    rows.append([
        {"text": "CSV / Excel yuklash", "callback_data": "adm:upload_csv"},
        {"text": "Rasmlar qo'shish", "callback_data": "adm:photos:0"},
    ])
    if has_csvs:
        rows.append([{"text": "Rasmlarni internetdan avto-topish", "callback_data": "adm:autofetch_photos"}])
    row4: list[dict[str, str]] = [{"text": "CSV boshqarish", "callback_data": "adm:list_csv"}]
    if has_summary:
        row4.append({"text": "Tushunganini ko'rish", "callback_data": "adm:prompt_summary"})
    rows.append(row4)
    rows.append([
        {"text": "📦 Buyurtmalar", "callback_data": "adm:orders"},
        {"text": "API & Diagnostika", "callback_data": "adm:diag"},
    ])
    rows.append([
        {"text": "Zaxira (Backup)", "callback_data": "adm:backup"},
    ])
    rows.append([
        {"text": "Namuna CSV", "callback_data": "adm:sample_csv"},
        {"text": "Mijoz rejimi (Yopish)", "callback_data": "adm:close"},
    ])
    return {"inline_keyboard": rows}


def _prompt_confirm_kb() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "Tasdiqlash va saqlash", "callback_data": "adm:prompt_save"}],
            [
                {"text": "Davomini qo'shish", "callback_data": "adm:prompt_continue"},
                {"text": "Qaytadan kiritish", "callback_data": "adm:prompt_new"},
            ],
            [{"text": "Bekor qilish", "callback_data": "adm:open"}],
        ]
    }


def _start_optional_health_server(port: int | None) -> None:
    if not port:
        return

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, format, *args):  # noqa: A002
            pass

    def _serve() -> None:
        try:
            server = http.server.HTTPServer(("0.0.0.0", port), _Handler)
            server.serve_forever()
        except Exception as exc:
            logger.warning("Health server ochilmadi (%s): %s", port, exc)

    threading.Thread(target=_serve, daemon=True).start()


def format_channel_lead_message(lead: dict[str, Any]) -> str:
    name = str(lead.get("customer_name") or "Mijoz").strip()
    username = str(lead.get("tg_username") or "").strip().lstrip("@")
    user_line = f"{name} (@{username})" if username else name

    items = [str(x).strip() for x in (lead.get("item_lines") or []) if str(x).strip()]
    if len(items) > 1:
        product_str = "\n" + "\n".join(f"- {it}" for it in items[:6])
    else:
        product_str = items[0] if items else "-"

    lines = [
        "Yangi buyurtma",
        f"Mijoz: {user_line}",
        f"Tel: {lead['phone']}",
        f"Tovar: {product_str}",
    ]
    total_sum = float(lead.get("total_sum") or 0.0)
    if total_sum > 0:
        from text_utils import format_price
        cur_label = str(lead.get("currency") or "so'm")
        lines.append(f"Jami: {format_price(total_sum, cur_label)}")
    extra = str(lead.get("extra_info") or "").strip()
    if extra:
        lines.append(f"Manzil: {extra[:80]}")

    loc = lead.get("location")
    if isinstance(loc, dict) and loc.get("maps_url"):
        lines.append(f"Lokatsiya: {loc['maps_url']}")

    note = str(lead.get("notes") or "").strip()
    if note and note.lower() not in {"telegram kontakt tugmasi orqali yuborildi", "-"}:
        short_note = note if len(note) <= 70 else note[:67].rstrip() + "..."
        lines.append(f"Izoh: {short_note}")
    return "\n".join(lines)


class UniversalShopBot:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.tg = TelegramClient(settings.telegram_bot_token)
        self.profile_mgr = StoreProfileManager(settings)
        self.profile_mgr.init_profile()
        self.catalog = UniversalCSVCatalog(settings)
        self.catalog.init_storage()
        self.order_store = OrderStore(settings.writable_data_dir)
        self.order_store.init_storage()
        self.agent = UniversalGeminiSalesAgent(settings, self.catalog, self.profile_mgr, order_store=self.order_store)

        self._state_lock = threading.Lock()
        self._admin_states: dict[int, dict[str, Any]] = {}
        self._user_flows: dict[int, dict[str, Any]] = {}
        self._photo_sync_lock = threading.Lock()
        self._tg_photo_cache: dict[str, str] = {}

        self._queue_lock = threading.Lock()
        self._user_queues: dict[int, collections.deque[dict[str, Any]]] = {}
        self._user_active: set[int] = set()
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=6)

    def _is_admin(self, user_id: int | None) -> bool:
        return bool(user_id and user_id in self.settings.admin_ids)

    def _get_state(self, user_id: int) -> dict[str, Any] | None:
        with self._state_lock:
            return self._admin_states.get(user_id)

    def _set_state(self, user_id: int, step: str, data: dict[str, Any] | None = None) -> None:
        with self._state_lock:
            existing = self._admin_states.get(user_id, {}).get("data", {})
            merged = dict(existing)
            if data:
                merged.update(data)
            self._admin_states[user_id] = {"step": step, "data": merged}

    def _clear_state(self, user_id: int) -> None:
        with self._state_lock:
            self._admin_states.pop(user_id, None)

    def _get_flow(self, user_id: int) -> dict[str, Any] | None:
        with self._state_lock:
            return self._user_flows.get(user_id)

    def _set_flow(self, user_id: int, step: str, data: dict[str, Any] | None = None) -> None:
        with self._state_lock:
            existing = self._user_flows.get(user_id, {}).get("data", {})
            merged = dict(existing)
            if data:
                merged.update(data)
            self._user_flows[user_id] = {"step": step, "data": merged}

    def _clear_flow(self, user_id: int) -> None:
        with self._state_lock:
            self._user_flows.pop(user_id, None)

    def _send_long_text(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        chunks = split_telegram_text(text, max_len=3800)
        for i, chunk in enumerate(chunks):
            markup = reply_markup if i == len(chunks) - 1 else None
            self.tg.send_message(chat_id, chunk, reply_markup=markup)

    def _start_background_photo_sync(self) -> None:
        def _worker() -> None:
            time.sleep(2)
            with self._photo_sync_lock:
                found, missing = resolve_missing_catalog_photos(self.catalog, pause_sec=0.35)
                if missing > 0:
                    logger.info(
                        "Fonda rasm qidirish yakunlandi: %s / %s topildi (jami rasmli: %s/%s)",
                        found, missing, self.catalog.count_with_photos(), self.catalog.total_records(),
                    )

        threading.Thread(target=_worker, daemon=True).start()

    def _format_admin_dashboard(self) -> str:
        profile = self.profile_mgr.get()
        datasets = self.catalog.list_datasets()
        total = self.catalog.total_records()
        with_img = self.catalog.count_with_photos()
        prompt_line = (
            f"Faol ({len(profile.custom_prompt)} belgi | {profile.updated_at or '-'})"
            if profile.has_prompt()
            else "Kiritilmagan"
        )
        csv_line = f"{len(datasets)} ta fayl ({total} qator)" if datasets else "Yuklanmagan"
        key_line = self.agent.get_active_key_label()
        ch_line = str(self.settings.operator_channel_id) if self.settings.operator_channel_id else "KIRITILMAGAN"
        ram = get_ram_mb()
        ram_str = f"{ram} MB" if ram is not None else "-"

        return (
            "ADMIN PANELI\n\n"
            f"Do'kon: {profile.store_name}\n"
            f"Prompt: {prompt_line}\n"
            f"Katalog: {csv_line} | Rasmli: {with_img}/{total}\n"
            f"API kalitlar: {key_line}\n"
            f"Faol model: {self.agent.active_model}\n"
            f"Buyurtmalar: {self.order_store.total_orders()} ta | Kanal: {ch_line} | RAM: {ram_str}"
        )

    def _show_admin_home(self, chat_id: int, uid: int) -> None:
        self._clear_state(uid)
        profile = self.profile_mgr.get()
        self.tg.send_message(
            chat_id,
            self._format_admin_dashboard(),
            reply_markup=_admin_main_kb(
                has_prompt=profile.has_prompt(),
                has_csvs=self.catalog.has_data(),
                has_summary=bool(profile.understood_summary.strip()),
            ),
        )

    def _cache_telegram_file_id(self, record_id: str, tg_result: Any) -> None:
        """Tez qayta yuborish uchun Telegram file_id ni xotirada (RAM) keshlaydi; CSV dagi lokal yo'lni buzmaydi."""
        if isinstance(tg_result, dict) and isinstance(tg_result.get("photo"), list) and tg_result["photo"]:
            fid = tg_result["photo"][-1].get("file_id")
            if fid:
                self._tg_photo_cache[record_id] = str(fid)

    def _send_single_photo(
        self,
        chat_id: int,
        record: dict[str, Any],
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        """
        Mahsulot rasmini yuborish tartibi:
        1) Xotirada keshlangan Telegram file_id (0.1s tezlik)
        2) Lokal fayl (data/images/<SKU>.jpg yoki CSV dagi lokal yo'l) -> send_photo_bytes
        3) CSV dagi Telegram file_id (agar admin qo'lda biriktirgan bo'lsa)
        4) HTTP URL yoki internetdan real rasm yuklab data/images/<SKU>.<ext> ga saqlab yuborish
        """
        record_id = record["record_id"]
        sku = (record.get("sku") or "").strip()
        photo_ref = (record.get("photo_ref") or "").strip()
        photo_kb = reply_markup

        # 1. RAM keshdagi Telegram file_id
        cached_fid = self._tg_photo_cache.get(record_id)
        if cached_fid:
            try:
                self.tg.send_photo(chat_id, cached_fid, caption=caption, reply_markup=photo_kb)
                return True
            except Exception:
                self._tg_photo_cache.pop(record_id, None)

        # 2. Lokal rasm fayli (data/images/<SKU>.jpg / .png / .webp yoki rasm_url yo'li)
        local_file = self.catalog.find_local_image_path(sku=sku, photo_ref=photo_ref)
        if local_file is not None:
            try:
                res = self.tg.send_photo_bytes(chat_id, local_file.name, local_file.read_bytes(), caption=caption, reply_markup=photo_kb)
                self._cache_telegram_file_id(record_id, res)
                return True
            except Exception as exc:
                logger.warning("Lokal rasm yuborilmadi (%s): %s", local_file, exc)

        # 3. Admin qo'lda biriktirgan Telegram file_id (URL va fayl yo'li emas)
        if photo_ref and not photo_ref.startswith(("http://", "https://")) and "/" not in photo_ref and chr(92) not in photo_ref:
            try:
                self.tg.send_photo(chat_id, photo_ref, caption=caption, reply_markup=photo_kb)
                self._tg_photo_cache[record_id] = photo_ref
                return True
            except Exception as exc:
                logger.warning("file_id yuborilmadi (%s): %s", record_id, exc)

        # 4. Internetdan real rasmni yuklab data/images/<SKU>.<ext> ga saqlaymiz va yuboramiz
        saved_path = download_and_save_local_photo(
            images_dir=self.catalog.images_dir,
            sku=sku,
            record_id=record_id,
            existing_url=photo_ref if photo_ref.startswith(("http://", "https://")) else "",
            barcode_field=record.get("barcode") or "",
            brand=record.get("brand") or "",
            title=record.get("title") or "",
            weight=record.get("weight") or "",
        )
        if saved_path is not None:
            self.catalog.set_record_photo(record_id, self.catalog.to_stored_photo_ref(saved_path))
            try:
                res = self.tg.send_photo_bytes(chat_id, saved_path.name, saved_path.read_bytes(), caption=caption, reply_markup=photo_kb)
                self._cache_telegram_file_id(record_id, res)
                return True
            except Exception as exc:
                logger.warning("Yuklangan lokal rasm yuborilmadi (%s): %s", saved_path, exc)

        # 5. Oxirgi zaxira: agar CSV da HTTP URL bo'lsa to'g'ridan-to'g'ri yuborishga urinish
        if photo_ref.startswith(("http://", "https://")):
            dl = download_image_bytes(photo_ref)
            if dl:
                img_bytes, ext = dl
                try:
                    res = self.tg.send_photo_bytes(chat_id, f"product.{ext}", img_bytes, caption=caption, reply_markup=photo_kb)
                    self._cache_telegram_file_id(record_id, res)
                    return True
                except Exception as exc:
                    logger.warning("URL bayt yuborish xatosi (%s): %s", record_id, exc)

        return False

    def _send_to_channel(
        self,
        text: str,
        location: dict[str, Any] | None = None,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = False,
    ) -> tuple[bool, str, int | str | None, int | None]:
        candidates = self.settings.normalized_channel_candidates()
        last_err = "OPERATOR_CHANNEL_ID kiritilmagan"
        for cid in candidates:
            try:
                sent_msg = self.tg.send_message(
                    cid,
                    text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                    disable_web_page_preview=disable_web_page_preview,
                )
                msg_id = sent_msg.get("message_id") if isinstance(sent_msg, dict) else None
                if isinstance(location, dict) and "latitude" in location and "longitude" in location:
                    try:
                        self.tg.send_location(cid, float(location["latitude"]), float(location["longitude"]))
                    except Exception as loc_exc:
                        logger.warning("Kanalga xarita pin yuborishda xato (%s): %s", cid, loc_exc)
                return True, f"Yuborildi (ID: {cid})", cid, (int(msg_id) if msg_id is not None else None)
            except Exception as exc:
                last_err = f"ID {cid}: {exc}"
                logger.error("Kanalga yuborish xatosi (%s): %s", cid, exc)
        return False, last_err, None, None

    def _create_and_dispatch_order(
        self,
        tg_user_id: int,
        tg_username: str | None,
        customer_name: str,
        phone: str,
        item_lines: list[str],
        total_sum: float,
        currency: str,
        address: str = "",
        location: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Buyurtmani tizimda yaratadi, CSV/JSON ga yozadi, kanalga admin tugmalari bilan yuboradi."""
        order = self.order_store.create_order(
            tg_user_id=tg_user_id,
            tg_username=tg_username,
            customer_name=customer_name,
            phone=phone,
            item_lines=item_lines,
            total_sum=total_sum,
            currency=currency,
            address=address,
            location=location,
        )
        loc_url = (location or {}).get("maps_url", "") if isinstance(location, dict) else ""
        self.catalog.save_customer_profile(
            tg_user_id=tg_user_id,
            customer_name=customer_name,
            phone=phone,
            address=address,
            location=location if isinstance(location, dict) else None,
        )
        self.catalog.save_lead(
            tg_user_id=tg_user_id,
            tg_username=tg_username,
            customer_name=customer_name,
            phone=phone,
            interested_items=item_lines,
            extra_info=address,
            notes=f"Buyurtma #{order['order_id']}",
            location_url=loc_url,
        )

        ch_text = format_channel_order_message(order)
        ch_kb = build_channel_order_keyboard(order)
        ok, err, cid, mid = self._send_to_channel(
            ch_text,
            location=location,
            reply_markup=ch_kb,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        if ok and cid is not None and mid is not None:
            self.order_store.attach_channel_message(order["order_id"], cid, mid)
            order["channel_id"] = cid
            order["channel_message_id"] = mid
        elif not ok:
            for admin_id in self.settings.admin_ids:
                try:
                    self.tg.send_message(
                        admin_id,
                        f"[Kanalga tushmadi: {html.escape(str(err))}]\n\n" + ch_text,
                        reply_markup=ch_kb,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    if isinstance(location, dict) and "latitude" in location and "longitude" in location:
                        self.tg.send_location(admin_id, float(location["latitude"]), float(location["longitude"]))
                except Exception:
                    pass
        return order

    def _build_product_kb(self, uid: int, record_id: str, cat_idx: int | None = None) -> dict[str, Any]:
        sess = self.agent.get_session(uid)
        qty = int(sess.cart.get(record_id, 0))
        if qty <= 0:
            return {"inline_keyboard": [[{"text": "🛒 Savatga qo'shish", "callback_data": f"cart:add:{record_id}"}]]}
        return {
            "inline_keyboard": [
                [
                    {"text": "➖", "callback_data": f"cart:pdec:{record_id}"},
                    {"text": f"🛒 Savatda: {qty} ta", "callback_data": "cart:view"},
                    {"text": "➕", "callback_data": f"cart:pinc:{record_id}"},
                ]
            ]
        }

    def _show_categories(self, chat_id: int, edit_message_id: int | None = None) -> None:
        cats = self.catalog.list_categories()
        if not cats:
            self.tg.send_message(chat_id, "Katalog hozircha bo'sh.", reply_markup=REMOVE_KB)
            return
        rows: list[list[dict[str, str]]] = []
        buf: list[dict[str, str]] = []
        for c in cats:
            buf.append({"text": f"{c['name']} ({c['count']})", "callback_data": f"cat:open:{c['index']}"})
            if len(buf) == 2:
                rows.append(buf)
                buf = []
        if buf:
            rows.append(buf)
        rows.append([{"text": "🛒 Savatni ko'rish", "callback_data": "cart:view"}])
        text = "🛍 Mahsulotlar katalogi\n\nKerakli bo'limni tanlang:"
        kb = {"inline_keyboard": rows}
        if edit_message_id is not None:
            try:
                self.tg.edit_message_text(chat_id, edit_message_id, text, reply_markup=kb)
                return
            except Exception:
                pass
        self.tg.send_message(chat_id, text, reply_markup=kb)

    def _show_category_products(self, chat_id: int, cat_idx: int, edit_message_id: int | None = None) -> None:
        cats = self.catalog.list_categories()
        if cat_idx < 0 or cat_idx >= len(cats):
            self._show_categories(chat_id, edit_message_id=edit_message_id)
            return
        cat_name = cats[cat_idx]["name"]
        recs = self.catalog.list_records_by_category(cat_name)
        cur = self.profile_mgr.get().currency
        from text_utils import format_price

        rows: list[list[dict[str, str]]] = []
        for rec in recs:
            title = str(rec.get("title") or "").strip()
            specs = self.catalog._extract_short_specs(rec, title, max_specs=1)
            short_name = f"{title} ({specs[0]})" if specs else title
            if len(short_name) > 34:
                short_name = short_name[:31].rstrip() + "..."
            p_str = format_price(rec["price_raw"], cur) if rec.get("price_raw") else ""
            btn_label = f"{short_name} — {p_str}" if p_str else short_name
            rows.append([{"text": btn_label, "callback_data": f"prod:view:{cat_idx}:{rec['record_id']}"}])
        rows.append([
            {"text": "⬅️ Kategoriyalar", "callback_data": "cat:list"},
            {"text": "🛒 Savat", "callback_data": "cart:view"},
        ])
        text = f"📂 {cat_name} ({len(recs)} ta mahsulot)\n\nBatafsil ko'rish va savatga qo'shish uchun mahsulotni tanlang:"
        kb = {"inline_keyboard": rows}
        if edit_message_id is not None:
            try:
                self.tg.edit_message_text(chat_id, edit_message_id, text, reply_markup=kb)
                return
            except Exception:
                pass
        self.tg.send_message(chat_id, text, reply_markup=kb)

    def _show_product_detail(self, chat_id: int, uid: int, record_id: str, cat_idx: int | None = None) -> None:
        recs = self.catalog.get_records_by_ids([record_id])
        if not recs:
            self.tg.send_message(chat_id, "Mahsulot topilmadi.")
            return
        rec = recs[0]
        cur = self.profile_mgr.get().currency
        caption = self.catalog.format_product_card(rec, cur)
        kb = self._build_product_kb(uid, rec["record_id"], cat_idx=cat_idx)
        sent = self._send_single_photo(chat_id, rec, caption=caption, reply_markup=kb)
        if not sent:
            self.tg.send_message(chat_id, caption, reply_markup=kb)

    def _show_store_info(self, chat_id: int) -> None:
        profile = self.profile_mgr.get()
        text = (
            f"ℹ️ {profile.store_name} — Rasmiy sport ozuqalari do'koni\n\n"
            "✅ Sifat: 100% original AQSH va Yevropa mahsulotlari (shtrix-kod orqali tekshiriladi)\n"
            "🚚 Yetkazib berish:\n"
            "  • Toshkent shahri bo'ylab: 2–3 soatda (500 000 so'mdan yuqori xaridlarga BEPUL)\n"
            "  • Viloyatlarga: 1–2 ish kuni ichida\n"
            "💳 To'lov turlari: Naqd, Click, Payme, bank kartasi\n"
            "🕒 Ish vaqti: Har kuni 09:00 – 22:00\n\n"
            "Mahsulot tanlash uchun 🛍 Katalog tugmasini bosing yoki 🤖 Maslahatchi orqali savolingizni yozing."
        )
        self.tg.send_message(chat_id, text, reply_markup=REMOVE_KB)

    def _build_cart_view(self, uid: int) -> tuple[str, dict[str, Any] | None]:
        cur = self.profile_mgr.get().currency
        summary = self.agent.get_cart_summary(uid, cur)
        if summary["empty"]:
            return "🛒 Savatingiz bo'sh.", None

        delivery_note = "🚚 Toshkentda bepul yetkazish" if summary["total_sum"] >= 500000 else "🚚 500 ming+ bepul yetkazish"
        text = f"🛒 {summary['formatted_text']}\n{delivery_note}"
        return text, None

    def _start_checkout(
        self,
        chat_id: int,
        uid: int,
        username: str | None,
        full_name: str,
        prefill_phone: str = "",
        prefill_address: str = "",
    ) -> None:
        cur = self.profile_mgr.get().currency
        summary = self.agent.get_cart_summary(uid, cur)
        if summary["empty"]:
            self.tg.send_message(
                chat_id,
                "🛒 Savatingiz bo'sh. Qaysi mahsulot kerakligini yozing.",
                reply_markup=REMOVE_KB,
            )
            return

        cleaned_pre_phone = clean_phone_number(prefill_phone) if prefill_phone else ""
        clean_pre_addr = prefill_address.strip()

        # 1) Agar telefon va manzil ikkalasi ham tayyor bo'lsa -> TASDIQSIZ darhol rasmiylashtiramiz!
        if cleaned_pre_phone and clean_pre_addr:
            self._set_flow(
                uid,
                "checkout_ready",
                {
                    "customer_name": full_name,
                    "tg_username": username,
                    "phone": cleaned_pre_phone,
                    "address": clean_pre_addr,
                    "location": None,
                },
            )
            self._complete_checkout(chat_id, uid, username, full_name)
            return

        # 2) Agar faqat telefon tayyor bo'lsa -> faqat lokatsiya/manzil so'raymiz
        if cleaned_pre_phone:
            self._set_flow(
                uid,
                "checkout_location",
                {
                    "customer_name": full_name,
                    "tg_username": username,
                    "phone": cleaned_pre_phone,
                    "address": "",
                    "location": None,
                },
            )
            self.tg.send_message(
                chat_id,
                "📍 Endi lokatsiya yuboring yoki manzilingizni yozing.",
                reply_markup=LOCATION_KB,
            )
            return

        # 3) Avval buyurtma bergan mijoz -> bitta qisqa savol ("Ha" / "Yangi")
        saved = self.catalog.get_customer_profile(uid)
        saved_phone = str(saved.get("phone") or "").strip()
        saved_addr = str(saved.get("address") or "").strip()
        saved_loc = saved.get("location") if isinstance(saved.get("location"), dict) else None

        if saved_phone and (saved_addr or saved_loc):
            addr_preview = saved_addr or "avvalgi lokatsiya"
            self._set_flow(
                uid,
                "checkout_saved_prompt",
                {
                    "customer_name": str(saved.get("customer_name") or full_name),
                    "phone": saved_phone,
                    "address": saved_addr,
                    "location": saved_loc,
                    "tg_username": username,
                },
            )
            self.tg.send_message(
                chat_id,
                f"📞 {saved_phone} | 📍 {addr_preview}\n"
                "Shu ma'lumotlar bo'yicha rasmiylashtiraymi? («Ha» yoki «Yangi»)",
                reply_markup=REMOVE_KB,
            )
            return

        # 4) Yangi mijoz -> faqat raqam so'raymiz (qisqa!)
        self._set_flow(
            uid,
            "checkout_phone",
            {
                "customer_name": full_name,
                "tg_username": username,
                "phone": "",
                "address": clean_pre_addr,
                "location": None,
            },
        )
        self.tg.send_message(
            chat_id,
            "📞 Buyurtma uchun raqamingizni yuboring (yoki yozing).",
            reply_markup=PHONE_KB,
        )

    def _complete_checkout(self, chat_id: int, uid: int, username: str | None, full_name: str) -> None:
        flow = self._get_flow(uid)
        if not flow:
            return
        data = flow["data"]
        cur = self.profile_mgr.get().currency
        summary = self.agent.get_cart_summary(uid, cur)
        if summary["empty"]:
            self._clear_flow(uid)
            self.tg.send_message(chat_id, "Savatingiz bo'sh.", reply_markup=REMOVE_KB)
            return

        order = self._create_and_dispatch_order(
            tg_user_id=uid,
            tg_username=data.get("tg_username") or username,
            customer_name=str(data.get("customer_name") or full_name),
            phone=str(data.get("phone") or ""),
            item_lines=list(summary["lead_lines"]),
            total_sum=float(summary["total_sum"]),
            currency=cur,
            address=str(data.get("address") or ""),
            location=data.get("location") if isinstance(data.get("location"), dict) else None,
        )
        self.agent.clear_cart(uid)
        self._clear_flow(uid)

        confirm_text = (
            f"✅ Buyurtma qabul qilindi (#{order['order_id']})\n"
            f"💰 Jami: {summary['total_text']}\n"
            "Holati o'zgarganda xabar beramiz."
        )
        self.tg.send_message(chat_id, confirm_text, reply_markup=REMOVE_KB)

    def _show_admin_orders(self, chat_id: int) -> None:
        orders = self.order_store.list_recent_orders(limit=10)
        if not orders:
            kb = {"inline_keyboard": [[{"text": "⬅️ Admin panel", "callback_data": "adm:open"}]]}
            self.tg.send_message(chat_id, "Hozircha buyurtmalar yo'q.", reply_markup=kb)
            return
        rows: list[list[dict[str, str]]] = []
        for o in orders:
            oid = o["order_id"]
            st = status_label(str(o.get("status") or "new"))
            cname = str(o.get("customer_name") or "Mijoz")[:18]
            rows.append([{"text": f"#{oid} | {cname} | {st}", "callback_data": f"adm:ord:{oid}"}])
        rows.append([{"text": "⬅️ Admin panel", "callback_data": "adm:open"}])
        self.tg.send_message(chat_id, f"📦 So'nggi buyurtmalar ({len(orders)} ta):", reply_markup={"inline_keyboard": rows})

    def _forward_lead(self, lead: dict[str, Any]) -> bool:
        text = format_channel_lead_message(lead)
        loc = lead.get("location") if isinstance(lead.get("location"), dict) else None
        ok, err, _, _ = self._send_to_channel(text, location=loc)
        if ok:
            return True
        for admin_id in self.settings.admin_ids:
            try:
                self.tg.send_message(admin_id, f"[Kanalga tushmadi: {err}]\n\n" + text)
                if loc and "latitude" in loc and "longitude" in loc:
                    self.tg.send_location(admin_id, float(loc["latitude"]), float(loc["longitude"]))
            except Exception:
                pass
        return False

    def _finalize_pending_lead(self, uid: int, extra_address: str = "", location: dict[str, Any] | None = None) -> bool:
        session = self.agent.get_session(uid)
        lead = session.pending_lead
        if not lead:
            return False

        if extra_address.strip():
            prev = str(lead.get("extra_info") or "").strip()
            lead["extra_info"] = f"{prev}, {extra_address.strip()}" if prev and extra_address.strip().lower() not in prev.lower() else extra_address.strip()

        if location:
            lead["location"] = location

        loc_obj = lead.get("location") if isinstance(lead.get("location"), dict) else None
        loc_url = (loc_obj or {}).get("maps_url", "")
        self.catalog.save_customer_profile(
            tg_user_id=lead["tg_user_id"],
            customer_name=lead["customer_name"],
            phone=lead["phone"],
            address=lead.get("extra_info") or "",
            location=loc_obj,
        )
        self.catalog.save_lead(
            tg_user_id=lead["tg_user_id"],
            tg_username=lead.get("tg_username"),
            customer_name=lead["customer_name"],
            phone=lead["phone"],
            interested_items=lead.get("item_lines") or [],
            extra_info=lead.get("extra_info") or "",
            notes=lead.get("notes") or "",
            location_url=loc_url,
        )
        ok = self._forward_lead(lead)
        session.pending_lead = None
        session.cart.clear()
        session.lead_saved = True
        return ok

    def _extract_forwarded_chat(self, message: dict[str, Any]) -> dict[str, Any] | None:
        origin = message.get("forward_origin")
        if isinstance(origin, dict):
            chat = origin.get("chat")
            if isinstance(chat, dict) and chat.get("type") in {"channel", "supergroup", "group"}:
                return chat
        legacy = message.get("forward_from_chat")
        if isinstance(legacy, dict) and legacy.get("type") in {"channel", "supergroup", "group"}:
            return legacy
        return None

    def enqueue_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            uid = int(((update["callback_query"].get("from") or {}).get("id")) or 0)
        elif "message" in update:
            uid = int(((update["message"].get("from") or {}).get("id")) or 0)
        else:
            return

        with self._queue_lock:
            q = self._user_queues.setdefault(uid, collections.deque())
            q.append(update)
            if uid in self._user_active:
                return
            self._user_active.add(uid)
        self._pool.submit(self._drain_user_queue, uid)

    def _drain_user_queue(self, uid: int) -> None:
        while True:
            with self._queue_lock:
                q = self._user_queues.get(uid)
                if not q:
                    self._user_active.discard(uid)
                    return
                update = q.popleft()
            self.process_update(update)

    def process_update(self, update: dict[str, Any]) -> None:
        try:
            if "callback_query" in update:
                self._handle_callback(update["callback_query"])
            elif "message" in update:
                self._handle_message(update["message"])
        except Exception:
            logger.exception("Update qayta ishlashda xatolik")

    def _run_prompt_analysis(self, chat_id: int, uid: int, full_prompt: str) -> None:
        full_prompt = full_prompt.strip()
        if len(full_prompt) < 15:
            self.tg.send_message(
                chat_id,
                "Prompt juda qisqa ko'rinadi. Batafsilroq prompt yuborib 'Tahlil qilish' tugmasini bosing.",
                reply_markup=_kb_prompt_entry(),
            )
            return

        if not self.settings.has_gemini_keys:
            self.tg.send_message(chat_id, "GEMINI_API_KEY_1..6 kiritilmagan.", reply_markup=REMOVE_KB)
            return

        self.tg.send_chat_action(chat_id, "typing")
        self.tg.send_message(
            chat_id,
            f"Prompt qabul qilindi ({len(full_prompt)} belgi). O'qib chiqib, tushunganlarimni birma-bir tayyorlayapman...",
            reply_markup=REMOVE_KB,
        )
        try:
            analysis = self.agent.analyze_admin_prompt(full_prompt)
            summary_text = format_prompt_analysis_message(analysis)
        except Exception as exc:
            logger.exception("Prompt tahlil xatosi")
            self._set_state(uid, "awaiting_prompt", {"chunks": [full_prompt]})
            self.tg.send_message(
                chat_id,
                f"Gemini API tahlilida xatolik:\n{str(exc)[:400]}\n\n'Tahlil qilish' ni qayta bosib ko'ring.",
                reply_markup=_kb_prompt_entry(),
            )
            return

        self._set_state(
            uid,
            "confirm_prompt",
            {
                "pending_prompt": full_prompt,
                "pending_analysis": analysis,
                "pending_summary": summary_text,
            },
        )
        self._send_long_text(chat_id, summary_text, reply_markup=_prompt_confirm_kb())

    def _show_photo_picker(self, chat_id: int, page: int = 0) -> None:
        items = self.catalog.list_all_records_brief()
        if not items:
            self.tg.send_message(chat_id, "Avval CSV / Excel fayl yuklang.")
            return

        per_page = 8
        total_pages = max(1, (len(items) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = items[page * per_page : (page + 1) * per_page]

        kb_rows: list[list[dict[str, str]]] = []
        for idx, it in enumerate(chunk, start=page * per_page + 1):
            mark = "[OK]" if it["has_photo"] else "[Yo'q]"
            btn_text = f"{idx}. {mark} {it['label']}"[:60]
            kb_rows.append([{"text": btn_text, "callback_data": f"adm:setp:{page}:{it['record_id']}"}])

        nav: list[dict[str, str]] = []
        if page > 0:
            nav.append({"text": "Oldingi", "callback_data": f"adm:photos:{page - 1}"})
        if page + 1 < total_pages:
            nav.append({"text": "Keyingi", "callback_data": f"adm:photos:{page + 1}"})
        if nav:
            kb_rows.append(nav)
        kb_rows.append([{"text": "Rasmlarni internetdan avto-topish", "callback_data": "adm:autofetch_photos"}])
        kb_rows.append([{"text": "Admin panel", "callback_data": "adm:open"}])

        with_img = sum(1 for i in items if i["has_photo"])
        self.tg.send_message(
            chat_id,
            f"RASMLAR ({with_img}/{len(items)} rasmli | sahifa {page + 1}/{total_pages})\n\n"
            "Qo'lda almashtirish uchun mahsulotni tanlab rasm tashlang:",
            reply_markup={"inline_keyboard": kb_rows},
        )

    def _show_cart(self, chat_id: int, uid: int, edit_message_id: int | None = None) -> None:
        text, kb = self._build_cart_view(uid)
        if edit_message_id is not None:
            try:
                self.tg.edit_message_text(chat_id, edit_message_id, text, reply_markup=kb)
                return
            except Exception:
                pass
        self.tg.send_message(chat_id, text, reply_markup=kb)

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb.get("id", "")
        from_user = cb.get("from") or {}
        uid = from_user.get("id")
        username = from_user.get("username")
        full_name = " ".join(
            p for p in [from_user.get("first_name"), from_user.get("last_name")] if p
        ).strip() or "Mijoz"
        data = str(cb.get("data") or "")
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        msg_id = msg.get("message_id")
        if not chat_id or not uid:
            self.tg.answer_callback_query(cb_id)
            return

        # 1. KANAL / ADMIN BUYURTMA STATUS TUGMALARI (QAT'IY FAQAT ADMIN!)
        if data.startswith("ord:st:"):
            if not self._is_admin(uid):
                self.tg.answer_callback_query(
                    cb_id,
                    "⛔ Bu tugmalardan faqat admin foydalana oladi.",
                    show_alert=True,
                )
                return

            parts = data.split(":")
            if len(parts) != 4:
                self.tg.answer_callback_query(cb_id, "Noto'g'ri buyruq.", show_alert=True)
                return
            order_id, new_status = parts[2], parts[3]
            ok, note, updated_order = self.order_store.update_status(order_id, new_status, admin_name=full_name)
            if not ok or not updated_order:
                self.tg.answer_callback_query(cb_id, note, show_alert=True)
                return

            new_text = format_channel_order_message(updated_order)
            new_kb = build_channel_order_keyboard(updated_order)

            if msg_id is not None:
                try:
                    self.tg.edit_message_text(chat_id, int(msg_id), new_text, reply_markup=new_kb, parse_mode="HTML", disable_web_page_preview=True)
                except Exception as exc:
                    logger.warning("Status xabarini tahrirlashda xato (%s): %s", order_id, exc)

            ch_id = updated_order.get("channel_id")
            ch_mid = updated_order.get("channel_message_id")
            if ch_id is not None and ch_mid is not None and (str(ch_id) != str(chat_id) or int(ch_mid) != int(msg_id or 0)):
                try:
                    self.tg.edit_message_text(ch_id, int(ch_mid), new_text, reply_markup=new_kb, parse_mode="HTML", disable_web_page_preview=True)
                except Exception as exc:
                    logger.warning("Kanal xabarini sinxronlashda xato (%s): %s", order_id, exc)

            customer_notified = False
            cust_uid = updated_order.get("tg_user_id")
            if cust_uid:
                try:
                    self.tg.send_message(
                        int(cust_uid),
                        format_customer_status_notice(updated_order),
                        reply_markup=REMOVE_KB,
                    )
                    customer_notified = True
                except Exception as exc:
                    logger.warning("Mijozga status xabari ketmadi (%s -> %s): %s", order_id, cust_uid, exc)

            toast = (
                f"{status_label(new_status)} — mijozga xabar yuborildi"
                if customer_notified
                else f"{status_label(new_status)} (mijozga xabar ketmadi)"
            )
            self.tg.answer_callback_query(cb_id, toast)
            return

        # 2. TIZIMLASHGAN KATALOG NAVIGATSIYASI (0 AI chaqiruv)
        if data == "cat:list":
            self.tg.answer_callback_query(cb_id)
            self._show_categories(chat_id, edit_message_id=int(msg_id) if msg_id and "text" in msg else None)
            return

        if data.startswith("cat:open:"):
            raw_idx = data.split(":", 2)[2]
            self.tg.answer_callback_query(cb_id)
            if raw_idx.isdigit():
                self._show_category_products(
                    chat_id,
                    int(raw_idx),
                    edit_message_id=int(msg_id) if msg_id and "text" in msg else None,
                )
            else:
                self._show_categories(chat_id)
            return

        if data.startswith("prod:view:"):
            parts = data.split(":", 3)
            self.tg.answer_callback_query(cb_id)
            if len(parts) == 4:
                cat_idx = int(parts[2]) if parts[2].isdigit() else None
                self._show_product_detail(chat_id, uid, parts[3], cat_idx=cat_idx)
            return

        # 3. TIZIMLASHGAN SAVATCHA BOSHQARUVI (0 AI chaqiruv)
        if data.startswith("cart:"):
            parts = data.split(":", 2)
            action = parts[1] if len(parts) > 1 else ""

            if action == "noop":
                self.tg.answer_callback_query(cb_id)
                return

            if action == "add" and len(parts) == 3:
                rid = parts[2]
                ok, title, _ = self.agent.add_to_cart(uid, rid, 1)
                if ok:
                    self.tg.answer_callback_query(cb_id, f"✅ Savatga qo'shildi: {title[:32]}")
                    if msg_id is not None and "photo" in msg:
                        try:
                            self.tg.edit_message_reply_markup(chat_id, int(msg_id), reply_markup=self._build_product_kb(uid, rid))
                        except Exception:
                            pass
                    self._show_cart(chat_id, uid)
                else:
                    self.tg.answer_callback_query(cb_id, "Mahsulot topilmadi.", show_alert=True)
                return

            if action in {"pinc", "pdec"} and len(parts) == 3:
                rid = parts[2]
                if action == "pinc":
                    self.agent.add_to_cart(uid, rid, 1)
                    self.tg.answer_callback_query(cb_id, "➕ Soni oshirildi")
                else:
                    self.agent.remove_from_cart(uid, rid, 1)
                    self.tg.answer_callback_query(cb_id, "➖ Soni kamaytirildi")
                if msg_id is not None:
                    try:
                        self.tg.edit_message_reply_markup(chat_id, int(msg_id), reply_markup=self._build_product_kb(uid, rid))
                    except Exception:
                        pass
                self._show_cart(chat_id, uid)
                return

            if action == "inc" and len(parts) == 3:
                self.agent.add_to_cart(uid, parts[2], 1)
                self.tg.answer_callback_query(cb_id, "➕ Qo'shildi")
                self._show_cart(chat_id, uid, edit_message_id=int(msg_id) if msg_id else None)
                return

            if action == "dec" and len(parts) == 3:
                self.agent.remove_from_cart(uid, parts[2], 1)
                self.tg.answer_callback_query(cb_id, "➖ Kamaytirildi")
                self._show_cart(chat_id, uid, edit_message_id=int(msg_id) if msg_id else None)
                return

            if action == "rm" and len(parts) == 3:
                self.agent.remove_from_cart(uid, parts[2], 0)
                self.tg.answer_callback_query(cb_id, "❌ Olib tashlandi")
                self._show_cart(chat_id, uid, edit_message_id=int(msg_id) if msg_id else None)
                return

            if action == "view":
                self.tg.answer_callback_query(cb_id)
                self._show_cart(chat_id, uid)
                return

            if action == "clear":
                self.agent.clear_cart(uid)
                self.tg.answer_callback_query(cb_id, "🗑 Savat tozalandi")
                self._show_cart(chat_id, uid, edit_message_id=int(msg_id) if msg_id else None)
                return

            if action == "checkout":
                self.tg.answer_callback_query(cb_id)
                self._start_checkout(chat_id, uid, username, full_name)
                return

            self.tg.answer_callback_query(cb_id)
            return

        # 4. TIZIMLASHGAN BUYURTMA TASDIQLASH (CHECKOUT STATE MACHINE)
        if data.startswith("chk:"):
            action = data.split(":", 1)[1]
            if action == "cancel":
                self._clear_flow(uid)
                self.tg.answer_callback_query(cb_id, "Bekor qilindi")
                self.tg.send_message(chat_id, "Buyurtma rasmiylashtirish bekor qilindi. Savatingiz saqlanib qoldi.", reply_markup=REMOVE_KB)
                return

            if action == "use_saved":
                flow = self._get_flow(uid)
                if not flow or not flow["data"].get("phone"):
                    self.tg.answer_callback_query(cb_id, "Ma'lumot topilmadi, qaytadan kiriting.", show_alert=True)
                    self._start_checkout(chat_id, uid, username, full_name)
                    return
                self.tg.answer_callback_query(cb_id, "Buyurtma yaratilmoqda...")
                self._complete_checkout(chat_id, uid, username, full_name)
                return

            if action == "new_info":
                self.tg.answer_callback_query(cb_id)
                self._set_flow(uid, "checkout_phone", {"customer_name": full_name, "tg_username": username, "phone": "", "address": "", "location": None})
                self.tg.send_message(
                    chat_id,
                    "🧾 Buyurtmani rasmiylashtirish (1/2-bosqich)\n\n"
                    "Iltimos, pastdagi tugma orqali telefon raqamingizni yuboring yoki yozib qoldiring (masalan: +998901234567).",
                    reply_markup=REMOVE_KB,
                )
                return

            if action == "confirm":
                flow = self._get_flow(uid)
                if not flow or not flow["data"].get("phone"):
                    self.tg.answer_callback_query(cb_id, "Avval ma'lumotlarni kiriting.", show_alert=True)
                    self._start_checkout(chat_id, uid, username, full_name)
                    return
                self.tg.answer_callback_query(cb_id, "✅ Buyurtma tasdiqlandi")
                self._complete_checkout(chat_id, uid, username, full_name)
                return

            self.tg.answer_callback_query(cb_id)
            return

        if not self._is_admin(uid):
            self.tg.answer_callback_query(cb_id, "Faqat admin uchun.", show_alert=True)
            return

        if data == "adm:orders":
            self.tg.answer_callback_query(cb_id)
            self._show_admin_orders(chat_id)
            return

        if data.startswith("adm:ord:"):
            oid = data.split(":", 2)[2]
            order = self.order_store.get_order(oid)
            if not order:
                self.tg.answer_callback_query(cb_id, "Buyurtma topilmadi.", show_alert=True)
                return
            self.tg.answer_callback_query(cb_id)
            self.tg.send_message(
                chat_id,
                format_channel_order_message(order),
                reply_markup=build_channel_order_keyboard(order),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            return

        if data == "adm:open":
            self.tg.answer_callback_query(cb_id)
            self._show_admin_home(chat_id, uid)
            return

        if data == "adm:close":
            self._clear_state(uid)
            self.agent.reset_session(uid)
            self.tg.answer_callback_query(cb_id, "Mijoz rejimi")
            self.tg.send_message(
                chat_id,
                "Admin panel yopildi. Endi oddiy mijoz sifatida sinab ko'rishingiz mumkin.",
                reply_markup=REMOVE_KB,
            )
            return

        if data == "adm:autofetch_photos":
            self.tg.answer_callback_query(cb_id, "Internetdan rasmlar izlanmoqda...")
            self.tg.send_chat_action(chat_id, "typing")
            self.tg.send_message(chat_id, "Internetdan rasmlarni qidirib CSV ga yozayapman, ~10 soniya kuting...")
            with self._photo_sync_lock:
                found, missing = resolve_missing_catalog_photos(self.catalog, pause_sec=0.3)
            with_img = self.catalog.count_with_photos()
            total = self.catalog.total_records()
            self.tg.send_message(
                chat_id,
                f"Yakunlandi!\nYangi topilgan rasmlar: {found} / {missing}\n"
                f"Jami rasmli mahsulotlar: {with_img} / {total}",
                reply_markup={"inline_keyboard": [
                    [{"text": "Rasmlar ro'yxatini ko'rish", "callback_data": "adm:photos:0"}],
                    [{"text": "Admin panel", "callback_data": "adm:open"}],
                ]},
            )
            return

        if data == "adm:prompt_new":
            self.tg.answer_callback_query(cb_id)
            self._clear_state(uid)
            self._set_state(uid, "awaiting_prompt", {"chunks": []})
            self.tg.send_message(
                chat_id,
                "PROMPT KIRITING\n\n"
                "Tayyorlagan batafsil promptingizni shu chatga yuboring (matn yoki .txt/.md fayl).\n"
                "Yuborib bo'lgach, 'Tahlil qilish' tugmasini bosing.",
                reply_markup=_kb_prompt_entry(),
            )
            return

        if data == "adm:prompt_continue":
            self.tg.answer_callback_query(cb_id)
            st = self._get_state(uid)
            pending = (st or {}).get("data", {}).get("pending_prompt", "")
            self._set_state(uid, "awaiting_prompt", {"chunks": [pending] if pending else []})
            self.tg.send_message(
                chat_id,
                "Davomini yoki qo'shimcha tuzatishlaringizni yuboring, so'ng 'Tahlil qilish' ni bosing:",
                reply_markup=_kb_prompt_entry(),
            )
            return

        if data == "adm:prompt_append":
            self.tg.answer_callback_query(cb_id)
            current = self.profile_mgr.get().custom_prompt.strip()
            self._set_state(uid, "awaiting_prompt", {"chunks": [current] if current else []})
            self.tg.send_message(
                chat_id,
                "Amaldagi promptga qo'shiladigan yangi qoidani yozing va 'Tahlil qilish' tugmasini bosing:",
                reply_markup=_kb_prompt_entry(),
            )
            return

        if data == "adm:prompt_save":
            st = self._get_state(uid)
            if not st or st.get("step") != "confirm_prompt":
                self.tg.answer_callback_query(cb_id, "Tasdiqlanadigan prompt topilmadi", show_alert=True)
                return
            sdata = st["data"]
            pending_prompt = sdata["pending_prompt"]
            analysis = sdata["pending_analysis"]
            summary_text = sdata["pending_summary"]

            profile = StoreProfile(
                configured=True,
                store_name=analysis.get("store_name") or "Online Do'kon",
                currency=analysis.get("currency") or "so'm",
                price_policy=analysis.get("price_policy") or "custom",
                lead_fields=analysis.get("lead_fields") or "Ism, telefon raqam va lokatsiya/manzil",
                custom_prompt=pending_prompt,
                understood_summary=summary_text,
            )
            self.profile_mgr.save(profile)
            self.agent.reset_all_sessions()
            self._clear_state(uid)
            self.tg.answer_callback_query(cb_id, "Prompt saqlandi!")

            self.tg.send_message(
                chat_id,
                f"Prompt saqlandi ({len(pending_prompt)} belgi)! Barcha mijoz suhbatlari yangilandi.",
                reply_markup={"inline_keyboard": [[
                    {"text": "Admin panel", "callback_data": "adm:open"},
                    {"text": "Sinash (Mijoz rejimi)", "callback_data": "adm:close"},
                ]]},
            )
            return

        if data == "adm:prompt_view":
            self.tg.answer_callback_query(cb_id)
            prompt = self.profile_mgr.get().custom_prompt.strip()
            if not prompt:
                self.tg.send_message(chat_id, "Prompt kiritilmagan.")
                return
            if len(prompt) <= 3500:
                self.tg.send_message(chat_id, f"AMALDAGI PROMPT ({len(prompt)} belgi):\n\n{prompt}")
            else:
                self.tg.send_document_bytes(
                    chat_id,
                    "custom_prompt.txt",
                    prompt.encode("utf-8"),
                    caption=f"Amaldagi prompt fayli ({len(prompt)} belgi).",
                )
            return

        if data == "adm:prompt_summary":
            self.tg.answer_callback_query(cb_id)
            summary = self.profile_mgr.get().understood_summary.strip()
            if not summary:
                self.tg.send_message(chat_id, "Tahlil xulosasi yo'q.")
                return
            self._send_long_text(chat_id, summary)
            return

        if data.startswith("adm:photos:"):
            self.tg.answer_callback_query(cb_id)
            page_str = data.split("adm:photos:", 1)[1]
            self._clear_state(uid)
            self._show_photo_picker(chat_id, page=int(page_str) if page_str.isdigit() else 0)
            return

        if data.startswith("adm:setp:"):
            self.tg.answer_callback_query(cb_id)
            parts = data.split(":", 3)
            if len(parts) == 4:
                page = int(parts[2]) if parts[2].isdigit() else 0
                record_id = parts[3]
                recs = self.catalog.get_records_by_ids([record_id])
                title = recs[0]["title"] if recs else record_id
                self._set_state(uid, "attach_photo", {"record_id": record_id, "page": page})
                self.tg.send_message(
                    chat_id,
                    f"Tanlandi: {title}\n\nYangi rasmni yuboring (galereyadan yoki forward qilib):",
                    reply_markup=_kb_cancel(),
                )
                self.tg.send_message(
                    chat_id,
                    "Yoki noto'g'ri rasm bo'lsa o'chirib tashlashingiz mumkin:",
                    reply_markup={"inline_keyboard": [
                        [{"text": "Rasmni o'chirish", "callback_data": f"adm:delp:{page}:{record_id}"}],
                        [{"text": "Orqaga", "callback_data": f"adm:photos:{page}"}],
                    ]},
                )
            return

        if data.startswith("adm:delp:"):
            parts = data.split(":", 3)
            if len(parts) == 4:
                page = int(parts[2]) if parts[2].isdigit() else 0
                record_id = parts[3]
                self._tg_photo_cache.pop(record_id, None)
                cleared_title = self.catalog.clear_record_photo(record_id)
                self._clear_state(uid)
                self.tg.answer_callback_query(cb_id, "Rasm o'chirildi")
                self.tg.send_message(chat_id, f"Rasm o'chirildi: {cleared_title or record_id}", reply_markup=REMOVE_KB)
                self._show_photo_picker(chat_id, page=page)
            else:
                self.tg.answer_callback_query(cb_id)
            return

        if data == "adm:diag":
            self.tg.answer_callback_query(cb_id)
            kb = {
                "inline_keyboard": [
                    [{"text": "Barcha API kalitlarni test qilish", "callback_data": "adm:test_gemini"}],
                    [
                        {"text": "Kalit pauzalarini tozalash", "callback_data": "adm:reset_keys"},
                        {"text": "Kanal test", "callback_data": "adm:test_channel"},
                    ],
                    [{"text": "Barcha suhbatlarni tozalash", "callback_data": "adm:reset_all"}],
                    [{"text": "Admin panel", "callback_data": "adm:open"}],
                ]
            }
            self.tg.send_message(
                chat_id,
                self._format_admin_dashboard() + "\n\n" + self.agent.get_keys_report(),
                reply_markup=kb,
            )
            return

        if data == "adm:reset_keys":
            self.agent.reset_key_cooldowns()
            self.tg.answer_callback_query(cb_id, "Barcha kalitlar qayta yoqildi")
            self.tg.send_message(chat_id, "Barcha API kalitlardagi pauza/blok belgilari tozalandi.\n\n" + self.agent.get_keys_report())
            return

        if data == "adm:reset_all":
            self.agent.reset_all_sessions()
            self.tg.answer_callback_query(cb_id, "Tozalandi")
            self.tg.send_message(chat_id, "Barcha mijoz suhbatlari tozalandi.")
            return

        if data == "adm:test_gemini":
            self.tg.answer_callback_query(cb_id, "Barcha kalitlar tekshirilmoqda...")
            self.tg.send_chat_action(chat_id)
            report = self.agent.test_all_keys()
            self._send_long_text(chat_id, report)
            return

        if data == "adm:test_channel":
            self.tg.answer_callback_query(cb_id, "Tekshirilmoqda...")
            ok, info, _, _ = self._send_to_channel("Test xabar: Bot operatorlar kanaliga ulandi.")
            self.tg.send_message(chat_id, f"Muvaffaqiyatli! {info}" if ok else f"Kanalga yuborilmadi:\n{info}")
            return

        if data == "adm:sample_csv":
            self.tg.answer_callback_query(cb_id)
            sample = (
                "sku,nomi,brend,kategoriya,narxi,qoldiq,barcode,rasm_url,tavsif\n"
                "M-001,Mahsulot 1,Brend A,Asosiy,250000,10,,,Namuna tavsif\n"
            ).encode("utf-8-sig")
            self.tg.send_document_bytes(chat_id, "namuna_katalog.csv", sample, caption="Namuna CSV.")
            return

        if data == "adm:backup":
            self.tg.answer_callback_query(cb_id, "Zaxira yuborilmoqda...")
            if self.profile_mgr.active_prompt_path.exists():
                self.tg.send_document_bytes(
                    chat_id, "custom_prompt.txt", self.profile_mgr.active_prompt_path.read_bytes(), caption="Prompt"
                )
            if self.profile_mgr.active_config_path.exists():
                self.tg.send_document_bytes(
                    chat_id, "store_config.json", self.profile_mgr.active_config_path.read_bytes(), caption="Sozlamalar"
                )
            for ds in self.catalog.list_datasets():
                if ds.file_path.exists():
                    self.tg.send_document_bytes(
                        chat_id, ds.file_path.name, ds.file_path.read_bytes(), caption=f"Katalog: {ds.file_path.name}"
                    )
            if self.catalog.leads_csv_path.exists():
                self.tg.send_document_bytes(
                    chat_id, "leads.csv", self.catalog.leads_csv_path.read_bytes(), caption="Buyurtmalar"
                )
            return

        if data == "adm:list_csv":
            self.tg.answer_callback_query(cb_id)
            datasets = self.catalog.list_datasets()
            if not datasets:
                self.tg.send_message(
                    chat_id,
                    "Hozircha CSV yuklanmagan.",
                    reply_markup=_admin_main_kb(self.profile_mgr.get().has_prompt(), False, bool(self.profile_mgr.get().understood_summary)),
                )
                return
            lines = ["YUKLANGAN CSV FAYLLAR:\n"]
            kb_rows: list[list[dict[str, str]]] = []
            for ds in datasets:
                lines.append(f"- {ds.name}.csv ({len(ds.rows)} qator)")
                kb_rows.append([{"text": f"O'chirish: {ds.name}.csv", "callback_data": f"adm:del:{ds.name}"}])
            kb_rows.append([
                {"text": "Yangi CSV qo'shish", "callback_data": "adm:upload_csv"},
                {"text": "Hammasini o'chirish", "callback_data": "adm:clear_csv"},
            ])
            kb_rows.append([{"text": "Admin panel", "callback_data": "adm:open"}])
            self.tg.send_message(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": kb_rows})
            return

        if data.startswith("adm:del:"):
            ds_name = data.split("adm:del:", 1)[1]
            if self.catalog.delete_dataset(ds_name):
                self.agent.reset_all_sessions()
                self.tg.answer_callback_query(cb_id, f"{ds_name}.csv o'chirildi")
                self.tg.send_message(chat_id, f"'{ds_name}.csv' o'chirildi.")
            else:
                self.tg.answer_callback_query(cb_id, "Topilmadi", show_alert=True)
            return

        if data == "adm:clear_csv":
            cnt = self.catalog.clear_all_datasets()
            self.agent.reset_all_sessions()
            self.tg.answer_callback_query(cb_id, f"{cnt} ta o'chirildi")
            self.tg.send_message(chat_id, f"Jami {cnt} ta CSV fayl o'chirildi.")
            return

        if data == "adm:upload_csv":
            self.tg.answer_callback_query(cb_id)
            self._set_state(uid, "upload_csvs")
            self.tg.send_message(
                chat_id,
                "CSV yoki Excel (.xlsx) faylingizni shu chatga tashlang.\n"
                "Yuborib bo'lgach, 'CSV yuklashni yakunlash' tugmasini bosing.",
                reply_markup=_kb_csv_upload(),
            )
            return

        self.tg.answer_callback_query(cb_id)

    def _handle_message(self, message: dict[str, Any]) -> None:
        chat_id = (message.get("chat") or {}).get("id")
        from_user = message.get("from") or {}
        uid = from_user.get("id")
        username = from_user.get("username")
        full_name = " ".join(
            p for p in [from_user.get("first_name"), from_user.get("last_name")] if p
        ).strip() or "Mijoz"

        if not chat_id:
            return

        text = (message.get("text") or "").strip()

        if text.startswith("/ping"):
            ram = get_ram_mb()
            p_len = len(self.profile_mgr.get().custom_prompt)
            self.tg.send_message(
                chat_id,
                f"PONG! RAM: {ram or '-'} MB | Prompt: {p_len} belgi | "
                f"CSV: {len(self.catalog.list_datasets())} ta ({self.catalog.total_records()} qator) | "
                f"Rasmli: {self.catalog.count_with_photos()}/{self.catalog.total_records()} | "
                f"API: {self.agent.get_active_key_label()} | Model: {self.agent.active_model}"
            )
            return

        if text.startswith("/start"):
            if uid:
                self.agent.reset_session(uid)
                self._clear_state(uid)
                self._clear_flow(uid)
            if not self.catalog.has_data():
                if self._is_admin(uid):
                    kb = {"inline_keyboard": [[{"text": "Admin panel (/admin)", "callback_data": "adm:open"}]]}
                    self.tg.send_message(chat_id, "Bot tayyor. Sozlash uchun /admin ni oching.", reply_markup=kb)
                else:
                    self.tg.send_message(chat_id, "Assalomu alaykum! Birozdan so'ng yozib ko'ring.", reply_markup=REMOVE_KB)
            else:
                self.tg.send_message(
                    chat_id,
                    "Assalomu alaykum! Protain Seller do'koniga xush kelibsiz.\n"
                    "Bo'yingiz, vazningiz va maqsadingizni aytsangiz, sizga eng mosini tanlab beraman.",
                    reply_markup=REMOVE_KB,
                )
            return

        if text.startswith("/savat") or text.startswith("/cart"):
            if uid:
                self._clear_flow(uid)
                self._show_cart(chat_id, uid)
            return

        if text.startswith("/orders") or text.startswith("/buyurtmalar"):
            if uid:
                self._clear_flow(uid)
                orders = self.order_store.list_user_orders(uid)
                self.tg.send_message(chat_id, format_customer_orders_list(orders), reply_markup=REMOVE_KB)
            return

        if text.startswith("/admin"):
            if not self._is_admin(uid):
                self.tg.send_message(chat_id, f"Bu bo'lim faqat admin uchun. Sizning ID: {uid}")
                return
            self._show_admin_home(chat_id, uid)
            return

        fwd_chat = self._extract_forwarded_chat(message)
        if fwd_chat is not None and (not self.settings.admin_ids or self._is_admin(uid)):
            self.tg.send_message(chat_id, f"Kanal: {fwd_chat.get('title')}\nOPERATOR_CHANNEL_ID: {fwd_chat.get('id')}")
            return

        if uid and self._get_state(uid) and (text == CANCEL_TEXT or text.startswith("/cancel")):
            self._clear_state(uid)
            self.tg.send_message(chat_id, "Bekor qilindi. /admin orqali qaytishingiz mumkin.", reply_markup=REMOVE_KB)
            return

        if "document" in message:
            if not self._is_admin(uid):
                self.tg.send_message(chat_id, "Uzr, fayl qabul qilmayman, matn bilan yozib yuboring.")
                return
            self._ingest_document(chat_id, uid, message["document"])
            return

        if "photo" in message:
            if self._is_admin(uid) and message["photo"]:
                file_id = message["photo"][-1]["file_id"]
                state = self._get_state(uid)
                if state and state.get("step") == "attach_photo":
                    rec_id = state["data"]["record_id"]
                    page = int(state["data"].get("page", 0))
                    self._tg_photo_cache.pop(rec_id, None)
                    saved_title = self.catalog.set_record_photo(rec_id, file_id)
                    self._clear_state(uid)
                    if saved_title:
                        kb = {
                            "inline_keyboard": [
                                [{"text": "Yana rasm qo'shish", "callback_data": f"adm:photos:{page}"}],
                                [{"text": "Admin panel", "callback_data": "adm:open"}],
                            ]
                        }
                        self.tg.send_message(chat_id, f"Rasm biriktirildi: {saved_title}", reply_markup=REMOVE_KB)
                        self.tg.send_message(chat_id, "Davom etamizmi?", reply_markup=kb)
                    else:
                        self.tg.send_message(chat_id, "Mahsulot topilmadi.", reply_markup=REMOVE_KB)
                    return

                self.tg.send_message(
                    chat_id,
                    f"Rasm <b>file_id</b>:\n<code>{html.escape(file_id)}</code>\n\n"
                    "Tez biriktirish uchun /admin -> 'Rasmlar qo'shish' ni bosing.",
                    parse_mode="HTML",
                )
                return
            self.tg.send_message(chat_id, "Rasmni ko'ra olmayapman, nomi yoki nimaga kerakligini yozib yuborasizmi?")
            return

        if "contact" in message:
            self._handle_contact(chat_id, uid, username, full_name, message["contact"])
            return

        if "venue" in message and isinstance(message["venue"], dict):
            venue = message["venue"]
            v_loc = venue.get("location") or message.get("location")
            v_addr = ", ".join(p for p in [venue.get("title"), venue.get("address")] if p).strip()
            if isinstance(v_loc, dict):
                self._handle_location(chat_id, uid, username, full_name, v_loc, venue_address=v_addr)
                return

        if "location" in message:
            self._handle_location(chat_id, uid, username, full_name, message["location"])
            return

        if uid and self._is_admin(uid):
            state = self._get_state(uid)
            if state is not None and text:
                step = state["step"]
                if step == "awaiting_prompt":
                    if text == ANALYZE_PROMPT_TEXT:
                        chunks = list(state["data"].get("chunks") or [])
                        if not chunks:
                            self.tg.send_message(chat_id, "Hali prompt yubormadingiz.", reply_markup=_kb_prompt_entry())
                            return
                        self._run_prompt_analysis(chat_id, uid, "\n\n".join(chunks))
                        return
                    chunks = list(state["data"].get("chunks") or [])
                    chunks.append(text)
                    self._set_state(uid, "awaiting_prompt", {"chunks": chunks})
                    self.tg.send_message(
                        chat_id,
                        f"Qabul qilindi ({len(chunks)} ta qism, jami {sum(len(c) for c in chunks)} belgi).\n"
                        "Davomini yuboring yoki 'Tahlil qilish' tugmasini bosing.",
                        reply_markup=_kb_prompt_entry(),
                    )
                    return

                if step == "upload_csvs":
                    if text == FINISH_CSV_TEXT:
                        self._clear_state(uid)
                        self.agent.reset_all_sessions()
                        self._start_background_photo_sync()
                        kb = {
                            "inline_keyboard": [
                                [{"text": "Rasmlarni internetdan avto-topish", "callback_data": "adm:autofetch_photos"}],
                                [{"text": "Admin panel", "callback_data": "adm:open"}],
                            ]
                        }
                        self.tg.send_message(chat_id, "CSV tayyor! Rasmlar fonda qidirilmoqda.", reply_markup=REMOVE_KB)
                        self.tg.send_message(chat_id, "Keyingi qadam:", reply_markup=kb)
                        return
                    self.tg.send_message(chat_id, "CSV (yoki .xlsx) fayl tashlang yoki 'CSV yuklashni yakunlash' ni bosing.", reply_markup=_kb_csv_upload())
                    return

        if text:
            self._handle_customer_text(chat_id, uid, username, full_name, text)

    def _ingest_document(self, chat_id: int, uid: int, doc: dict[str, Any]) -> None:
        filename = str(doc.get("file_name") or "file")
        low = filename.lower()

        if low.endswith(".txt") or low.endswith(".md"):
            try:
                raw_bytes = self.tg.download_file_bytes(doc["file_id"])
                prompt_text = decode_text_bytes(raw_bytes).strip()
                st = self._get_state(uid)
                if st and st.get("step") == "awaiting_prompt" and st["data"].get("chunks"):
                    combined = "\n\n".join(st["data"]["chunks"] + [prompt_text])
                else:
                    combined = prompt_text
                self._run_prompt_analysis(chat_id, uid, combined)
            except Exception as exc:
                logger.exception("Prompt fayl xatosi")
                self.tg.send_message(chat_id, f"Matn faylini o'qishda xatolik:\n{exc}")
            return

        if not (low.endswith(".csv") or low.endswith(".xlsx")):
            self.tg.send_message(chat_id, "Faqat .csv, .xlsx (katalog) yoki .txt, .md (prompt) fayl yuboring.")
            return

        self.tg.send_message(chat_id, f"'{filename}' yuklanmoqda...")
        try:
            raw_bytes = self.tg.download_file_bytes(doc["file_id"])
            meta = self.catalog.add_table_bytes(filename, raw_bytes)
            self.agent.reset_all_sessions()
            self._start_background_photo_sync()
            kb = {
                "inline_keyboard": [
                    [{"text": "Rasmlarni internetdan avto-topish", "callback_data": "adm:autofetch_photos"}],
                    [{"text": "Admin panel", "callback_data": "adm:open"}],
                ]
            }
            self.tg.send_message(
                chat_id,
                f"Saqlandi: {meta.name}.csv ({len(meta.rows)} qator).\n"
                "Rasmlar fonda internetdan qidirilmoqda.",
                reply_markup=kb,
            )
        except Exception as exc:
            logger.exception("Fayl yuklash xatosi")
            self.tg.send_message(chat_id, f"Faylni o'qishda xatolik:\n{exc}")

    def _handle_contact(
        self,
        chat_id: int,
        uid: int,
        username: str | None,
        full_name: str,
        contact: dict[str, Any],
    ) -> None:
        cleaned_phone = clean_phone_number(contact.get("phone_number")) or str(contact.get("phone_number") or "")
        customer_name = " ".join(
            p for p in [contact.get("first_name"), contact.get("last_name")] if p
        ).strip() or full_name

        summary = self.agent.get_cart_summary(uid, self.profile_mgr.get().currency)
        if summary["empty"]:
            session = self.agent.get_session(uid)
            if session.last_shown_ids:
                self.agent.add_to_cart(uid, session.last_shown_ids[-1], 1)
                summary = self.agent.get_cart_summary(uid, self.profile_mgr.get().currency)

        if summary["empty"]:
            self.tg.send_message(
                chat_id,
                "Raqamingiz saqlandi. Qaysi mahsulot kerakligini yozing.",
                reply_markup=REMOVE_KB,
            )
            return

        flow = self._get_flow(uid)
        existing_addr = str((flow or {}).get("data", {}).get("address") or "").strip()
        existing_loc = (flow or {}).get("data", {}).get("location")

        self._set_flow(
            uid,
            "checkout_location",
            {
                "customer_name": customer_name,
                "tg_username": username,
                "phone": cleaned_phone,
            },
        )
        # Agar manzil/lokatsiya allaqachon bor bo'lsa -> TASDIQSIZ darhol yakunlaymiz!
        if existing_addr or existing_loc:
            self._complete_checkout(chat_id, uid, username, customer_name)
            return

        self.tg.send_message(
            chat_id,
            "📍 Endi lokatsiya yuboring yoki manzilingizni yozing.",
            reply_markup=LOCATION_KB,
        )

    def _handle_location(
        self,
        chat_id: int,
        uid: int,
        username: str | None,
        full_name: str,
        location: dict[str, Any],
        venue_address: str = "",
    ) -> None:
        lat = location.get("latitude")
        lon = location.get("longitude")
        if lat is None or lon is None:
            return

        loc_data = {
            "latitude": float(lat),
            "longitude": float(lon),
            "maps_url": f"https://maps.google.com/?q={float(lat):.6f},{float(lon):.6f}",
        }
        session = self.agent.get_session(uid)
        session.last_location = loc_data

        flow = self._get_flow(uid)
        if flow and flow.get("step") == "checkout_location" and flow["data"].get("phone"):
            # Telefon + Lokatsiya tayyor -> TASDIQSIZ darhol rasmiylashtiramiz!
            self._set_flow(
                uid,
                "checkout_ready",
                {"location": loc_data, "address": venue_address or flow["data"].get("address", "")},
            )
            self._complete_checkout(chat_id, uid, username, full_name)
            return

        if not self.agent.get_cart_summary(uid)["empty"]:
            self._set_flow(
                uid,
                "checkout_phone",
                {"customer_name": full_name, "tg_username": username, "location": loc_data, "address": venue_address},
            )
            self.tg.send_message(
                chat_id,
                "📍 Lokatsiya saqlandi. Endi telefon raqamingizni yuboring (yoki yozing).",
                reply_markup=PHONE_KB,
            )
            return

        self.tg.send_message(
            chat_id,
            "📍 Lokatsiya saqlandi. Qaysi mahsulot kerakligini yozing.",
            reply_markup=REMOVE_KB,
        )

    def _handle_customer_text(
        self,
        chat_id: int,
        uid: int,
        username: str | None,
        full_name: str,
        text: str,
    ) -> None:
        if not self.catalog.has_data():
            if self._is_admin(uid):
                kb = {"inline_keyboard": [[{"text": "Admin panel (/admin)", "callback_data": "adm:open"}]]}
                self.tg.send_message(chat_id, "Katalog bo'sh. /admin dan CSV yuklang.", reply_markup=kb)
            else:
                self.tg.send_message(chat_id, "Biroz kuting, katalog yangilanmoqda.")
            return

        # 1. TEZKOR CHECKOUT (RAQAM + MANZIL -> DARHOL BUYURTMA, ORTIQCHA TASDIQSIZ!)
        flow = self._get_flow(uid)
        if flow is not None:
            step = flow.get("step")
            if _match_intent(text, CANCEL_WORDS):
                self._clear_flow(uid)
                self.tg.send_message(chat_id, "Bekor qilindi. Savatingiz saqlanib qoldi.", reply_markup=REMOVE_KB)
                return

            if step == "checkout_saved_prompt":
                if _match_intent(text, YES_WORDS):
                    self._complete_checkout(chat_id, uid, username, full_name)
                    return
                if _match_intent(text, NO_OR_NEW_WORDS):
                    self._set_flow(uid, "checkout_phone", {"customer_name": full_name, "tg_username": username, "phone": "", "address": "", "location": None})
                    self.tg.send_message(
                        chat_id,
                        "📞 Yangi raqamingizni yuboring (yoki yozing).",
                        reply_markup=PHONE_KB,
                    )
                    return
                direct_phone = clean_phone_number(text)
                if direct_phone:
                    self._set_flow(uid, "checkout_location", {"customer_name": full_name, "tg_username": username, "phone": direct_phone, "address": "", "location": None})
                    self.tg.send_message(
                        chat_id,
                        "📍 Endi lokatsiya yuboring yoki manzilingizni yozing.",
                        reply_markup=LOCATION_KB,
                    )
                    return
                self.tg.send_message(
                    chat_id,
                    "Tasdiqlash uchun «Ha», yangi ma'lumot uchun «Yangi», bekor qilish uchun «Bekor» deb yozing.",
                    reply_markup=REMOVE_KB,
                )
                return

            if step == "checkout_phone":
                cleaned = clean_phone_number(text)
                if not cleaned:
                    self.tg.send_message(
                        chat_id,
                        "📞 To'g'ri raqam kiriting (masalan: +998901234567) yoki tugmadan yuboring.",
                        reply_markup=PHONE_KB,
                    )
                    return
                self._set_flow(uid, "checkout_location", {"phone": cleaned})
                if flow["data"].get("location") or flow["data"].get("address"):
                    self._complete_checkout(chat_id, uid, username, full_name)
                else:
                    self.tg.send_message(
                        chat_id,
                        "📍 Endi lokatsiya yuboring yoki manzilingizni yozing.",
                        reply_markup=LOCATION_KB,
                    )
                return

            if step == "checkout_location":
                if len(text.strip()) < 4:
                    self.tg.send_message(
                        chat_id,
                        "📍 Lokatsiya yuboring yoki manzilni aniqroq yozing.",
                        reply_markup=LOCATION_KB,
                    )
                    return
                # Telefon + Manzil tayyor -> TASDIQSIZ darhol rasmiylashtiramiz!
                self._set_flow(uid, "checkout_ready", {"address": text.strip()})
                self._complete_checkout(chat_id, uid, username, full_name)
                return

        # 2. AVTO-CHECKOUT: Savat bo'sh bo'lmasa va mijoz "shuni o'zi yetadi / yetarli / buyurtma" desa
        #    AI ga qarab qotib qolmasdan DARHOL rasmiylashtirishni boshlaymiz!
        if not self.agent.get_cart_summary(uid)["empty"] and _is_checkout_trigger_phrase(text):
            direct_phone = clean_phone_number(text) or ""
            self._start_checkout(chat_id, uid, username, full_name, prefill_phone=direct_phone)
            return

        # 3. AI MASLAHATCHI — QISQA VA JONLI SUHBAT
        if not self.settings.has_gemini_keys:
            if self._is_admin(uid):
                self.tg.send_message(chat_id, "GEMINI_API_KEY_1..6 hali kiritilmagan!")
            else:
                self.tg.send_message(chat_id, "Hozir bandroqmiz, birozdan so'ng yozing.", reply_markup=REMOVE_KB)
            return

        self.tg.send_chat_action(chat_id, "typing")
        photo_sent_flag = {"sent": False}

        def _send_photo(rec: dict[str, Any]) -> bool:
            ok = self._send_single_photo(chat_id, rec)
            if ok:
                photo_sent_flag["sent"] = True
                self.tg.send_chat_action(chat_id, "typing")
                time.sleep(0.45)
            return ok

        def _show_cart_now() -> None:
            self._show_cart(chat_id, uid)
            self.tg.send_chat_action(chat_id, "typing")
            time.sleep(0.35)

        try:
            reply = self.agent.handle_message(
                user_id=uid,
                username=username,
                tg_full_name=full_name,
                user_text=text,
                send_photo_cb=_send_photo,
                send_lead_cb=self._forward_lead,
                show_cart_cb=_show_cart_now,
            )
        except Exception as exc:
            logger.exception("Gemini javob xatosi (barcha kalitlar sinab ko'rildi)")
            if self._is_admin(uid):
                self.tg.send_message(
                    chat_id,
                    f"[Admin xato] Barcha {len(self.agent.key_slots)} ta API kalitda xato:\n{str(exc)[:400]}\n\n"
                    + self.agent.get_keys_report(),
                )
            else:
                self.tg.send_message(chat_id, "Uzr, aloqa uzilib qoldi. Qaytadan yozing.", reply_markup=REMOVE_KB)
            return

        if not photo_sent_flag["sent"]:
            time.sleep(0.3)

        if reply.trigger_checkout:
            self._start_checkout(
                chat_id,
                uid,
                username,
                full_name,
                prefill_phone=reply.checkout_phone,
                prefill_address=reply.checkout_address,
            )
            return

        if reply.show_cart or reply.cart_changed:
            self._show_cart(chat_id, uid)
            if reply.text:
                self.tg.send_chat_action(chat_id, "typing")
                time.sleep(0.3)

        if reply.text:
            self.tg.send_message(chat_id, reply.text)

    def run_forever(self) -> None:
        me = self.tg.get_me()
        bot_username = me.get("username", "?")
        bot_id = me.get("id")
        logger.info("Telegram ulangan: @%s (id=%s)", bot_username, bot_id)

        if bot_id != EXPECTED_BOT_ID:
            logger.warning("Token @%s (id=%s) ga tegishli, kutilgan: @%s", bot_username, bot_id, EXPECTED_BOT_USERNAME)

        try:
            self.tg.delete_webhook(drop_pending_updates=True)
        except Exception as exc:
            logger.warning("deleteWebhook: %s", exc)

        # Faqat 3 ta buyruq: start, ping, admin
        try:
            self.tg.set_my_commands([
                {"command": "start", "description": "Yangi suhbat boshlash"},
                {"command": "savat", "description": "Savatni ko'rish"},
                {"command": "orders", "description": "Buyurtmalarim holati"},
                {"command": "ping", "description": "Bot holati"},
                {"command": "admin", "description": "Admin paneli"},
            ])
        except Exception as exc:
            logger.warning("setMyCommands: %s", exc)

        if self.catalog.has_data():
            self._start_background_photo_sync()

        offset: int | None = None
        logger.info(
            "Polling boshlandi! RAM: %s MB | API keys: %s ta | CSV: %s ta (%s qator) | Prompt: %s belgi",
            get_ram_mb(),
            len(self.agent.key_slots),
            len(self.catalog.list_datasets()),
            self.catalog.total_records(),
            len(self.profile_mgr.get().custom_prompt),
        )

        while True:
            try:
                updates = self.tg.get_updates(offset=offset, timeout=25)
                for upd in updates:
                    uid = upd.get("update_id")
                    if uid is not None:
                        offset = int(uid) + 1
                    self.enqueue_update(upd)
            except TelegramAPIError as exc:
                if exc.code == 409:
                    logger.warning("409 Conflict: Eski konteynerni Stop qiling! (5s)")
                    time.sleep(5)
                else:
                    logger.error("Telegram getUpdates xatosi: %s", exc)
                    time.sleep(3)
            except Exception as exc:
                logger.error("Tarmoq/polling xatosi: %s", exc)
                time.sleep(3)


def main() -> None:
    settings = load_settings()
    logger.info("=== PROTAIN SELLER BOT STARTUP (v23 | compact channel order card + no map preview + instant checkout) ===")
    logger.info(
        "Python: %s | RAM: %s MB | Writable: %s | Gemini API keys: %s ta",
        sys.version.split()[0], get_ram_mb(), settings.writable_data_dir, len(settings.gemini_api_keys),
    )
    _start_optional_health_server(settings.http_port)

    if not settings.telegram_bot_token:
        logger.critical("XATO: TELEGRAM_TOKEN topilmadi!")
        time.sleep(60)
        sys.exit(1)

    bot = UniversalShopBot(settings)
    bot.run_forever()


if __name__ == "__main__":
    main()
