from __future__ import annotations

import html
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from text_utils import format_price

UZ_TZ = timezone(timedelta(hours=5))

ORDER_STATUS_META: dict[str, dict[str, str]] = {
    "new": {
        "label": "🆕 Yangi",
        "btn": "🆕 Yangi",
        "customer_msg": "Tez orada menejerimiz ko'rib chiqadi.",
    },
    "accepted": {
        "label": "✅ Qabul qilindi",
        "btn": "✅ Qabul qilindi",
        "customer_msg": "Buyurtmangiz tasdiqlandi, jo'natishga tayyorlaymiz.",
    },
    "preparing": {
        "label": "📦 Tayyorlanmoqda",
        "btn": "📦 Tayyorlanmoqda",
        "customer_msg": "Buyurtmangiz qadoqlanmoqda.",
    },
    "delivering": {
        "label": "🚚 Yo'lda",
        "btn": "🚚 Yo'lda",
        "customer_msg": "Kuryerimiz manzilingiz tomon yo'lga chiqdi.",
    },
    "delivered": {
        "label": "🏁 Yetkazildi",
        "btn": "🏁 Yetkazildi",
        "customer_msg": "Buyurtmangiz yetkazildi. Xaridingiz uchun rahmat!",
    },
    "cancelled": {
        "label": "❌ Bekor qilindi",
        "btn": "❌ Bekor qilish",
        "customer_msg": "Buyurtmangiz bekor qilindi. Savolingiz bo'lsa yozing.",
    },
}

STATUS_BUTTON_ROWS: list[list[str]] = [
    ["accepted", "preparing"],
    ["delivering", "delivered"],
    ["cancelled"],
]


def _now_uz_str() -> str:
    return datetime.now(UZ_TZ).strftime("%d.%m.%Y %H:%M")


def status_label(status_key: str) -> str:
    meta = ORDER_STATUS_META.get(status_key)
    return meta["label"] if meta else status_key


def build_channel_order_keyboard(order: dict[str, Any]) -> dict[str, Any]:
    order_id = str(order["order_id"])
    current = str(order.get("status") or "new")
    rows: list[list[dict[str, str]]] = []
    for row_keys in STATUS_BUTTON_ROWS:
        btn_row: list[dict[str, str]] = []
        for skey in row_keys:
            base = ORDER_STATUS_META[skey]["btn"]
            text = f"• {base} •" if skey == current else base
            btn_row.append({"text": text, "callback_data": f"ord:st:{order_id}:{skey}"})
        rows.append(btn_row)
    return {"inline_keyboard": rows}


def format_channel_order_message(order: dict[str, Any]) -> str:
    """Kanal uchun qisqa, toza va bir qarashda o'qiladigan buyurtma kartochkasi (HTML)."""
    order_id = html.escape(str(order["order_id"]))
    st = html.escape(status_label(str(order.get("status") or "new")))
    name = html.escape(str(order.get("customer_name") or "Mijoz").strip())
    username = str(order.get("tg_username") or "").strip().lstrip("@")
    user_line = f"{name} (@{html.escape(username)})" if username else name
    phone = html.escape(str(order.get("phone") or "-").strip())

    items = [str(x).strip() for x in (order.get("item_lines") or []) if str(x).strip()]
    cur = str(order.get("currency") or "so'm")
    total_sum = float(order.get("total_sum") or 0.0)
    total_str = html.escape(format_price(total_sum, cur)) if total_sum > 0 else "kelishiladi"

    lines = [
        f"<b>#{order_id}</b> | {st}",
        "",
        f"👤 {user_line}",
        f"📞 {phone}",
        "",
    ]
    for it in items:
        lines.append(f"• {html.escape(it)}")
    if not items:
        lines.append("• -")

    lines.append(f"<b>💰 Jami: {total_str}</b>")

    address = str(order.get("address") or "").strip()
    loc = order.get("location")
    maps_url = str(loc.get("maps_url") or "").strip() if isinstance(loc, dict) else ""

    if address and maps_url:
        lines.append(f'📍 {html.escape(address[:100])} (<a href="{html.escape(maps_url, quote=True)}">Xarita</a>)')
    elif address:
        lines.append(f"📍 {html.escape(address[:120])}")
    elif maps_url:
        lines.append(f'📍 <a href="{html.escape(maps_url, quote=True)}">Xaritada ochish</a>')

    updated_by = str(order.get("updated_by") or "").strip()
    updated_at = str(order.get("updated_at") or "").strip()
    if updated_by and updated_at:
        short_time = updated_at.split()[-1] if " " in updated_at else updated_at
        lines.append(f"✏️ {html.escape(updated_by)} ({html.escape(short_time)})")

    return "\n".join(lines)


def format_customer_status_notice(order: dict[str, Any]) -> str:
    order_id = order["order_id"]
    st_key = str(order.get("status") or "new")
    meta = ORDER_STATUS_META.get(st_key, ORDER_STATUS_META["new"])
    return f"🔔 Buyurtma #{order_id} — {meta['label']}\n{meta['customer_msg']}"


