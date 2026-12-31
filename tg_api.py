from __future__ import annotations

import json
import logging
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

logger = logging.getLogger(__name__)

_ORIG_GETADDRINFO = socket.getaddrinfo
_IPV4_PATCHED = False


def prefer_ipv4() -> None:
    global _IPV4_PATCHED
    if _IPV4_PATCHED:
        return

    def _ipv4_first(host, port, family=0, type=0, proto=0, flags=0):
        res = _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
        ipv4 = [r for r in res if r[0] == socket.AF_INET]
        return ipv4 if ipv4 else res

    socket.getaddrinfo = _ipv4_first
    _IPV4_PATCHED = True


def build_ssl_context() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def encode_multipart_formdata(
    fields: dict[str, Any],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "application/octet-stream",
) -> tuple[bytes, str]:
    boundary = f"----BotBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    for key, value in fields.items():
        if value is None:
            continue
        str_val = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str_val.encode("utf-8"))
        chunks.append(b"\r\n")

    safe_name = filename.replace('"', "_")
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'.encode("utf-8")
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
    chunks.append(file_bytes)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))

    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class TelegramAPIError(RuntimeError):
    def __init__(self, code: int, description: str) -> None:
        super().__init__(f"Telegram API {code}: {description}")
        self.code = code
        self.description = description


class TelegramClient:
    def __init__(self, token: str) -> None:
        prefer_ipv4()
        self.token = token
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.file_base_url = f"https://api.telegram.org/file/bot{token}"
        self.ssl_ctx = build_ssl_context()

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 35) -> Any:
        url = f"{self.base_url}/{method}"
        data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return self._execute_request(req, timeout=timeout)

    def _execute_request(self, req: urllib.request.Request, timeout: int) -> Any:
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=self.ssl_ctx) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
                parsed = json.loads(body)
                desc = str(parsed.get("description") or body)
                code = int(parsed.get("error_code") or exc.code)
            except Exception:
                desc = body or str(exc)
                code = exc.code
            raise TelegramAPIError(code, desc) from exc

        parsed = json.loads(raw)
        if not parsed.get("ok"):
            raise TelegramAPIError(
                int(parsed.get("error_code") or 0),
                str(parsed.get("description") or "Unknown error"),
            )
        return parsed.get("result")

    def get_me(self) -> dict[str, Any]:
        return self.call("getMe", timeout=15)

    def delete_webhook(self, drop_pending_updates: bool = True) -> bool:
        return bool(self.call("deleteWebhook", {"drop_pending_updates": drop_pending_updates}, timeout=15))

    def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        return bool(self.call("setMyCommands", {"commands": commands}, timeout=15))

    def get_updates(self, offset: int | None = None, timeout: int = 25) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=timeout + 15) or []

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = False,
    ) -> dict[str, Any]:
        safe_text = (text or "").strip() or " "
        if len(safe_text) > 4000:
            safe_text = safe_text[:3995] + "..."
        payload: dict[str, Any] = {"chat_id": chat_id, "text": safe_text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if disable_web_page_preview:
            payload["disable_web_page_preview"] = True
        return self.call("sendMessage", payload, timeout=20)


    def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = False,
    ) -> dict[str, Any]:
        safe_text = (text or "").strip() or " "
        if len(safe_text) > 4000:
            safe_text = safe_text[:3995] + "..."
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "text": safe_text,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if disable_web_page_preview:
            payload["disable_web_page_preview"] = True
        return self.call("editMessageText", payload, timeout=20)

    def edit_message_reply_markup(
        self,
        chat_id: int | str,
        message_id: int,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": int(message_id),
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageReplyMarkup", payload, timeout=20)

    def send_location(self, chat_id: int | str, latitude: float, longitude: float) -> dict[str, Any]:
        return self.call(
            "sendLocation",
            {"chat_id": chat_id, "latitude": float(latitude), "longitude": float(longitude)},
            timeout=20,
        )

    def send_photo(
        self,
        chat_id: int | str,
        photo: str,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "photo": photo}
        if caption:
            payload["caption"] = caption[:1020]
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("sendPhoto", payload, timeout=25)

    def send_photo_bytes(
        self,
        chat_id: int | str,
        filename: str,
        file_bytes: bytes,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        low = filename.lower()
        ctype = "image/png" if low.endswith(".png") else ("image/webp" if low.endswith(".webp") else "image/jpeg")
        fields: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            fields["caption"] = caption[:1020]
        if reply_markup is not None:
            fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        body, content_type = encode_multipart_formdata(
            fields=fields,
            file_field="photo",
            filename=filename,
            file_bytes=file_bytes,
            content_type=ctype,
        )
        req = urllib.request.Request(
            f"{self.base_url}/sendPhoto",
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        return self._execute_request(req, timeout=30)

    def send_document_bytes(
        self,
        chat_id: int | str,
        filename: str,
        file_bytes: bytes,
        caption: str = "",
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            fields["caption"] = caption[:1020]
        body, content_type = encode_multipart_formdata(
            fields=fields,
            file_field="document",
            filename=filename,
            file_bytes=file_bytes,
            content_type="application/octet-stream",
        )
        req = urllib.request.Request(
            f"{self.base_url}/sendDocument",
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        return self._execute_request(req, timeout=45)

    def send_chat_action(self, chat_id: int | str, action: str = "typing") -> None:
        try:
            self.call("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10)
        except Exception:
            pass

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str = "",
        show_alert: bool = False,
    ) -> None:
        try:
            payload: dict[str, Any] = {"callback_query_id": callback_query_id}
            if text:
                payload["text"] = text[:190]
            if show_alert:
                payload["show_alert"] = True
            self.call("answerCallbackQuery", payload, timeout=10)
        except Exception:
            pass

    def download_file_bytes(self, file_id: str) -> bytes:
        info = self.call("getFile", {"file_id": file_id}, timeout=20)
        file_path = info.get("file_path")
        if not file_path:
            raise TelegramAPIError(0, "getFile file_path qaytarmadi")
        url = f"{self.file_base_url}/{urllib.parse.quote(file_path)}"
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=45, context=self.ssl_ctx) as resp:
            return resp.read()
