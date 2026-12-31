from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ADMIN_IDS = "6418343181"
DEFAULT_OPERATOR_CHANNEL_ID = "-1005749407033"
EXPECTED_BOT_ID = 9243887900
EXPECTED_BOT_USERNAME = "ProtainSeller_bot"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODELS = ("gemini-3.1-flash-lite", "gemini-3.8-flash", "gemini-2.5-flash")


def _load_dotenv_if_exists() -> None:
    env_path = Path(".env")
    if not env_path.exists():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = _clean_secret(val)
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def _clean_secret(raw: str | None) -> str:
    if not raw:
        return ""
    val = str(raw).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        val = val[1:-1].strip()
    return val


def _is_placeholder(val: str) -> bool:
    up = val.upper()
    return (
        not val
        or "BU_YERGA" in up
        or "YOUR_API_KEY" in up
        or "YOUR_TOKEN" in up
        or up in {"NONE", "NULL", "EMPTY"}
    )


def _clean_bot_token(raw: str) -> str:
    val = _clean_secret(raw)
    if _is_placeholder(val):
        return ""
    if val.lower().startswith("bot") and ":" in val and val[3:4].isdigit():
        val = val[3:].strip()
    return val


def _first_env(*names: str) -> tuple[str, str]:
    for name in names:
        raw = os.getenv(name)
        if raw is not None:
            cleaned = _clean_secret(raw)
            if cleaned and not _is_placeholder(cleaned):
                return cleaned, name
    return "", ""


def _collect_gemini_keys() -> tuple[tuple[str, str], ...]:
    collected: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(label: str, raw_val: str) -> None:
        cleaned = _clean_secret(raw_val)
        if not cleaned or _is_placeholder(cleaned) or cleaned in seen:
            return
        seen.add(cleaned)
        collected.append((label, cleaned))

    # 1. Raqamlangan kalitlar: GEMINI_API_KEY_1 -> GEMINI_API_KEY_2 -> ... -> GEMINI_API_KEY_6 (20 gacha)
    for idx in range(1, 21):
        for prefix in ("GEMINI_API_KEY_", "GOOGLE_API_KEY_", "API_KEY_"):
            env_name = f"{prefix}{idx}"
            val = os.getenv(env_name)
            if val:
                _add(env_name, val)

    # 2. Vergul bilan bitta qatorda: GEMINI_API_KEYS
    for list_env in ("GEMINI_API_KEYS", "GOOGLE_API_KEYS", "API_KEYS"):
        raw_list = os.getenv(list_env)
        if raw_list:
            parts = [p for p in re.split(r"[,;\n\r]+", raw_list) if p.strip()]
            for i, part in enumerate(parts, start=1):
                _add(f"{list_env}[{i}]", part)

    # 3. Yakka kalit (agar faqat bitta kiritilsa)
    for single_env in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AI_API_KEY", "GEMINI_KEY", "API_KEY"):
        val = os.getenv(single_env)
        if val:
            _add(single_env, val)

    return tuple(collected)


def _parse_int_set(raw: str) -> set[int]:
    result: set[int] = set()
    for part in re.split(r"[,;\s]+", raw or ""):
        cleaned = _clean_secret(part)
        if cleaned and cleaned.lstrip("-").isdigit():
            result.add(int(cleaned))
    return result


def _parse_optional_int(raw: str) -> int | None:
    cleaned = _clean_secret(raw)
    if cleaned and cleaned.lstrip("-").isdigit():
        return int(cleaned)
    return None


def _is_dir_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def get_ram_mb() -> float | None:
    try:
        status_path = Path("/proc/self/status")
        if status_path.exists():
            for line in status_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return round(kb / 1024.0, 1)
    except Exception:
        pass
    return None


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    token_env_name: str
    operator_channel_id: int | None
    admin_ids: set[int]

    gemini_api_keys: tuple[tuple[str, str], ...]
    gemini_models: tuple[str, ...]

    bundled_data_dir: Path
    writable_data_dir: Path
    http_port: int | None

    @property
    def has_gemini_keys(self) -> bool:
        return len(self.gemini_api_keys) > 0

    @property
    def primary_model(self) -> str:
        return self.gemini_models[0]

    def normalized_channel_candidates(self) -> list[int]:
        if self.operator_channel_id is None:
            return []
        cid = self.operator_channel_id
        if cid > 0 and cid > 1_000_000:
            return [int(f"-100{cid}"), cid]
        if cid < 0 and not str(cid).startswith("-100"):
            return [cid, int(f"-100{abs(cid)}")]
        return [cid]


def load_settings() -> Settings:
    _load_dotenv_if_exists()

    raw_token, token_env = _first_env(
        "TELEGRAM_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "BOT_TOKEN",
        "TG_TOKEN",
        "TG_BOT_TOKEN",
        "TOKEN",
    )
    bot_token = _clean_bot_token(raw_token)
    gemini_keys = _collect_gemini_keys()

    admin_raw, _ = _first_env("ADMIN_IDS", "ADMIN_ID", "ADMINS", "OWNER_ID")
    if not admin_raw:
        admin_raw = DEFAULT_ADMIN_IDS

    channel_raw, _ = _first_env(
        "OPERATOR_CHANNEL_ID",
        "CHANNEL_ID",
        "LEADS_CHANNEL_ID",
        "OPERATOR_CHAT_ID",
    )
    if not channel_raw:
        channel_raw = DEFAULT_OPERATOR_CHANNEL_ID

    primary_model, _ = _first_env("GEMINI_MODEL", "AI_MODEL")
    if not primary_model:
        primary_model = DEFAULT_GEMINI_MODEL

    fb_raw, _ = _first_env("GEMINI_FALLBACK_MODELS", "AI_FALLBACK_MODELS")
    fb_list = [m.strip() for m in re.split(r"[,\n;]+", fb_raw) if m.strip()] if fb_raw else list(DEFAULT_FALLBACK_MODELS)
    ordered_models: list[str] = []
    for m in [primary_model, *fb_list]:
        if m and m not in ordered_models:
            ordered_models.append(m)

    bundled_dir = Path("data")
    runtime_tmp = Path(os.getenv("TMP_DATA_DIR", "/tmp/universal_shop_bot"))
    writable_dir = bundled_dir if _is_dir_writable(bundled_dir) else runtime_tmp
    writable_dir.mkdir(parents=True, exist_ok=True)

    port_val = _parse_optional_int(os.getenv("PORT", ""))

    return Settings(
        telegram_bot_token=bot_token,
        token_env_name=token_env,
        operator_channel_id=_parse_optional_int(channel_raw),
        admin_ids=_parse_int_set(admin_raw),
        gemini_api_keys=gemini_keys,
        gemini_models=tuple(ordered_models),
        bundled_data_dir=bundled_dir,
        writable_data_dir=writable_dir,
        http_port=port_val,
    )
