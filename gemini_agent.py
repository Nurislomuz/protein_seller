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
from text_utils import clean_human_text, clean_phone_number, normalize_text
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
        "name": "request_phone_button",
        "description": "Mijozga telefon raqamini 1 bosishda yuborish tugmasini chiqaradi.",
    },
    {
        "name": "request_location_button",
        "description": "Mijozga Telegram lokatsiya yuborish tugmasini chiqaradi (buyurtma oxirida yetkazish manzilini olish uchun).",
    },
    {
        "name": "save_and_forward_lead",
        "description": (
            "Mijoz telefon raqamini bergach buyurtmani saqlaydi. "
            "Agar lokatsiya hali olinmagan bo'lsa, tizim avtomatik lokatsiya tugmasini chiqaradi. "
            "ALBATTA mijoz tanlagan mahsulotning record_id sini ber!"
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "customer_name": {"type": "STRING", "description": "Mijozning haqiqiy ismi (bilmasang bo'sh qoldir)"},
                "phone": {"type": "STRING", "description": "Mijozning telefon raqami"},
                "interested_record_ids": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "Mijoz tanlagan mahsulotning aniq record_id si",
                },
                "selected_product": {"type": "STRING", "description": "Mijoz tanlagan mahsulot qisqa nomi"},
                "extra_info": {"type": "STRING", "description": "Manzil yoki shahar (qisqa)"},
                "notes": {"type": "STRING", "description": "Ixtiyoriy juda qisqa izoh"},
            },
            "required": ["phone"],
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
4. Buyurtma uchun telefon raqam so'raganingda `request_phone_button` vositasini chaqir.
5. Mijoz telefon raqamini bergan zahoti `save_and_forward_lead` ni chaqir (`interested_record_ids` ga aynan mijoz tanlagan mahsulotning `record_id` sini ber, `notes` ni bo'sh qoldir). Agar javobda `need_location=true` qaytsa, mijozdan pastdagi tugma orqali lokatsiya yuborishini (yoki manzilni yozib yuborishini) qisqa so'ra.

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
    pending_lead: dict[str, Any] | None = None
    last_location: dict[str, Any] | None = None
    lead_saved: bool = False


@dataclass
class AgentReply:
    text: str
    request_phone: bool = False
    request_location: bool = False
    lead_saved_now: bool = False
    used_model: str = ""
    used_key_slot: int = 0


class UniversalGeminiSalesAgent:
    def __init__(
        self,
        settings: Settings,
        catalog: UniversalCSVCatalog,
        profile_mgr: StoreProfileManager,
    ) -> None:
        prefer_ipv4()
        self.settings = settings
        self.catalog = catalog
        self.profile_mgr = profile_mgr
        self.ssl_ctx = build_ssl_context()
        self._lock = threading.Lock()
        self.sessions: dict[int, UserSession] = {}

        self.key_slots: list[KeySlot] = [
            KeySlot(slot_num=i, env_name=label, api_key=secret)
            for i, (label, secret) in enumerate(settings.gemini_api_keys, start=1)
        ]
        self.active_key_idx: int = 0
        self.active_model: str = settings.primary_model

    def reset_session(self, user_id: int) -> None:
        with self._lock:
            self.sessions.pop(user_id, None)

    def reset_all_sessions(self) -> None:
        with self._lock:
            self.sessions.clear()

    def reset_key_cooldowns(self) -> None:
        with self._lock:
            for slot in self.key_slots:
                slot.disabled_permanent = False
                slot.disabled_until = 0.0
                slot.model_cooldowns.clear()
                slot.last_status = "Tayyor"


    def get_session(self, user_id: int) -> UserSession:
        with self._lock:
            if user_id not in self.sessions:
                self.sessions[user_id] = UserSession()
            return self.sessions[user_id]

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
            with urllib.request.urlopen(req, timeout=60, context=self.ssl_ctx) as resp:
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

    def _generate_with_failover(self, payload: dict[str, Any]) -> tuple[dict[str, Any], str, int]:
        """
        FAQAT bitta model (gemini-3.5-flash-lite) da ishlaydi.
        Agar joriy API kalit limiti tugasa yoki ishlamasa, avtomatik ketma-ket:
        Key #1 -> Key #2 -> Key #3 -> Key #4 -> Key #5 -> Key #6 ga o'tadi.
        Boshqa modellarga HECH QACHON sakramaydi.
        """
        if not self.key_slots:
            raise GeminiAPIError(401, "Birorta ham GEMINI_API_KEY sozlanmagan")

        now = time.time()
        model_name = self.active_model
        key_order = self._ordered_key_indices()
        last_exc: Exception | None = None

        # 1. Faol kalitdan boshlab barcha tayyor (pauzada bo'lmagan) kalitlarni tartib bilan sinaymiz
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
                return resp, model_name, slot.slot_num
            except GeminiAPIError as exc:
                last_exc = exc
                self._mark_key_error(slot, model_name, exc)
                if exc.code in {401, 403, 404, 429, 500, 502, 503, 504} or (
                    exc.code == 400 and ("api key" in exc.message.lower() or "invalid" in exc.message.lower())
                ):
                    continue
                raise
            except Exception as exc:
                last_exc = exc
                slot.error_count += 1
                slot.last_status = "Tarmoq xatosi"
                logger.warning("Key #%s (%s) tarmoq xatosi: %s", slot.slot_num, slot.masked, exc)
                continue

        # 2. Agar barcha kalitlar vaqtincha pauzada bo'lsa, eng kam pauza qolgan kalitni oxirgi marta sinab ko'ramiz
        non_perm = [s for s in self.key_slots if not s.disabled_permanent]
        if non_perm:
            best_slot = min(non_perm, key=lambda s: s.model_cooldowns.get(model_name, 0.0))
            if best_slot.model_cooldowns.get(model_name, 0.0) > now:
                try:
                    resp = self._post_generate(best_slot.api_key, model_name, payload)
                    best_slot.success_count += 1
                    best_slot.model_cooldowns.pop(model_name, None)
                    best_slot.last_status = f"OK ({model_name})"
                    best_slot.last_model = model_name
                    self.active_key_idx = best_slot.slot_num - 1
                    return resp, model_name, best_slot.slot_num
                except Exception as exc:
                    last_exc = exc

        if last_exc is not None:
            raise last_exc
        raise GeminiAPIError(429, f"Barcha API kalitlar ({model_name}) limitga yetgan yoki bloklangan.")

    def test_all_keys(self) -> str:
        """Barcha 1..6 API kalitlarni faqat gemini-3.5-flash-lite modelida jonli tekshiradi."""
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
        return "\n".join(texts).strip()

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
    ) -> AgentReply:
        profile = self.profile_mgr.get()
        schema_overview = self.catalog.build_schema_overview()
        system_prompt = build_dynamic_system_prompt(profile, schema_overview)
        session = self.get_session(user_id)

        if session.last_shown_ids:
            system_prompt += f"\n\nOxirgi tanlangan mahsulot ID si: {', '.join(session.last_shown_ids)}."

        contents: list[dict[str, Any]] = [
            {"role": turn["role"], "parts": [{"text": turn["text"]}]}
            for turn in session.history[-12:]
        ]
        contents.append({"role": "user", "parts": [{"text": user_text}]})

        request_phone = False
        request_location = False
        lead_saved_now = False
        photo_sent_this_turn = False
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
                final_text = clean_human_text(self._extract_text(resp))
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
                    send_photo_cb=send_photo_cb,
                    send_lead_cb=send_lead_cb,
                )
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

        if not final_text:
            final_text = "Uzr, yaxshi tushunolmadim, yana bir marta yozib yuborasizmi?"

        # Kafolatlangan rasm yuborish: agar AI search_catalog qilib tovarni tavsiya qilsa-yu,
        # send_product_photo ni chaqirishni unutgan bo'lsa, biz o'sha tovarning rasmini o'zimiz yuboramiz!
        if searched_items_this_turn and not photo_sent_this_turn and not lead_saved_now and not request_location:
            mentioned_rid = self._pick_mentioned_record_id(final_text, searched_items_this_turn)
            if mentioned_rid and mentioned_rid not in session.sent_photo_ids:
                recs = self.catalog.get_records_by_ids([mentioned_rid])
                if recs and send_photo_cb(recs[0]):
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
                session.last_shown_ids = [results[0]["record_id"]]
            return {"found": len(results), "items": results}, False, False, False, False, results

        if fn_name == "send_product_photo":
            rid = str(args.get("record_id") or "").strip()
            records = self.catalog.get_records_by_ids([rid]) if rid else []
            if not records:
                return {"sent": False, "note": "Mahsulot topilmadi."}, False, False, False, False, []
            rec = records[0]
            session.last_shown_ids = [rec["record_id"]]
            ok = send_photo_cb(rec)
            if ok:
                session.sent_photo_ids.add(rec["record_id"])
                return {
                    "sent": True,
                    "note": "Rasm yuborildi. Endi rasm tagidan odamdek 1-2 ta qisqa gap yoz.",
                }, False, False, False, True, []
            return {"sent": False, "note": "Rasm yuklanmadi, oddiy qisqa odamdek xabar yoz."}, False, False, False, False, []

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

            if records:
                item_lines = [self.catalog.format_short_lead_item(rec, profile.currency) for rec in records[:2]]
            elif selected_product:
                item_lines = [selected_product]
            elif session.last_shown_ids:
                fallback_recs = self.catalog.get_records_by_ids(session.last_shown_ids[:1])
                item_lines = [self.catalog.format_short_lead_item(rec, profile.currency) for rec in fallback_recs]
            else:
                item_lines = []

            lead_payload: dict[str, Any] = {
                "tg_user_id": user_id,
                "tg_username": username,
                "customer_name": customer_name,
                "phone": cleaned_phone,
                "item_lines": item_lines,
                "extra_info": extra_info,
                "notes": notes,
                "location": session.last_location,
            }

            # Agar lokatsiya hali olinmagan bo'lsa -> avval leads.csv ga zaxira saqlaymiz va lokatsiya tugmasini chiqaramiz!
            if not session.last_location:
                session.pending_lead = lead_payload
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

            loc_url = (session.last_location or {}).get("maps_url", "")
            self.catalog.save_lead(
                tg_user_id=user_id,
                tg_username=username,
                customer_name=customer_name,
                phone=cleaned_phone,
                interested_items=item_lines,
                extra_info=extra_info,
                notes=notes,
                location_url=loc_url,
            )
            forwarded = send_lead_cb(lead_payload)
            session.pending_lead = None
            session.lead_saved = True
            return {"saved": True, "forwarded_to_channel": forwarded, "phone": cleaned_phone}, False, False, True, False, []

        return {"error": f"Noma'lum funksiya: {fn_name}"}, False, False, False, False, []
