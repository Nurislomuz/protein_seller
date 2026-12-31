from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from config import Settings
from csv_catalog import UniversalCSVCatalog
from store_profile import StoreProfile, StoreProfileManager
from text_utils import clean_human_text, clean_phone_number, format_price, normalize_text, parse_number
from tg_api import build_ssl_context, prefer_ipv4

logger = logging.getLogger(__name__)

SendPhotoCallback = Callable[[dict[str, Any]], bool]
SendLeadCallback = Callable[[dict[str, Any]], bool]

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

PLACEHOLDER_NAMES = {
    "", "noma'lum", "nomalum", "unknown", "ko'rsatilmagan", "korsatilmagan",
    "mijoz", "client", "none", "null", "-",
}


TOOLS_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "get_catalog_overview",
        "description": "Yuklangan CSV fayllar, ustunlar va mahsulotlar sonini ko'rish uchun chaqir.",
    },
    {
        "name": "search_catalog",
        "description": (
            "Yuklangan CSV fayllardan mijoz talabiga mos mahsulotlarni qidiradi. "
            "Mijoz biror mahsulot yoki maqsad aytsa ALBATTA shu funksiyani chaqir."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "dataset": {"type": "STRING", "description": "CSV fayl nomi (ixtiyoriy)"},
                "query": {"type": "STRING", "description": "Erkin qidiruv kalit so'zlari"},
                "filters": {
                    "type": "ARRAY",
                    "description": "Ustunlar bo'yicha aniq filtrlar",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "column": {"type": "STRING", "description": "CSV ustun nomi"},
                            "value": {"type": "STRING", "description": "Qidirilayotgan qiymat"},
                        },
                        "required": ["column", "value"],
                    },
                },
                "min_price": {"type": "NUMBER", "description": "Minimal narx"},
                "max_price": {"type": "NUMBER", "description": "Maksimal narx"},
                "sort_by": {"type": "STRING", "description": "Saralash ustuni nomi"},
                "sort_order": {"type": "STRING", "description": "asc yoki desc"},
                "limit": {"type": "INTEGER", "description": "Natijalar soni (odatda 3)"},
            },
        },
    },
    {
        "name": "send_product_photo",
        "description": (
            "Tanlangan BITTA mahsulotning toza rasmini yuboradi (izohsiz). "
            "Mijozga bitta mahsulot tavsiya qilayotganingda ALBATTA chaqir."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "record_id": {"type": "STRING", "description": "search_catalog qaytargan record_id"},
            },
            "required": ["record_id"],
        },
    },
    {
        "name": "add_to_cart",
        "description": (
            "Mijoz aytgan yoki ma'qullagan mahsulotni savatga qo'shadi. "
            "Mijoz biror mahsulotni olmoqchi ekanini aytsa yoki 'savatga qo'sh' desa ALBATTA chaqir."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "record_id": {"type": "STRING", "description": "search_catalog qaytargan mahsulot record_id si"},
                "quantity": {"type": "INTEGER", "description": "Soni (standart 1)"},
            },
            "required": ["record_id"],
        },
    },
    {
        "name": "remove_from_cart",
        "description": "Mijoz so'ragan mahsulotni savatdan olib tashlaydi yoki sonini kamaytiradi.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "record_id": {"type": "STRING", "description": "Savatdan olib tashlanadigan mahsulot record_id si"},
                "quantity": {"type": "INTEGER", "description": "Nechta olib tashlash (0 yoki bo'sh bo'lsa butunlay o'chiradi)"},
            },
            "required": ["record_id"],
        },
    },
    {
        "name": "get_cart",
        "description": "Mijoz savatidagi barcha mahsulotlar nomi, soni, narxi va umumiy narxini ko'rish uchun chaqir.",
    },
    {
        "name": "clear_cart",
        "description": "Mijoz savatini butunlay tozalaydi.",
    },
    {
        "name": "start_checkout",
        "description": (
            "Mijoz buyurtmani rasmiylashtirishga tayyor bo'lganda ('buyurtma beraman', 'rasmiylashtiring', 'yetarli, olaman') "
            "DARHOL shu funksiyani chaqir. Agar mijoz suhbatda telefon raqami yoki manzilini allaqachon yozgan bo'lsa, ularni ham birga uzat."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "phone": {"type": "STRING", "description": "Mijoz yozgan telefon raqami (agar aytgan bo'lsa)"},
                "address": {"type": "STRING", "description": "Mijoz yozgan manzil (agar aytgan bo'lsa)"},
            },
        },
    },
]