def format_customer_orders_list(orders: list[dict[str, Any]]) -> str:
    if not orders:
        return "Sizda hozircha buyurtmalar yo'q. Qaysi mahsulot kerakligini yozsangiz, sizga mosini tanlab beraman."

    blocks: list[str] = ["📦 Sizning so'nggi buyurtmalaringiz:\n"]
    for ord_item in orders[:8]:
        oid = ord_item["order_id"]
        st = status_label(str(ord_item.get("status") or "new"))
        created = ord_item.get("created_at") or "-"
        cur = str(ord_item.get("currency") or "so'm")
        total_sum = float(ord_item.get("total_sum") or 0.0)
        total_str = format_price(total_sum, cur) if total_sum > 0 else "-"
        items = ord_item.get("item_lines") or []
        items_str = "\n".join(f"  • {x}" for x in items[:5])
        blocks.append(
            f"#{oid} | {st}\n"
            f"{items_str}\n"
            f"💰 Jami: {total_str} | 🕒 {created}\n"
        )
    return "\n".join(blocks).strip()


class OrderStore:
    """Buyurtmalar va foydalanuvchi savatchalarini JSON da xavfsiz saqlaydi."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.orders_path = data_dir / "orders.json"
        self.carts_path = data_dir / "carts.json"
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {"next_seq": 1001, "orders": {}}
        self._carts: dict[str, dict[str, int]] = {}

    def init_storage(self) -> None:
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if self.orders_path.exists():
                try:
                    raw = json.loads(self.orders_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("orders"), dict):
                        self._data = raw
                        self._data.setdefault("next_seq", 1001)
                except Exception:
                    pass
            if self.carts_path.exists():
                try:
                    raw_c = json.loads(self.carts_path.read_text(encoding="utf-8"))
                    if isinstance(raw_c, dict):
                        self._carts = {
                            str(uid): {str(rid): int(q) for rid, q in c.items() if int(q) > 0}
                            for uid, c in raw_c.items()
                            if isinstance(c, dict)
                        }
                except Exception:
                    pass

    def _save_orders_locked(self) -> None:
        self.orders_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.orders_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.orders_path)

    def _save_carts_locked(self) -> None:
        self.carts_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.carts_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._carts, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.carts_path)

    def get_cart(self, user_id: int) -> dict[str, int]:
        with self._lock:
            return dict(self._carts.get(str(user_id), {}))

    def set_cart(self, user_id: int, cart: dict[str, int]) -> None:
        with self._lock:
            clean = {str(k): int(v) for k, v in cart.items() if int(v) > 0}
            if clean:
                self._carts[str(user_id)] = clean
            else:
                self._carts.pop(str(user_id), None)
            self._save_carts_locked()

    def create_order(
        self,
        tg_user_id: int,
        tg_username: str | None,
        customer_name: str,
        phone: str,
        item_lines: list[str],
        total_sum: float,
        currency: str = "so'm",
        address: str = "",
        location: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            seq = int(self._data.get("next_seq", 1001))
            order_id = f"PS-{seq}"
            self._data["next_seq"] = seq + 1
            now_str = _now_uz_str()
            order: dict[str, Any] = {
                "order_id": order_id,
                "status": "new",
                "tg_user_id": int(tg_user_id),
                "tg_username": tg_username or "",
                "customer_name": customer_name.strip() or "Mijoz",
                "phone": phone.strip(),
                "item_lines": list(item_lines),
                "total_sum": float(total_sum),
                "currency": currency,
                "address": address.strip(),
                "location": location if isinstance(location, dict) else None,
                "created_at": now_str,
                "updated_at": "",
                "updated_by": "",
                "channel_id": None,
                "channel_message_id": None,
                "history": [{"status": "new", "at": now_str, "by": "system"}],
            }
            self._data["orders"][order_id] = order
            self._save_orders_locked()
            return dict(order)

    def attach_channel_message(self, order_id: str, channel_id: int | str, message_id: int) -> None:
        with self._lock:
            order = self._data["orders"].get(order_id)
            if not order:
                return
            order["channel_id"] = channel_id
            order["channel_message_id"] = int(message_id)
            self._save_orders_locked()

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._lock:
            order = self._data["orders"].get(order_id)
            return dict(order) if isinstance(order, dict) else None

    def update_status(self, order_id: str, new_status: str, admin_name: str) -> tuple[bool, str, dict[str, Any] | None]:
        if new_status not in ORDER_STATUS_META:
            return False, "Noma'lum status.", None
        with self._lock:
            order = self._data["orders"].get(order_id)
            if not order:
                return False, "Buyurtma topilmadi.", None
            if order.get("status") == new_status:
                return False, f"Buyurtma allaqachon '{status_label(new_status)}' holatida.", dict(order)
            now_str = _now_uz_str()
            order["status"] = new_status
            order["updated_at"] = now_str
            order["updated_by"] = admin_name.strip() or "Admin"
            hist = order.setdefault("history", [])
            hist.append({"status": new_status, "at": now_str, "by": order["updated_by"]})
            self._save_orders_locked()
            return True, "Yangilandi", dict(order)

    def list_user_orders(self, tg_user_id: int, limit: int = 8) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                dict(o) for o in self._data["orders"].values()
                if int(o.get("tg_user_id") or 0) == int(tg_user_id)
            ]
        items.sort(key=lambda x: int(str(x.get("order_id", "0")).split("-")[-1]), reverse=True)
        return items[:limit]

    def list_recent_orders(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(o) for o in self._data["orders"].values()]
        items.sort(key=lambda x: int(str(x.get("order_id", "0")).split("-")[-1]), reverse=True)
        return items[:limit]

    def total_orders(self) -> int:
        with self._lock:
            return len(self._data["orders"])
