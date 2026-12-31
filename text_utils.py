from __future__ import annotations

import re
import unicodedata

CYRILLIC_TO_LATIN: dict[str, str] = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "j", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "x", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "'",
    "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "ў": "o'", "қ": "q", "ғ": "g'", "ҳ": "h",
}

SYNONYM_GROUPS: list[set[str]] = [
    {"jigarrang", "jigarang", "korichneviy", "korichnevyy", "brown", "shokolad", "chocolate", "kofe"},
    {"qora", "cherniy", "chernyy", "chorny", "black"},
    {"oq", "beliy", "belyy", "white"},
    {"kok", "ko'k", "siniy", "blue", "moviy", "navy"},
    {"kulrang", "seriy", "seryy", "grey", "gray", "kumush", "silver"},
    {"qizil", "krasniy", "krasnyy", "red", "bordo"},
    {"yashil", "zeleniy", "zelenyy", "green"},
    {"sariq", "jeltiy", "yellow", "oltin", "gold", "bej", "beige"},
    {"vanil", "vanilla", "vanilniy"},
    {"qulupnay", "klubnika", "strawberry"},
    {"banan", "banana"},
    {"protein", "protain", "whey", "zardob"},
    {"kreatin", "creatine"},
    {"geyner", "gainer"},
    {"yangi", "noviy", "novyy", "new"},
    {"ishlatilgan", "bu", "b/u", "used", "eski"},
    {"arzon", "desheviy", "cheap", "byudjet"},
    {"avtomat", "at", "automatic", "akpp"},
    {"mexanika", "mt", "manual", "mkpp"},
]

SYNONYM_LOOKUP: dict[str, set[str]] = {}
for _grp in SYNONYM_GROUPS:
    for _term in _grp:
        SYNONYM_LOOKUP[_term] = _grp


def normalize_text(value: str | None) -> str:
    if value is None:
        return ""
    text = str(value).strip().lower()
    for ch in ("`", "’", "‘", "ʻ", "ʼ"):
        text = text.replace(ch, "'")
    out = [CYRILLIC_TO_LATIN.get(ch, ch) for ch in text]
    normalized = "".join(out)
    normalized = re.sub(r"[^a-z0-9'\s./-]", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized


def expand_terms(value: str | None) -> set[str]:
    norm = normalize_text(value)
    if not norm:
        return set()
    terms: set[str] = {norm, norm.replace("'", "")}
    for token in norm.split():
        clean = token.replace("'", "")
        if len(clean) >= 2 or clean.isdigit():
            terms.add(token)
            terms.add(clean)
        if token in SYNONYM_LOOKUP:
            terms.update(SYNONYM_LOOKUP[token])
        if clean in SYNONYM_LOOKUP:
            terms.update(SYNONYM_LOOKUP[clean])
    return {t for t in terms if len(t) >= 2 or t.isdigit()}


def parse_number(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    cleaned = text.replace("\u00a0", " ").replace(" ", "")
    if re.fullmatch(r"[^\d-]*-?\d{1,3}(,\d{3})+(\.\d+)?[^\d]*", cleaned):
        cleaned = cleaned.replace(",", "")
    else:
        cleaned = cleaned.replace(",", ".")
    match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def format_price(value: object, currency: str = "so'm") -> str:
    num = parse_number(value)
    if num is None:
        return str(value or "").strip()
    if abs(num - round(num)) < 1e-6:
        formatted = f"{int(round(num)):,}".replace(",", " ")
    else:
        formatted = f"{num:,.2f}".replace(",", " ")
    cur = currency.strip()
    if cur in {"$", "USD", "usd"}:
        return f"${formatted}"
    return f"{formatted} {cur}".strip()


def clean_phone_number(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) == 9:
        return f"+998{digits}"
    if len(digits) == 12 and digits.startswith("998"):
        return f"+{digits}"
    if 9 <= len(digits) <= 15:
        return f"+{digits}"
    return None


def decode_text_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1251", "windows-1251", "latin-1"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _strip_weird_latin_accents(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ch in {"ò", "ó", "ô", "õ"}:
            out.append("o")
        elif ch in {"Ò", "Ó", "Ô", "Õ"}:
            out.append("O")
        elif ch in {"à", "á", "â"}:
            out.append("a")
        elif ch in {"è", "é", "ê"}:
            out.append("e")
        elif ch in {"ì", "í", "î"}:
            out.append("i")
        elif ch in {"ù", "ú", "û"}:
            out.append("u")
        elif unicodedata.category(ch) == "Mn" and ch not in {"\u0306", "\u0308"}:
            continue
        else:
            out.append(ch)
    return "".join(out)


_INTERNAL_TOOL_RE = re.compile(
    r"\b(?:start_checkout|add_to_cart|remove_from_cart|get_cart|clear_cart|search_catalog|send_product_photo|get_catalog_overview|save_and_forward_lead|request_phone_button|request_location_button)\b(?:\s*\([^)]*\))?",
    flags=re.IGNORECASE,
)


def clean_human_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = unicodedata.normalize("NFC", str(raw)).strip()
    text = _strip_weird_latin_accents(text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = _INTERNAL_TOOL_RE.sub("", text)
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        ln = line.strip()
        if not ln:
            continue
        ln = re.sub(r"^(?:#+\s*|[-*•]\s+|\d+\.\s+)", "", ln)
        ln = re.sub(r"\s*\|\s*", ", ", ln)
        ln = re.sub(r"\s{2,}", " ", ln).strip()
        if ln:
            cleaned_lines.append(ln)
    return "\n".join(cleaned_lines).strip()


def split_telegram_text(text: str, max_len: int = 3800) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) <= max_len:
            current += line
        else:
            if current.strip():
                chunks.append(current.rstrip())
            if len(line) <= max_len:
                current = line
            else:
                for i in range(0, len(line), max_len):
                    chunks.append(line[i : i + max_len])
                current = ""
    if current.strip():
        chunks.append(current.rstrip())
    return chunks or [text[:max_len]]