def build_dynamic_system_prompt(profile: StoreProfile, schema_overview: str) -> str:
    core_instructions = profile.custom_prompt.strip()
    if not core_instructions:
        core_instructions = f"""Sen "{profile.store_name}" do'konining Telegramdagi jonli odam sotuvchisisan.
- Juda qisqa, sodda va tirik odamdek yoz (1-2 gap).
- Mijozni 2 ta mahsulot orasida o'ylantirma — eng mos BITTA variantni o'zing tanlab ber va savdoni tez yop.
- Narxni faqat mijoz so'raganda ayt ({profile.currency})."""

    return f"""=== DO'KON EGASINING ASOSIY PROMPTI (SHUNGA 100% AMAL QIL) ===
{core_instructions}

=== TEXNIK VA XAVFSIZLIK QOIDALARI (BUZILMASIN) ===
1. FAQAT VA FAQAT `search_catalog` qaytargan CSV mahsulotlari haqida gapir. CSV da yo'q mahsulot, narx yoki xususiyatni hech qachon o'ylab topma.
2. Mijozga hech qachon texnik kodlarni (`sku`, `record_id`, `barcode`, `kalit_sozlar`, `qoldiq`), Markdown (`**`, `` ` ``, `#`) yoki shablon kartochkalarni (`|`) yozma — oddiy Telegram chat xabari sifatida yoz.
3. Mijozga biror mahsulotni birinchi marta tavsiya qilayotganingda ALBATTA `send_product_photo` bilan o'sha 1 ta mahsulotning rasmini yubor, keyin 1-2 gap yoz.
4. Savatni FAQAT mijoz bilan suhbat orqali boshqar (tugmalar yo'q):
   - Mahsulotni birinchi marta tavsiya qilayotganingda mijoz hali rozi bo'lmasdan `add_to_cart` ni CHAQIRMA! Avval rasmini yuborib, hurmat bilan "Shuni savatga qo'shaymi?" deb so'ra.
   - Mijoz "ha", "qo'shing", "olaman", "2 ta qiling" desa DARHOL `add_to_cart` ni chaqir.
   - Mijoz "1 tasini ayiring", "olib tashlang", "kerak emas" desa DARHOL `remove_from_cart` (`quantity=1` ayirish uchun, `quantity=0` butunlay o'chirish uchun) chaqir; "hammasini tozalang" desa `clear_cart` chaqir.
   - Har safar savat o'zgarganda tizim sening xabaringdan AVVAL aniq Savat kartochkasini (nomi, soni, narxi va umumiy narxi bilan) o'zi chiqaradi, sen esa uning ketidan qisqa va hurmatli suhbatni davom ettir.
5. Mijoz "shuni o'zi yetadi", "yetarli", "bo'ldi", "boshqa kerak emas", "buyurtma beraman", "rasmiylashtiring" desa DARHOL `start_checkout` funksiyasini chaqir. HECH QACHON matn ichida funksiya nomini (`start_checkout`, `add_to_cart`) yozma! Javoblar juda qisqa (1-2 gap) bo'lsin.

=== YUKLANGAN CSV KATALOG XARITASI (aniq qidiruvni `search_catalog` orqali bajar) ===
{schema_overview}
"""


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def format_prompt_analysis_message(analysis: dict[str, Any]) -> str:
    points = [str(p).strip() for p in (analysis.get("understood_points") or []) if str(p).strip()]
    unclear = [str(u).strip() for u in (analysis.get("missing_or_unclear") or []) if str(u).strip()]

    lines = ["Promptingizni o'qib chiqdim. Quyidagilarni birma-bir tushundim:\n"]
    for idx, pt in enumerate(points, start=1):
        lines.append(f"{idx}. {pt}")

    if unclear:
        lines.append("\nAniqlashtirish mumkin bo'lgan joylar:")
        for u in unclear:
            lines.append(f"- {u}")

    lines.append("\nHammasi to'g'rimi? Tasdiqlasangiz saqlayman.")
    return "\n".join(lines)


class GeminiAPIError(RuntimeError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"Gemini API {code}: {message}")
        self.code = code
        self.message = message


@dataclass
class KeySlot:
    slot_num: int
    env_name: str
    api_key: str
    disabled_until: float = 0.0
    disabled_permanent: bool = False
    last_status: str = "Tayyor"
    last_model: str = ""
    success_count: int = 0
    error_count: int = 0
    model_cooldowns: dict[str, float] = field(default_factory=dict)

    @property
    def masked(self) -> str:
        return f"...{self.api_key[-4:]}" if len(self.api_key) >= 4 else "****"

    def is_model_ready(self, model_name: str, now: float) -> bool:
        if self.disabled_permanent or self.disabled_until > now:
            return False
        return self.model_cooldowns.get(model_name, 0.0) <= now

    def status_summary(self, now: float) -> str:
        if self.disabled_permanent:
            return f"#{self.slot_num} ({self.env_name}, {self.masked}): O'CHIRILGAN ({self.last_status})"
        if self.disabled_until > now:
            rem = int(self.disabled_until - now)
            return f"#{self.slot_num} ({self.env_name}, {self.masked}): PAUZA {rem}s ({self.last_status})"
        return f"#{self.slot_num} ({self.env_name}, {self.masked}): {self.last_status} [ok:{self.success_count}]"


@dataclass
class UserSession:
    history: list[dict[str, str]] = field(default_factory=list)
    last_shown_ids: list[str] = field(default_factory=list)
    sent_photo_ids: set[str] = field(default_factory=set)
    cart: dict[str, int] = field(default_factory=dict)
    pending_lead: dict[str, Any] | None = None
    last_location: dict[str, Any] | None = None
    lead_saved: bool = False


@dataclass
class AgentReply:
    text: str
    request_phone: bool = False
    request_location: bool = False
    lead_saved_now: bool = False
    trigger_checkout: bool = False
    checkout_phone: str = ""
    checkout_address: str = ""
    cart_changed: bool = False
    show_cart: bool = False
    used_model: str = ""
    used_key_slot: int = 0


