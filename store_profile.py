from __future__ import annotations

import json
import shutil
import threading
from dataclasses import asdict, dataclass
from datetime import datetime

from config import Settings


@dataclass
class StoreProfile:
    configured: bool = False
    store_name: str = "Online Do'kon"
    currency: str = "so'm"
    price_policy: str = "ask_first"
    lead_fields: str = "Ism, telefon raqam va lokatsiya/manzil"
    custom_prompt: str = ""
    understood_summary: str = ""
    updated_at: str = ""

    def has_prompt(self) -> bool:
        return bool(self.custom_prompt and self.custom_prompt.strip())

    def price_policy_label(self) -> str:
        if self.price_policy == "always":
            return "Narx darhol aytiladi"
        if self.price_policy == "custom":
            return "Prompt bo'yicha"
        return "Narx so'ralganda aytiladi"


class StoreProfileManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self.bundled_config_path = settings.bundled_data_dir / "store_config.json"
        self.bundled_prompt_path = settings.bundled_data_dir / "custom_prompt.txt"
        self.active_config_path = settings.writable_data_dir / "store_config.json"
        self.active_prompt_path = settings.writable_data_dir / "custom_prompt.txt"
        self._profile = StoreProfile()

    def init_profile(self) -> StoreProfile:
        with self._lock:
            if not self.active_config_path.exists() and self.bundled_config_path.exists():
                self.active_config_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.bundled_config_path, self.active_config_path)

            if self.active_config_path.exists():
                try:
                    raw = json.loads(self.active_config_path.read_text(encoding="utf-8"))
                    valid_keys = set(StoreProfile.__dataclass_fields__.keys())
                    filtered = {k: v for k, v in raw.items() if k in valid_keys}
                    self._profile = StoreProfile(**filtered)
                except Exception:
                    self._profile = StoreProfile()

            if not self._profile.custom_prompt.strip():
                src_prompt = (
                    self.active_prompt_path
                    if self.active_prompt_path.exists()
                    else self.bundled_prompt_path
                )
                if src_prompt.exists():
                    txt = src_prompt.read_text(encoding="utf-8").strip()
                    if txt:
                        self._profile.custom_prompt = txt
                        self._profile.configured = True
                        if src_prompt != self.active_prompt_path:
                            self.active_prompt_path.write_text(txt, encoding="utf-8")

            return StoreProfile(**asdict(self._profile))

    def get(self) -> StoreProfile:
        with self._lock:
            return StoreProfile(**asdict(self._profile))

    def save(self, profile: StoreProfile) -> StoreProfile:
        with self._lock:
            profile.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
            self._profile = profile
            self.active_config_path.parent.mkdir(parents=True, exist_ok=True)
            self.active_config_path.write_text(
                json.dumps(asdict(profile), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            if profile.custom_prompt.strip():
                self.active_prompt_path.write_text(profile.custom_prompt.strip(), encoding="utf-8")
            elif self.active_prompt_path.exists():
                self.active_prompt_path.unlink(missing_ok=True)
            return StoreProfile(**asdict(self._profile))
