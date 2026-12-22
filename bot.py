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

REMOVE_KB = {"remove_keyboard": True}
PHONE_KB = {
    "keyboard": [[{"text": "Raqamni yuborish", "request_contact": True}]],
    "resize_keyboard": True,
    "one_time_keyboard": True,
}
LOCATION_KB = {
    "keyboard": [[{"text": "Lokatsiya yuborish", "request_location": True}]],
    "resize_keyboard": True,
    "one_time_keyboard": True,
}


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
        {"text": "API & Diagnostika", "callback_data": "adm:diag"},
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
    product_str = "; ".join(items[:2]) if items else "-"

    lines = [
        "Yangi buyurtma",
        f"Mijoz: {user_line}",
        f"Tel: {lead['phone']}",
        f"Tovar: {product_str}",
    ]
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
        self.agent = UniversalGeminiSalesAgent(settings, self.catalog, self.profile_mgr)

        self._state_lock = threading.Lock()
        self._admin_states: dict[int, dict[str, Any]] = {}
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
            f"Kanal: {ch_line} | RAM: {ram_str}"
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

    def _send_single_photo(self, chat_id: int, record: dict[str, Any]) -> bool:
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

        # 1. RAM keshdagi Telegram file_id
        cached_fid = self._tg_photo_cache.get(record_id)
        if cached_fid:
            try:
                self.tg.send_photo(chat_id, cached_fid, caption="")
                return True
            except Exception:
                self._tg_photo_cache.pop(record_id, None)

        # 2. Lokal rasm fayli (data/images/<SKU>.jpg / .png / .webp yoki rasm_url yo'li)
        local_file = self.catalog.find_local_image_path(sku=sku, photo_ref=photo_ref)
        if local_file is not None:
            try:
                res = self.tg.send_photo_bytes(chat_id, local_file.name, local_file.read_bytes(), caption="")
                self._cache_telegram_file_id(record_id, res)
                return True
            except Exception as exc:
                logger.warning("Lokal rasm yuborilmadi (%s): %s", local_file, exc)

        # 3. Admin qo'lda biriktirgan Telegram file_id (URL va fayl yo'li emas)
        if photo_ref and not photo_ref.startswith(("http://", "https://")) and "/" not in photo_ref and chr(92) not in photo_ref:
            try:
                self.tg.send_photo(chat_id, photo_ref, caption="")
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
        )
        if saved_path is not None:
            self.catalog.set_record_photo(record_id, self.catalog.to_stored_photo_ref(saved_path))
            try:
                res = self.tg.send_photo_bytes(chat_id, saved_path.name, saved_path.read_bytes(), caption="")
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
                    res = self.tg.send_photo_bytes(chat_id, f"product.{ext}", img_bytes, caption="")
                    self._cache_telegram_file_id(record_id, res)
                    return True
                except Exception as exc:
                    logger.warning("URL bayt yuborish xatosi (%s): %s", record_id, exc)

        return False

    def _send_to_channel(self, text: str, location: dict[str, Any] | None = None) -> tuple[bool, str]:
        candidates = self.settings.normalized_channel_candidates()
        last_err = "OPERATOR_CHANNEL_ID kiritilmagan"
        for cid in candidates:
            try:
                self.tg.send_message(cid, text)
                if isinstance(location, dict) and "latitude" in location and "longitude" in location:
                    try:
                        self.tg.send_location(cid, float(location["latitude"]), float(location["longitude"]))
                    except Exception as loc_exc:
                        logger.warning("Kanalga xarita pin yuborishda xato (%s): %s", cid, loc_exc)
                return True, f"Yuborildi (ID: {cid})"
            except Exception as exc:
                last_err = f"ID {cid}: {exc}"
                logger.error("Kanalga yuborish xatosi (%s): %s", cid, exc)
        return False, last_err

    def _forward_lead(self, lead: dict[str, Any]) -> bool:
        text = format_channel_lead_message(lead)
        loc = lead.get("location") if isinstance(lead.get("location"), dict) else None
        ok, err = self._send_to_channel(text, location=loc)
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

        loc_url = (lead.get("location") or {}).get("maps_url", "") if isinstance(lead.get("location"), dict) else ""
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

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb.get("id", "")
        uid = (cb.get("from") or {}).get("id")
        data = str(cb.get("data") or "")
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        if not chat_id:
            self.tg.answer_callback_query(cb_id)
            return

        if not self._is_admin(uid):
            self.tg.answer_callback_query(cb_id, "Faqat admin uchun.", show_alert=True)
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
                "Admin panel yopildi. Endi oddiy mijoz sifatida yozib sinab ko'ring.",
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
                    f"Tanlandi: {title}\n\nShu mahsulot rasmini yuboring (galereyadan yoki forward qilib):",
                    reply_markup=_kb_cancel(),
                )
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
            ok, info = self._send_to_channel("Test xabar: Bot operatorlar kanaliga ulandi.")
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
            if not self.catalog.has_data():
                if self._is_admin(uid):
                    kb = {"inline_keyboard": [[{"text": "Admin panel (/admin)", "callback_data": "adm:open"}]]}
                    self.tg.send_message(chat_id, "Bot tayyor. Sozlash uchun /admin ni oching.", reply_markup=kb)
                else:
                    self.tg.send_message(chat_id, "Assalomu alaykum! Birozdan so'ng yozib ko'ring.", reply_markup=REMOVE_KB)
            else:
                self.tg.send_message(
                    chat_id,
                    "Assalomu alaykum! Bizda protain, geyner va kreatinlar bor. Sizga qanday mahsulot kere?",
                    reply_markup=REMOVE_KB,
                )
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
        profile = self.profile_mgr.get()
        cleaned_phone = clean_phone_number(contact.get("phone_number")) or str(contact.get("phone_number") or "")
        customer_name = " ".join(
            p for p in [contact.get("first_name"), contact.get("last_name")] if p
        ).strip() or full_name

        session = self.agent.get_session(uid)
        interested_ids = list(session.last_shown_ids[:1])
        records = self.catalog.get_records_by_ids(interested_ids)
        item_lines = [self.catalog.format_short_lead_item(rec, profile.currency) for rec in records]

        session.pending_lead = {
            "tg_user_id": uid,
            "tg_username": username,
            "customer_name": customer_name,
            "phone": cleaned_phone,
            "item_lines": item_lines,
            "extra_info": "",
            "notes": "",
            "location": session.last_location,
        }

        if session.last_location:
            self._finalize_pending_lead(uid, location=session.last_location)
            session.history.append({"role": "user", "text": f"Raqamimni yubordim ({customer_name})."})
            session.history.append({"role": "model", "text": "Bo'ldi, hammasini yozvoldim. Hozir menejerimiz tel qiladi."})
            self.tg.send_message(
                chat_id,
                f"Bo'ldi {customer_name}, hammasini yozvoldim. Hozir menejerimiz tel qiladi.",
                reply_markup=REMOVE_KB,
            )
            return

        session.history.append({"role": "user", "text": f"Raqamimni yubordim ({customer_name})."})
        session.history.append(
            {"role": "model", "text": "Raqamizni yozvoldim. Endi pastdagi tugmadan lokatsiyani tashavoring yoki manzilni yozib yuboring."}
        )
        self.tg.send_message(
            chat_id,
            "Raqamizni yozvoldim. Endi kuryer aniq topib borishi uchun pastdagi tugmadan lokatsiyani tashavoring yoki manzilni yozib yuboring.",
            reply_markup=LOCATION_KB,
        )

    def _handle_location(
        self,
        chat_id: int,
        uid: int,
        username: str | None,
        full_name: str,
        location: dict[str, Any],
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

        if session.pending_lead:
            self._finalize_pending_lead(uid, location=loc_data)
            session.history.append({"role": "user", "text": "Lokatsiyani yubordim."})
            session.history.append({"role": "model", "text": "Bo'ldi, hammasini yozvoldim. Hozir menejerimiz tel qiladi."})
            self.tg.send_message(
                chat_id,
                "Bo'ldi, hammasini yozvoldim. Hozir menejerimiz tel qiladi.",
                reply_markup=REMOVE_KB,
            )
            return

        if session.lead_saved:
            user_label = f"{full_name} (@{username})" if username else full_name
            self._send_to_channel(
                f"Mijoz lokatsiyasi ({user_label}):\n{loc_data['maps_url']}",
                location=loc_data,
            )
            self.tg.send_message(chat_id, "Lokatsiyani ham oldim, rahmat!", reply_markup=REMOVE_KB)
            return

        session.history.append({"role": "user", "text": "Lokatsiyani yubordim."})
        session.history.append({"role": "model", "text": "Lokatsiyani oldim. Endi raqamizi tashavoring, menejerimiz tel qiladi."})
        self.tg.send_message(
            chat_id,
            "Lokatsiyani oldim. Endi raqamizi tashavoring, menejerimiz tel qiladi.",
            reply_markup=PHONE_KB,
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
                self.tg.send_message(chat_id, "Katalog bo'sh. Avval /admin ga kirib CSV yuklang.", reply_markup=kb)
            else:
                self.tg.send_message(chat_id, "Biroz kuting, hozir mahsulotlarni yangilayapmiz.")
            return

        # Agar telefon olinib, lokatsiya/manzil kutilayotgan bo'lsa va mijoz matn bilan manzil yozsa -> buyurtmani yakunlaymiz!
        session = self.agent.get_session(uid)
        if session.pending_lead is not None:
            self._finalize_pending_lead(uid, extra_address=text)
            session.history.append({"role": "user", "text": text})
            session.history.append({"role": "model", "text": "Bo'ldi, hammasini yozvoldim. Hozir menejerimiz tel qiladi."})
            self.tg.send_message(
                chat_id,
                "Bo'ldi, hammasini yozvoldim. Hozir menejerimiz tel qiladi.",
                reply_markup=REMOVE_KB,
            )
            return

        if not self.settings.has_gemini_keys:
            if self._is_admin(uid):
                self.tg.send_message(chat_id, "GEMINI_API_KEY_1..6 hali kiritilmagan!")
            else:
                self.tg.send_message(chat_id, "Hozir bandroq edim, birozdan keyin yozib yuboring.")
            return

        self.tg.send_chat_action(chat_id, "typing")
        photo_sent_flag = {"sent": False}

        def _send_photo(rec: dict[str, Any]) -> bool:
            ok = self._send_single_photo(chat_id, rec)
            if ok:
                photo_sent_flag["sent"] = True
                self.tg.send_chat_action(chat_id, "typing")
                time.sleep(0.7)
            return ok

        try:
            reply = self.agent.handle_message(
                user_id=uid,
                username=username,
                tg_full_name=full_name,
                user_text=text,
                send_photo_cb=_send_photo,
                send_lead_cb=self._forward_lead,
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
                self.tg.send_message(chat_id, "Uzr, internet bir soniya uzilib qoldi, qaytadan yozib yuborasizmi?")
            return

        if not photo_sent_flag["sent"]:
            time.sleep(0.6)

        if reply.request_location:
            markup = LOCATION_KB
        elif reply.request_phone:
            markup = PHONE_KB
        elif reply.lead_saved_now:
            markup = REMOVE_KB
        else:
            markup = None

        self.tg.send_message(chat_id, reply.text, reply_markup=markup)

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
                {"command": "start", "description": "Boshlash"},
                {"command": "ping", "description": "Bot holatini tekshirish"},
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
    logger.info("=== PROTAIN SELLER BOT STARTUP (v10 | local images + gemini-3.5-flash-lite) ===")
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