class UniversalGeminiSalesAgent:
    def __init__(
        self,
        settings: Settings,
        catalog: UniversalCSVCatalog,
        profile_mgr: StoreProfileManager,
        order_store: Any | None = None,
    ) -> None:
        prefer_ipv4()
        self.settings = settings
        self.catalog = catalog
        self.profile_mgr = profile_mgr
        self.order_store = order_store
        self.ssl_ctx = build_ssl_context()
        self._lock = threading.Lock()
        self.sessions: dict[int, UserSession] = {}

        self.key_slots: list[KeySlot] = [
            KeySlot(slot_num=i, env_name=label, api_key=secret)
            for i, (label, secret) in enumerate(settings.gemini_api_keys, start=1)
        ]
        self.active_key_idx: int = 0
        self.active_model: str = settings.primary_model
        self._unavailable_models: set[str] = set()

    def reset_session(self, user_id: int) -> None:
        with self._lock:
            old = self.sessions.pop(user_id, None)
            if old and self.order_store is not None:
                self.order_store.set_cart(user_id, old.cart)

    def reset_all_sessions(self) -> None:
        with self._lock:
            self.sessions.clear()

    def reset_key_cooldowns(self) -> None:
        self._unavailable_models.clear()
        with self._lock:
            for slot in self.key_slots:
                slot.disabled_permanent = False
                slot.disabled_until = 0.0
                slot.model_cooldowns.clear()
                slot.last_status = "Tayyor"


    def get_session(self, user_id: int) -> UserSession:
        with self._lock:
            if user_id not in self.sessions:
                sess = UserSession()
                if self.order_store is not None:
                    sess.cart = self.order_store.get_cart(user_id)
                self.sessions[user_id] = sess
            return self.sessions[user_id]

    def _persist_cart(self, user_id: int, cart: dict[str, int]) -> None:
        if self.order_store is not None:
            self.order_store.set_cart(user_id, cart)

    def get_cart_summary(self, user_id: int, currency: str | None = None) -> dict[str, Any]:
        session = self.get_session(user_id)
        cur = currency or self.profile_mgr.get().currency
        items: list[dict[str, Any]] = []
        lead_lines: list[str] = []
        display_lines: list[str] = []
        total_sum = 0.0
        total_qty = 0

        for rid, qty in list(session.cart.items()):
            if qty <= 0:
                session.cart.pop(rid, None)
                continue
            recs = self.catalog.get_records_by_ids([rid])
            if not recs:
                session.cart.pop(rid, None)
                continue
            rec = recs[0]
            unit_price = parse_number(rec.get("price_raw")) or 0.0
            line_total = unit_price * qty
            total_sum += line_total
            total_qty += qty

            title = str(rec.get("title") or "").strip()
            specs = self.catalog._extract_short_specs(rec, title, max_specs=2)
            label = f"{title} ({', '.join(specs)})" if specs else title
            unit_str = format_price(unit_price, cur) if unit_price > 0 else "kelishiladi"
            line_str = format_price(line_total, cur) if line_total > 0 else "kelishiladi"

            if qty > 1:
                row_text = f"{len(items) + 1}. {label} x {qty} ta — {line_str}"
                lead_lines.append(f"{label} x {qty} ta — {line_str}")
            else:
                row_text = f"{len(items) + 1}. {label} — {unit_str}"
                lead_lines.append(f"{label} — {unit_str}")

            display_lines.append(row_text)
            items.append(
                {
                    "record_id": rid,
                    "title": title,
                    "label": label,
                    "quantity": qty,
                    "unit_price": unit_price,
                    "unit_price_text": unit_str,
                    "line_total": line_total,
                    "line_total_text": line_str,
                }
            )

        total_text = format_price(total_sum, cur) if total_sum > 0 else f"0 {cur}"
        if items:
            formatted_text = "Savat:\n" + "\n".join(display_lines) + f"\n\nJami: {total_text}"
        else:
            formatted_text = "Savatingiz hozircha bo'sh."

        return {
            "empty": len(items) == 0,
            "count": len(items),
            "total_quantity": total_qty,
            "items": items,
            "lead_lines": lead_lines,
            "total_sum": total_sum,
            "total_text": total_text,
            "currency": cur,
            "formatted_text": formatted_text,
        }

    def add_to_cart(self, user_id: int, record_id: str, quantity: int = 1) -> tuple[bool, str, dict[str, Any]]:
        qty = max(1, min(int(quantity or 1), 20))
        recs = self.catalog.get_records_by_ids([record_id])
        if not recs:
            return False, "Mahsulot topilmadi.", self.get_cart_summary(user_id)
        rec = recs[0]
        actual_rid = rec["record_id"]
        session = self.get_session(user_id)
        session.cart[actual_rid] = session.cart.get(actual_rid, 0) + qty
        self._persist_cart(user_id, session.cart)
        if actual_rid not in session.last_shown_ids:
            session.last_shown_ids.append(actual_rid)
        return True, str(rec.get("title") or actual_rid), self.get_cart_summary(user_id)

    def remove_from_cart(self, user_id: int, record_id: str, quantity: int = 0) -> tuple[bool, dict[str, Any]]:
        session = self.get_session(user_id)
        target_rid = record_id if record_id in session.cart else ""
        if not target_rid and record_id:
            # Agar AI record_id o'rniga mahsulot nomini yozib yuborsa, savat ichidan mosini topamiz
            needle = normalize_text(record_id)
            for rid in list(session.cart.keys()):
                recs = self.catalog.get_records_by_ids([rid])
                if recs:
                    blob = normalize_text(f"{recs[0].get('title', '')} {recs[0].get('brand', '')} {recs[0].get('sku', '')}")
                    if needle and (needle in blob or any(w in blob for w in needle.split() if len(w) >= 3)):
                        target_rid = rid
                        break
        if not target_rid or target_rid not in session.cart:
            return False, self.get_cart_summary(user_id)
        q = int(quantity or 0)
        if q <= 0 or session.cart[target_rid] <= q:
            session.cart.pop(target_rid, None)
        else:
            session.cart[target_rid] -= q
        self._persist_cart(user_id, session.cart)
        return True, self.get_cart_summary(user_id)

    def clear_cart(self, user_id: int) -> dict[str, Any]:
        session = self.get_session(user_id)
        session.cart.clear()
        self._persist_cart(user_id, session.cart)
        return self.get_cart_summary(user_id)

    def get_active_key_label(self) -> str:
        if not self.key_slots:
            return "KIRITILMAGAN!"
        slot = self.key_slots[self.active_key_idx % len(self.key_slots)]
        return f"#{slot.slot_num} ({slot.masked}) / jami {len(self.key_slots)} ta"

    def get_keys_report(self) -> str:
        if not self.key_slots:
            return "Birorta ham GEMINI_API_KEY kiritilmagan!"
        now = time.time()
        lines = [f"API KALITLAR HOLATI ({len(self.key_slots)} ta):"]
        for slot in self.key_slots:
            marker = "->" if (slot.slot_num - 1) == self.active_key_idx else "  "
            lines.append(f"{marker} {slot.status_summary(now)}")
        return "\n".join(lines)

    def _post_generate(self, api_key: str, model_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        safe_model = model_name.replace("models/", "").strip()
        url = f"{GEMINI_BASE_URL}/models/{urllib.parse.quote(safe_model)}:generateContent"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25, context=self.ssl_ctx) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
                parsed = json.loads(err_body)
                msg = str((parsed.get("error") or {}).get("message") or err_body)
            except Exception:
                msg = err_body or str(exc)
            raise GeminiAPIError(exc.code, msg) from exc

    def _ordered_key_indices(self) -> list[int]:
        """Joriy faol kalitdan boshlab ketma-ket 1 -> 2 -> 3 -> 4 -> 5 -> 6 tartibida indekslarni qaytaradi."""
        n = len(self.key_slots)
        if n == 0:
            return []
        start = self.active_key_idx % n
        return [(start + offset) % n for offset in range(n)]

    def _mark_key_error(self, slot: KeySlot, model_name: str, exc: GeminiAPIError) -> None:
        now = time.time()
        slot.error_count += 1
        msg_low = exc.message.lower()

        if exc.code in {401, 403} or (exc.code == 400 and ("api key" in msg_low or "invalid" in msg_low)):
            slot.disabled_permanent = True
            slot.last_status = f"Xato {exc.code}"
            logger.warning("Key #%s (%s) o'chirildi (%s): %s", slot.slot_num, slot.masked, exc.code, exc.message[:120])
            return

        if exc.code == 429:
            is_daily = any(w in msg_low for w in ("per day", "daily", "rpd", "exceeded your current quota"))
            cd = 600.0 if is_daily else 65.0
            slot.model_cooldowns[model_name] = now + cd
            slot.last_status = "Limit 429 (kunlik)" if is_daily else "Limit 429 (65s)"
            logger.warning(
                "Key #%s (%s) | %s limit tugadi (429, %ss pauza). Keyingi API kalitga o'tilmoqda...",
                slot.slot_num, slot.masked, model_name, int(cd),
            )
            return

        if exc.code in {500, 502, 503, 504}:
            slot.model_cooldowns[model_name] = now + 20.0
            slot.last_status = f"Server {exc.code} (20s)"
            logger.warning(
                "Key #%s (%s) | %s server band (%s). Keyingi API kalitga o'tilmoqda...",
                slot.slot_num, slot.masked, model_name, exc.code,
            )
            return

        if exc.code == 404:
            slot.model_cooldowns[model_name] = now + 60.0
            slot.last_status = f"Model 404 ({model_name})"
            logger.warning("Key #%s (%s) | '%s' 404 xatosi berdi.", slot.slot_num, slot.masked, model_name)
            return

        slot.last_status = f"Xato {exc.code}"

    def _ordered_models(self) -> list[str]:
        all_models = list(self.settings.gemini_models) or [self.active_model]
        ordered: list[str] = []
        if self.active_model in all_models and self.active_model not in self._unavailable_models:
            ordered.append(self.active_model)
        for m in all_models:
            if m not in ordered and m not in self._unavailable_models:
                ordered.append(m)
        if not ordered:
            # Barcha modellar 404 belgilangan bo'lsa, qayta urinish uchun tozalaymiz
            self._unavailable_models.clear()
            ordered = all_models
        return ordered

    def _generate_with_failover(self, payload: dict[str, Any]) -> tuple[dict[str, Any], str, int]:
        """
        Avval joriy faol modelda barcha 1..6 API kalitlarni sinaydi.
        Agar model 404 (mavjud emas) bersa darhol keyingi zaxira modelga o'tadi.
        Agar barcha kalitlar 429/503/timeout bersa ham keyingi zaxira modelga o'tadi.
        """
        if not self.key_slots:
            raise GeminiAPIError(401, "Birorta ham GEMINI_API_KEY sozlanmagan")

        now = time.time()
        key_order = self._ordered_key_indices()
        last_exc: Exception | None = None

        for model_name in self._ordered_models():
            model_404 = False
            for k_idx in key_order:
                slot = self.key_slots[k_idx]
                if not slot.is_model_ready(model_name, now):
                    continue
                try:
                    resp = self._post_generate(slot.api_key, model_name, payload)
                    slot.success_count += 1
                    slot.last_status = f"OK ({model_name})"
                    slot.last_model = model_name
                    self.active_key_idx = k_idx
                    self.active_model = model_name
                    return resp, model_name, slot.slot_num
                except GeminiAPIError as exc:
                    last_exc = exc
                    self._mark_key_error(slot, model_name, exc)
                    if exc.code == 404:
                        self._unavailable_models.add(model_name)
                        model_404 = True
                        logger.warning("Model '%s' 404 berdi — keyingi zaxira modelga o'tilmoqda.", model_name)
                        break
                    if exc.code in {401, 403, 429, 500, 502, 503, 504} or (
                        exc.code == 400 and ("api key" in exc.message.lower() or "invalid" in exc.message.lower())
                    ):
                        continue
                    raise
                except Exception as exc:
                    last_exc = exc
                    slot.error_count += 1
                    slot.last_status = "Tarmoq xatosi"
                    logger.warning("Key #%s (%s) | %s tarmoq xatosi: %s", slot.slot_num, slot.masked, model_name, exc)
                    continue
            if model_404:
                continue

        # Oxirgi urinish: eng kam pauza qolgan kalit + birinchi mavjud model
        non_perm = [s for s in self.key_slots if not s.disabled_permanent]
        if non_perm:
            for model_name in self._ordered_models():
                best_slot = min(non_perm, key=lambda s: s.model_cooldowns.get(model_name, 0.0))
                if best_slot.model_cooldowns.get(model_name, 0.0) > now:
                    try:
                        resp = self._post_generate(best_slot.api_key, model_name, payload)
                        best_slot.success_count += 1
                        best_slot.model_cooldowns.pop(model_name, None)
                        best_slot.last_status = f"OK ({model_name})"
                        best_slot.last_model = model_name
                        self.active_key_idx = best_slot.slot_num - 1
                        self.active_model = model_name
                        return resp, model_name, best_slot.slot_num
                    except Exception as exc:
                        last_exc = exc

        if last_exc is not None:
            raise last_exc
        raise GeminiAPIError(429, "Barcha API kalitlar va modellar band yoki limitga yetgan.")

    def test_all_keys(self) -> str:
        """Barcha 1..6 API kalitlarni faqat gemini-3.8-flash modelida jonli tekshiradi."""
        if not self.key_slots:
            return "Birorta ham GEMINI_API_KEY kiritilmagan!"

        self.reset_key_cooldowns()
        model_name = self.active_model
        probe_payload = {
            "contents": [{"role": "user", "parts": [{"text": "Faqat OK de."}]}],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 10},
        }

        lines = [f"BARCHA API KALITLAR TESTI ({len(self.key_slots)} ta | Model: {model_name}):\n"]
        ok_count = 0
        for idx, slot in enumerate(self.key_slots):
            try:
                self._post_generate(slot.api_key, model_name, probe_payload)
                slot.last_status = f"OK ({model_name})"
                slot.last_model = model_name
                slot.success_count += 1
                if ok_count == 0:
                    self.active_key_idx = idx
                ok_count += 1
                lines.append(f"#{slot.slot_num} ({slot.env_name}, {slot.masked}): ISHLAYAPTI")
            except GeminiAPIError as exc:
                self._mark_key_error(slot, model_name, exc)
                lines.append(f"#{slot.slot_num} ({slot.env_name}, {slot.masked}): XATO ({exc.code}: {exc.message[:70]})")
            except Exception as exc:
                lines.append(f"#{slot.slot_num} ({slot.env_name}, {slot.masked}): XATO ({str(exc)[:70]})")

        lines.append(f"\nJami ishlayotgan kalitlar: {ok_count} / {len(self.key_slots)}")
        return "\n".join(lines)

    def analyze_admin_prompt(self, raw_prompt: str) -> dict[str, Any]:
        schema_overview = self.catalog.build_schema_overview()
        auditor_instruction = (
            "Sen do'kon admini kiritgan Telegram savdo boti promptini tahlil qiluvchi yordamchisan. "
            "Admin yuborgan promptni boshidan oxirigacha sinchiklab o'qi va FAQAT quyidagi JSON formatida javob qaytar:\n"
            "{\n"
            '  "store_name": "promptdagi do\'kon nomi (topilmasa Online Do\'kon)",\n'
            '  "currency": "so\'m yoki $ yoki rubl (topilmasa so\'m)",\n'
            '  "price_policy": "always | ask_first | custom",\n'
            '  "lead_fields": "mijozdan olinadigan ma\'lumotlar qisqacha",\n'
            '  "understood_points": [\n'
            '    "Har bir qoida, uslub, cheklov, yetkazib berish, to\'lov, tavsiya strategiyasi, taqiq, buyurtma yopish va maxsus holatni o\'zbek lotin yozuvida ALOHIDA-ALOHIDA punkt qilib yoz."\n'
            "  ],\n"
            '  "missing_or_unclear": [\n'
            '    "Agar promptda muhim narsa aytilmagan yoki zid bo\'lsa qisqa yoz (bo\'lmasa [] qoldir)."\n'
            "  ]\n"
            "}\n"
        )
        user_content = (
            f"=== ADMIN PROMPTI ===\n{raw_prompt.strip()}\n\n"
            f"=== HOZIRGI CSV KATALOG ===\n{schema_overview}"
        )
        payload_json = {
            "systemInstruction": {"parts": [{"text": auditor_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": user_content}]}],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 4096,
                "responseMimeType": "application/json",
            },
        }
        try:
            resp, _, _ = self._generate_with_failover(payload_json)
        except GeminiAPIError as exc:
            if exc.code == 400:
                payload_json["generationConfig"].pop("responseMimeType", None)
                resp, _, _ = self._generate_with_failover(payload_json)
            else:
                raise

        raw_text = self._extract_text(resp)
        parsed = _extract_json_object(raw_text)
        if not parsed:
            return {
                "store_name": self.profile_mgr.get().store_name or "Online Do'kon",
                "currency": self.profile_mgr.get().currency or "so'm",
                "price_policy": "custom",
                "lead_fields": self.profile_mgr.get().lead_fields or "Ism, telefon raqam va lokatsiya/manzil",
                "understood_points": [ln.strip(" -•*") for ln in raw_text.splitlines() if ln.strip()],
                "missing_or_unclear": [],
            }

        policy = str(parsed.get("price_policy") or "custom").strip().lower()
        if policy not in {"always", "ask_first", "custom"}:
            policy = "custom"

        return {
            "store_name": str(parsed.get("store_name") or "Online Do'kon").strip()[:80],
            "currency": str(parsed.get("currency") or "so'm").strip()[:20],
            "price_policy": policy,
            "lead_fields": str(parsed.get("lead_fields") or "Ism, telefon raqam va lokatsiya/manzil").strip()[:120],
            "understood_points": [str(x).strip() for x in (parsed.get("understood_points") or []) if str(x).strip()],
            "missing_or_unclear": [str(x).strip() for x in (parsed.get("missing_or_unclear") or []) if str(x).strip()],
        }

    @staticmethod
    def _extract_function_calls(resp: dict[str, Any]) -> list[dict[str, Any]]:
        candidates = resp.get("candidates") or []
        if not candidates:
            return []
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        return [p["functionCall"] for p in parts if isinstance(p, dict) and "functionCall" in p]

    @staticmethod
    def _extract_text(resp: dict[str, Any]) -> str:
        candidates = resp.get("candidates") or []
        if not candidates:
            return ""
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        texts = []
        for part in parts:
            if not isinstance(part, dict) or part.get("thought"):
                continue
            if part.get("text"):
                texts.append(str(part["text"]))
        return "".join(texts).strip()

    @staticmethod
    def _pick_mentioned_record_id(reply_text: str, candidates: list[dict[str, Any]]) -> str | None:
        """Agar AI search_catalog qilib tovar nomini yozsa-yu, send_product_photo ni unutsa, o'sha tovarni aniqlaydi."""
        reply_norm = normalize_text(reply_text)
        if not reply_norm or not candidates:
            return None
        best_id: str | None = None
        best_score = 0
        for item in candidates:
            title_tokens = [t for t in normalize_text(item.get("title") or "").split() if len(t) >= 3]
            if not title_tokens:
                continue
            hits = sum(1 for t in title_tokens if t in reply_norm)
            if hits >= 2 or (len(title_tokens) == 1 and hits == 1):
                if hits > best_score:
                    best_score = hits
                    best_id = item["record_id"]
        return best_id

    def handle_message(
        self,
        user_id: int,
        username: str | None,
        tg_full_name: str,
        user_text: str,
        send_photo_cb: SendPhotoCallback,
        send_lead_cb: SendLeadCallback,
        show_cart_cb: Callable[[], None] | None = None,
    ) -> AgentReply:
        profile = self.profile_mgr.get()
        schema_overview = self.catalog.build_schema_overview()
        system_prompt = build_dynamic_system_prompt(profile, schema_overview)
        session = self.get_session(user_id)

        # 1. Qayta zakaz uchun mijozning saqlangan raqami va manzilini eslatib qo'yamiz
        saved_cust = self.catalog.get_customer_profile(user_id)
        if saved_cust.get("phone"):
            if not session.last_location and isinstance(saved_cust.get("location"), dict):
                session.last_location = saved_cust["location"]
            addr_hint = saved_cust.get("address") or (
                "avvalgi GPS lokatsiya" if isinstance(saved_cust.get("location"), dict) else ""
            )
            system_prompt += (
                f"\n\nSAQLANGAN MIJOZ MA'LUMOTI (QAYTA SO'RAMA, FAQAT TASDIQLAT!): "
                f"Telefon: {saved_cust['phone']}"
                + (f" | Manzil: {addr_hint}" if addr_hint else "")
                + ". Agar mijoz yangi zakaz qilmoqchi bo'lsa: 'Oldin shu raqam va manzilizga zakaz qiludiz, yana shu ma'lumotlar bo'yicha rasmiylashtiraymi?' deb so'ra."
            )

        # 2. Rasmi allaqachon yuborilgan mahsulotlarni aniq belgilash (QAYTA YUBORMA!)
        if session.sent_photo_ids:
            sent_recs = self.catalog.get_records_by_ids(sorted(session.sent_photo_ids))
            sent_labels = [f"{r['record_id']} ({r['title']})" for r in sent_recs]
            system_prompt += (
                "\n\nRASMI ALLAQACHON YUBORILGAN MAHSULOTLAR (ULAR UCHUN send_product_photo NI QAYTA CHAQIRMA!): "
                + ", ".join(sent_labels)
                + ". Agar boshqa YANGI mahsulot (masalan kreatin/geyner/sheyker) taklif qilsang, avval search_catalog chaqirib o'sha YANGI mahsulotning record_id sini ol!"
            )

        if session.last_shown_ids:
            shown_recs = self.catalog.get_records_by_ids(session.last_shown_ids[-4:])
            shown_labels = [f"{r['record_id']} ({r['title']})" for r in shown_recs]
            system_prompt += "\nMuhokama qilinayotgan mahsulotlar: " + ", ".join(shown_labels) + "."

        cart_info = self.get_cart_summary(user_id, profile.currency)
        if not cart_info["empty"]:
            cart_compact = "; ".join(
                f"{it['record_id']} | {it['label']} x{it['quantity']} ({it['line_total_text']})"
                for it in cart_info["items"]
            )
            system_prompt += (
                f"\n\nJORIY SAVAT ({cart_info['total_quantity']} ta mahsulot): {cart_compact}. "
                f"UMUMIY NARX: {cart_info['total_text']}."
            )

        contents: list[dict[str, Any]] = [
            {"role": turn["role"], "parts": [{"text": turn["text"]}]}
            for turn in session.history[-12:]
        ]
        contents.append({"role": "user", "parts": [{"text": user_text}]})

        request_phone = False
        request_location = False
        lead_saved_now = False
        trigger_checkout = False
        checkout_phone = ""
        checkout_address = ""
        cart_changed = False
        show_cart = False
        cart_flushed_this_turn = False
        photo_sent_this_turn = False

        def _flush_cart_before_photo() -> None:
            nonlocal cart_flushed_this_turn
            if show_cart and not cart_flushed_this_turn and show_cart_cb is not None:
                show_cart_cb()
                cart_flushed_this_turn = True

        def _wrapped_send_photo(rec: dict[str, Any]) -> bool:
            _flush_cart_before_photo()
            return send_photo_cb(rec)
        searched_items_this_turn: list[dict[str, Any]] = []
        final_text = ""
        used_model = self.active_model
        used_key_slot = self.active_key_idx + 1

        for _ in range(5):
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": contents,
                "tools": [{"functionDeclarations": TOOLS_DECLARATIONS}],
                "generationConfig": {"temperature": 0.35},
            }
            resp, used_model, used_key_slot = self._generate_with_failover(payload)
            fn_calls = self._extract_function_calls(resp)
            if not fn_calls:
                raw_reply = self._extract_text(resp)
                raw_low = raw_reply.lower()
                # Xavfsizlik tarmog'i: agar AI start_checkout ni funksiyada chaqirish o'rniga matnda yozib yuborsa
                if not trigger_checkout and not self.get_cart_summary(user_id, profile.currency)["empty"]:
                    if "start_checkout" in raw_low or any(
                        p in raw_low
                        for p in (
                            "rasmiylashtirishni boshlaymiz",
                            "buyurtmani rasmiylashtiramiz",
                            "hozir rasmiylashtiramiz",
                            "rasmiylashtirishga o'tamiz",
                            "rasmiylashtirishga otamiz",
                        )
                    ):
                        trigger_checkout = True
                        final_text = ""
                        break
                final_text = clean_human_text(raw_reply)
                break

            candidates = resp.get("candidates") or []
            if candidates and candidates[0].get("content"):
                contents.append(candidates[0]["content"])

            response_parts: list[dict[str, Any]] = []
            for fc in fn_calls:
                fn_name = str(fc.get("name") or "")
                raw_args = fc.get("args") or {}
                args = raw_args if isinstance(raw_args, dict) else {}

                tool_result, req_phone, req_loc, lead_ok, sent_p, found_items = self._execute_tool(
                    fn_name=fn_name,
                    args=args,
                    profile=profile,
                    session=session,
                    user_id=user_id,
                    username=username,
                    tg_full_name=tg_full_name,
                    send_photo_cb=_wrapped_send_photo,
                    send_lead_cb=send_lead_cb,
                    photo_sent_this_turn=photo_sent_this_turn,
                )
                if fn_name in {"add_to_cart", "remove_from_cart", "clear_cart"} and (
                    tool_result.get("added") or tool_result.get("removed") or tool_result.get("cleared")
                ):
                    cart_changed = True
                    show_cart = True
                if fn_name == "get_cart":
                    show_cart = True
                if fn_name == "start_checkout" and tool_result.get("checkout_started"):
                    trigger_checkout = True
                    if tool_result.get("phone"):
                        checkout_phone = str(tool_result["phone"])
                    if tool_result.get("address"):
                        checkout_address = str(tool_result["address"])
                if req_phone:
                    request_phone = True
                if req_loc:
                    request_location = True
                if lead_ok:
                    lead_saved_now = True
                if sent_p:
                    photo_sent_this_turn = True
                if found_items:
                    searched_items_this_turn.extend(found_items)

                response_parts.append(
                    {
                        "functionResponse": {
                            "name": fn_name,
                            "response": tool_result,
                        }
                    }
                )

            contents.append({"role": "user", "parts": response_parts})

        if not final_text and not trigger_checkout:
            final_text = "Uzr, qaytadan yozib yuborasizmi?"

        # Kafolatlangan rasm yuborish: agar AI search_catalog qilib tovarni tavsiya qilsa-yu,
        # send_product_photo ni chaqirishni unutgan bo'lsa, biz o'sha tovarning rasmini o'zimiz yuboramiz!
        if searched_items_this_turn and not photo_sent_this_turn and not lead_saved_now and not request_location:
            mentioned_rid = self._pick_mentioned_record_id(final_text, searched_items_this_turn)
            if mentioned_rid and mentioned_rid not in session.sent_photo_ids:
                recs = self.catalog.get_records_by_ids([mentioned_rid])
                if recs and _wrapped_send_photo(recs[0]):
                    session.sent_photo_ids.add(mentioned_rid)
                    session.last_shown_ids = [mentioned_rid]

        session.history.append({"role": "user", "text": user_text})
        session.history.append({"role": "model", "text": final_text})
        if len(session.history) > 16:
            session.history = session.history[-16:]

        return AgentReply(
            text=final_text,
            request_phone=request_phone and not request_location and not lead_saved_now,
            request_location=request_location and not lead_saved_now,
            lead_saved_now=lead_saved_now,
            trigger_checkout=trigger_checkout,
            checkout_phone=checkout_phone,
            checkout_address=checkout_address,
            cart_changed=cart_changed and not cart_flushed_this_turn,
            show_cart=show_cart and not cart_flushed_this_turn,
            used_model=used_model,
            used_key_slot=used_key_slot,
        )

    def _resolve_customer_name(self, raw_name: Any, tg_full_name: str) -> str:
        candidate = str(raw_name or "").strip()
        if normalize_text(candidate) not in PLACEHOLDER_NAMES:
            return candidate
        tg_clean = str(tg_full_name or "").strip()
        if normalize_text(tg_clean) not in PLACEHOLDER_NAMES:
            return tg_clean
        return "Mijoz"

    def _execute_tool(
        self,
        fn_name: str,
        args: dict[str, Any],
        profile: StoreProfile,
        session: UserSession,
        user_id: int,
        username: str | None,
        tg_full_name: str,
        send_photo_cb: SendPhotoCallback,
        send_lead_cb: SendLeadCallback,
        photo_sent_this_turn: bool = False,
    ) -> tuple[dict[str, Any], bool, bool, bool, bool, list[dict[str, Any]]]:
        if fn_name == "get_catalog_overview":
            return self.catalog.get_overview_dict(), False, False, False, False, []

        if fn_name == "search_catalog":
            raw_filters = args.get("filters")
            filters = (
                [dict(item) for item in raw_filters if isinstance(item, dict)]
                if isinstance(raw_filters, list)
                else None
            )
            results = self.catalog.search_catalog(
                dataset=args.get("dataset"),
                query=args.get("query"),
                filters=filters,
                min_price=args.get("min_price"),
                max_price=args.get("max_price"),
                sort_by=args.get("sort_by"),
                sort_order=str(args.get("sort_order") or "asc"),
                limit=int(args.get("limit") or 3),
            )
            if results:
                top_rid = results[0]["record_id"]
                if top_rid not in session.last_shown_ids:
                    session.last_shown_ids.append(top_rid)
                    if len(session.last_shown_ids) > 6:
                        session.last_shown_ids = session.last_shown_ids[-6:]
            return {"found": len(results), "items": results}, False, False, False, False, results

        if fn_name == "send_product_photo":
            rid = str(args.get("record_id") or "").strip()
            records = self.catalog.get_records_by_ids([rid]) if rid else []
            if not records:
                return {"sent": False, "note": "Mahsulot topilmadi."}, False, False, False, False, []
            rec = records[0]
            actual_rid = rec["record_id"]

            # QAT'IY BLOK 1: Bu mahsulot rasmi bu mijozga allaqachon yuborilgan -> QAYTA YUBORMAYDI!
            if actual_rid in session.sent_photo_ids:
                return {
                    "sent": False,
                    "already_sent": True,
                    "note": (
                        f"'{rec['title']}' ({actual_rid}) rasmi mijozga ALLAQACHON yuborilgan, qayta yuborilmadi! "
                        "Agar boshqa YANGI mahsulot (masalan kreatin/geyner/sheyker) taklif qilayotgan bo'lsang, "
                        "AVVAL search_catalog orqali o'sha YANGI mahsulotning record_id sini topib faqat o'shani yubor. "
                        "Aks holda rasmsiz oddiy qisqa javob yoz."
                    ),
                }, False, False, False, False, []

            # QAT'IY BLOK 2: Bitta xabarda maksimal 1 ta rasm!
            if photo_sent_this_turn:
                return {
                    "sent": False,
                    "note": "Bu javobda allaqachon 1 ta rasm yuborildi. Endi faqat qisqa matn yoz.",
                }, False, False, False, False, []

            if actual_rid not in session.last_shown_ids:
                session.last_shown_ids.append(actual_rid)
                if len(session.last_shown_ids) > 6:
                    session.last_shown_ids = session.last_shown_ids[-6:]

            ok = send_photo_cb(rec)
            if ok:
                session.sent_photo_ids.add(actual_rid)
                return {
                    "sent": True,
                    "note": f"'{rec['title']}' rasmi yuborildi. Endi rasm tagidan odamdek 1-2 ta qisqa gap yoz.",
                }, False, False, False, True, []
            return {"sent": False, "note": "Rasm yuklanmadi, oddiy qisqa odamdek xabar yoz."}, False, False, False, False, []

        if fn_name == "add_to_cart":
            rid = str(args.get("record_id") or "").strip()
            qty = int(args.get("quantity") or 1)
            ok, title, cart_data = self.add_to_cart(user_id, rid, qty)
            if not ok:
                return {"added": False, "error": "Mahsulot topilmadi, avval search_catalog orqali aniq record_id ni oling."}, False, False, False, False, []
            return {
                "added": True,
                "product": title,
                "cart": cart_data,
                "instruction": (
                    "Mahsulot savatga qo'shildi — tizim sening xabaringdan AVVAL to'liq savat kartochkasini "
                    "(nomi, soni, narxi va umumiy narxi bilan) ko'rsatadi! Shuning uchun uzun ro'yxatni qayta yozma — "
                    "1 ta qisqa, hurmatli gap bilan tasdiqla va mijoz maqsadiga mos sherik mahsulotni "
                    "'Shuni ham savatga qo'shaymi?' deb muloyim taklif qil."
                ),
            }, False, False, False, False, []

        if fn_name == "remove_from_cart":
            rid = str(args.get("record_id") or "").strip()
            qty = int(args.get("quantity") or 0)
            ok, cart_data = self.remove_from_cart(user_id, rid, qty)
            return {
                "removed": ok,
                "cart": cart_data,
                "instruction": (
                    "Tizim sening xabaringdan AVVAL yangilangan savatni avtomatik ko'rsatadi. "
                    "1 ta qisqa hurmatli gap bilan olib tashlanganini bildir va boshqa nimadir kerakligini so'ra."
                ),
            }, False, False, False, False, []

        if fn_name == "get_cart":
            return {"cart": self.get_cart_summary(user_id, profile.currency)}, False, False, False, False, []

        if fn_name == "clear_cart":
            return {"cleared": True, "cart": self.clear_cart(user_id)}, False, False, False, False, []

        if fn_name == "start_checkout":
            cart_data = self.get_cart_summary(user_id, profile.currency)
            if cart_data["empty"] and session.last_shown_ids:
                self.add_to_cart(user_id, session.last_shown_ids[-1], 1)
                cart_data = self.get_cart_summary(user_id, profile.currency)
            if cart_data["empty"]:
                return {
                    "checkout_started": False,
                    "error": "Savat bo'sh. Avval qaysi mahsulotni qo'shishni aniqlang.",
                }, False, False, False, False, []
            raw_phone = str(args.get("phone") or "").strip()
            cleaned_p = clean_phone_number(raw_phone) if raw_phone else ""
            raw_addr = str(args.get("address") or "").strip()
            return {
                "checkout_started": True,
                "phone": cleaned_p,
                "address": raw_addr,
                "cart": cart_data,
                "instruction": (
                    "Buyurtma rasmiylashtirish tizimi ishga tushirildi. Mijozga 1 ta qisqa muloyim gap yoz: "
                    "'Xo'p bo'ladi, hozir buyurtmani rasmiylashtiramiz.' Telefon, manzil yoki tugma haqida o'zing yozma — tizim so'raydi."
                ),
            }, False, False, False, False, []

        if fn_name == "request_phone_button":
            return {"status": "phone_button_ready"}, True, False, False, False, []

        if fn_name == "request_location_button":
            return {"status": "location_button_ready"}, False, True, False, False, []

        if fn_name == "save_and_forward_lead":
            raw_phone = str(args.get("phone", "")).strip()
            cleaned_phone = clean_phone_number(raw_phone)
            if not cleaned_phone:
                return {"saved": False, "error": "Raqam to'liq emas, to'liq 9 raqamli telefon raqamini so'ra."}, True, False, False, False, []

            customer_name = self._resolve_customer_name(args.get("customer_name"), tg_full_name)
            raw_ids = args.get("interested_record_ids") or []
            if isinstance(raw_ids, str):
                raw_ids = [raw_ids]
            selected_product = str(args.get("selected_product") or "").strip()
            extra_info = str(args.get("extra_info") or "").strip()
            notes = str(args.get("notes") or "").strip()

            records = self.catalog.get_records_by_ids(raw_ids) if raw_ids else []
            if not records and selected_product and session.last_shown_ids:
                shown_recs = self.catalog.get_records_by_ids(session.last_shown_ids[:1])
                if shown_recs and normalize_text(shown_recs[0]["title"]) in normalize_text(selected_product):
                    records = shown_recs
            if not records and selected_product:
                matched = self.catalog.search_catalog(query=selected_product, limit=1)
                if matched:
                    records = self.catalog.get_records_by_ids([matched[0]["record_id"]])

            cart_summary = self.get_cart_summary(user_id, profile.currency)
            if not cart_summary["empty"]:
                item_lines = list(cart_summary["lead_lines"])
                total_sum = float(cart_summary["total_sum"])
            elif records:
                item_lines = [self.catalog.format_short_lead_item(rec, profile.currency) for rec in records[:6]]
                total_sum = self.catalog.calculate_records_total(records[:6])
            elif selected_product:
                item_lines = [selected_product]
                total_sum = 0.0
            elif session.last_shown_ids:
                fallback_recs = self.catalog.get_records_by_ids(session.last_shown_ids[-1:])
                item_lines = [self.catalog.format_short_lead_item(rec, profile.currency) for rec in fallback_recs]
                total_sum = self.catalog.calculate_records_total(fallback_recs)
            else:
                item_lines = []
                total_sum = 0.0

            # Qayta zakazda saqlangan manzil/lokatsiyani avtomatik tiklash
            saved_cust = self.catalog.get_customer_profile(user_id)
            effective_location = session.last_location or (
                saved_cust.get("location") if isinstance(saved_cust.get("location"), dict) else None
            )
            effective_address = extra_info or str(saved_cust.get("address") or "").strip()

            lead_payload: dict[str, Any] = {
                "tg_user_id": user_id,
                "tg_username": username,
                "customer_name": customer_name,
                "phone": cleaned_phone,
                "item_lines": item_lines,
                "total_sum": total_sum,
                "currency": profile.currency,
                "extra_info": effective_address,
                "notes": notes,
                "location": effective_location,
            }

            # Agar lokatsiya va manzil hali umuman yo'q bo'lsa -> lokatsiya tugmasini chiqaramiz!
            if not effective_location and not effective_address:
                session.pending_lead = lead_payload
                self.catalog.save_customer_profile(
                    tg_user_id=user_id,
                    customer_name=customer_name,
                    phone=cleaned_phone,
                )
                return {
                    "saved_phone": True,
                    "need_location": True,
                    "phone": cleaned_phone,
                    "instruction": (
                        "Telefon raqam saqlandi va lokatsiya tugmasi chiqarildi. "
                        "Endi mijozdan pastdagi tugma orqali lokatsiya yuborishini (yoki manzilni aniq yozib yuborishini) "
                        "1 ta qisqa Toshkentcha gapda so'ra."
                    ),
                }, False, True, False, False, []

            loc_url = (effective_location or {}).get("maps_url", "")
            self.catalog.save_customer_profile(
                tg_user_id=user_id,
                customer_name=customer_name,
                phone=cleaned_phone,
                address=effective_address,
                location=effective_location,
            )
            self.catalog.save_lead(
                tg_user_id=user_id,
                tg_username=username,
                customer_name=customer_name,
                phone=cleaned_phone,
                interested_items=item_lines,
                extra_info=effective_address,
                notes=notes,
                location_url=loc_url,
            )
            forwarded = send_lead_cb(lead_payload)
            session.pending_lead = None
            session.cart.clear()
            session.lead_saved = True
            return {"saved": True, "forwarded_to_channel": forwarded, "phone": cleaned_phone}, False, False, True, False, []

        return {"error": f"Noma'lum funksiya: {fn_name}"}, False, False, False, False, []
