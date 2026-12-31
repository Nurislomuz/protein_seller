from __future__ import annotations

import csv
import io
import json
import logging
import re
import shutil
import threading
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from config import Settings
from text_utils import decode_text_bytes, expand_terms, format_price, normalize_text, parse_number

logger = logging.getLogger(__name__)

TITLE_HINTS = ("name", "nomi", "nom", "title", "model", "mahsulot", "product", "tovar", "item", "название", "модель")
BRAND_HINTS = ("brand", "brend", "marka", "ishlab_chiqaruvchi", "бренд", "марка")
PRICE_HINTS = ("price", "narx", "narxi", "cost", "summa", "qiymat", "цена", "стоимость")
PHOTO_HINTS = ("photo", "image", "img", "rasm", "pic", "picture", "thumbnail", "file_id", "фото", "картинка")
STOCK_HINTS = ("stock", "qty", "quantity", "qoldiq", "soni", "mavjud", "count", "остаток", "количество")
ID_HINTS = ("sku", "code", "kod", "id", "artikul", "article", "артикул")
BARCODE_HINTS = ("barcode", "ean", "upc", "gtin", "shtrix", "штрих")
DESC_HINTS = ("desc", "tavsif", "izoh", "info", "about", "note", "comment", "описание", "характеристики")
KEYWORD_HINTS = ("keyword", "kalit", "tag", "teg", "search", "qidiruv", "ключев", "теги")
CATEGORY_HINTS = ("category", "kategoriya", "tur", "turi", "maqsad", "goal", "категория", "тип")


@dataclass
class DatasetMeta:
    name: str
    file_path: Path
    columns: list[str]
    rows: list[dict[str, str]]
    title_col: str | None
    brand_col: str | None
    price_col: str | None
    photo_col: str | None
    stock_col: str | None
    id_col: str | None
    barcode_col: str | None
    desc_col: str | None
    keyword_col: str | None


def _detect_column_by_hints(columns: list[str], hints: tuple[str, ...]) -> str | None:
    lowered = [(col, normalize_text(col)) for col in columns]
    for orig, norm in lowered:
        if norm in hints:
            return orig
    for orig, norm in lowered:
        for hint in hints:
            if hint in norm:
                return orig
    return None


def _detect_photo_column_from_values(columns: list[str], rows: list[dict[str, str]]) -> str | None:
    for col in columns:
        hits = 0
        for row in rows[:20]:
            val = (row.get(col) or "").strip()
            if val.startswith(("http://", "https://")) and any(
                ext in val.lower() for ext in (".jpg", ".jpeg", ".png", ".webp", "image", "photo", "filepath")
            ):
                hits += 1
            elif val.startswith("AgAC") and len(val) > 30:
                hits += 1
        if hits >= 1:
            return col
    return None


def _detect_delimiter(sample_text: str) -> str:
    first_lines = "\n".join(sample_text.splitlines()[:10])
    try:
        dialect = csv.Sniffer().sniff(first_lines, delimiters=",;\t|")
        return dialect.delimiter
    except csv.Error:
        counts = {d: first_lines.count(d) for d in (",", ";", "\t", "|")}
        best = max(counts, key=counts.get)
        return best if counts[best] > 0 else ","


def _sanitize_dataset_name(filename: str) -> str:
    stem = Path(filename).stem.strip()
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_")
    return cleaned.lower() or "catalog"


def _col_letters_to_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def xlsx_bytes_to_csv_bytes(xlsx_bytes: bytes) -> bytes:
    ns_main = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall("m:si", ns_main):
                parts = [t.text or "" for t in si.findall(".//m:t", ns_main)]
                shared_strings.append("".join(parts))

        sheet_names = sorted(
            n for n in zf.namelist()
            if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        if not sheet_names:
            raise ValueError("Excel fayl ichida varaq (sheet) topilmadi.")
        sheet_xml = zf.read(sheet_names[0])

    root = ET.fromstring(sheet_xml)
    matrix: list[list[str]] = []
    max_cols = 0

    for row_el in root.findall(".//m:sheetData/m:row", ns_main):
        row_map: dict[int, str] = {}
        next_idx = 0
        for c_el in row_el.findall("m:c", ns_main):
            ref = c_el.attrib.get("r", "")
            col_idx = _col_letters_to_index(ref) if ref else next_idx
            next_idx = col_idx + 1
            cell_type = c_el.attrib.get("t", "")

            val = ""
            if cell_type == "s":
                v_el = c_el.find("m:v", ns_main)
                if v_el is not None and v_el.text and v_el.text.isdigit():
                    s_idx = int(v_el.text)
                    if 0 <= s_idx < len(shared_strings):
                        val = shared_strings[s_idx]
            elif cell_type == "inlineStr":
                val = "".join(t.text or "" for t in c_el.findall(".//m:t", ns_main))
            else:
                v_el = c_el.find("m:v", ns_main)
                if v_el is not None and v_el.text is not None:
                    val = v_el.text
                    if re.fullmatch(r"\d+\.0+", val.strip()):
                        val = val.strip().split(".", 1)[0]

            row_map[col_idx] = val.strip()
            if col_idx + 1 > max_cols:
                max_cols = col_idx + 1

        if row_map:
            row_list = [row_map.get(i, "") for i in range(max_cols)]
            if any(row_list):
                matrix.append(row_list)

    if not matrix:
        raise ValueError("Excel fayl bo'sh.")

    out = io.StringIO()
    writer = csv.writer(out)
    for row in matrix:
        writer.writerow(row + [""] * (max_cols - len(row)))
    return out.getvalue().encode("utf-8-sig")


class UniversalCSVCatalog:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self.bundled_csv_dir = settings.bundled_data_dir / "csv"
        self.csv_dir = settings.writable_data_dir / "csv"
        self.bundled_images_dir = settings.bundled_data_dir / "images"
        self.images_dir = settings.writable_data_dir / "images"
        self.leads_csv_path = settings.writable_data_dir / "leads.csv"
        self.customers_json_path = settings.writable_data_dir / "customers.json"
        self._datasets: dict[str, DatasetMeta] = {}

    def init_storage(self) -> None:
        self.csv_dir.mkdir(parents=True, exist_ok=True)
        self.images_dir.mkdir(parents=True, exist_ok=True)
        if self.bundled_csv_dir.exists() and self.bundled_csv_dir.resolve() != self.csv_dir.resolve():
            for src in sorted(self.bundled_csv_dir.glob("*.csv")):
                dst = self.csv_dir / src.name
                if not dst.exists():
                    shutil.copy2(src, dst)
        self.reload_all()

    def reload_all(self) -> None:
        with self._lock:
            loaded: dict[str, DatasetMeta] = {}
            for csv_file in sorted(self.csv_dir.glob("*.csv")):
                try:
                    meta = self._parse_csv_file(csv_file)
                    loaded[meta.name] = meta
                except Exception as exc:
                    logger.warning("CSV o'qishda xato (%s): %s", csv_file.name, exc)
            self._datasets = loaded

    def _parse_csv_file(self, file_path: Path) -> DatasetMeta:
        text = decode_text_bytes(file_path.read_bytes())
        if not text.strip():
            raise ValueError("CSV fayl bo'sh.")

        delimiter = _detect_delimiter(text)
        reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
        if not reader.fieldnames:
            raise ValueError("CSV faylda ustun sarlavhalari topilmadi.")

        raw_fields = [str(f).strip() for f in reader.fieldnames if f is not None and str(f).strip()]
        if not raw_fields:
            raise ValueError("CSV ustun nomlari bo'sh.")

        rows: list[dict[str, str]] = []
        for raw_row in reader:
            cleaned_row: dict[str, str] = {}
            has_any_val = False
            for key, val in raw_row.items():
                if key is None:
                    continue
                col_name = str(key).strip()
                if not col_name:
                    continue
                str_val = "" if val is None else str(val).strip()
                cleaned_row[col_name] = str_val
                if str_val:
                    has_any_val = True
            if has_any_val:
                rows.append(cleaned_row)

        if not rows:
            raise ValueError("CSV faylda birorta ham mahsulot qatori topilmadi.")

        title_col = _detect_column_by_hints(raw_fields, TITLE_HINTS) or raw_fields[0]
        brand_col = _detect_column_by_hints(raw_fields, BRAND_HINTS)
        price_col = _detect_column_by_hints(raw_fields, PRICE_HINTS)
        photo_col = _detect_column_by_hints(raw_fields, PHOTO_HINTS) or _detect_photo_column_from_values(raw_fields, rows)
        stock_col = _detect_column_by_hints(raw_fields, STOCK_HINTS)
        id_col = _detect_column_by_hints(raw_fields, ID_HINTS)
        barcode_col = _detect_column_by_hints(raw_fields, BARCODE_HINTS)
        desc_col = _detect_column_by_hints(raw_fields, DESC_HINTS)
        keyword_col = _detect_column_by_hints(raw_fields, KEYWORD_HINTS)

        return DatasetMeta(
            name=_sanitize_dataset_name(file_path.name),
            file_path=file_path,
            columns=raw_fields,
            rows=rows,
            title_col=title_col,
            brand_col=brand_col,
            price_col=price_col,
            photo_col=photo_col,
            stock_col=stock_col,
            id_col=id_col,
            barcode_col=barcode_col,
            desc_col=desc_col,
            keyword_col=keyword_col,
        )

    def _save_dataset_to_csv(self, ds: DatasetMeta) -> None:
        with ds.file_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=ds.columns, extrasaction="ignore")
            writer.writeheader()
            for row in ds.rows:
                writer.writerow({col: row.get(col, "") for col in ds.columns})

    def add_table_bytes(self, original_filename: str, raw_bytes: bytes) -> DatasetMeta:
        if original_filename.lower().endswith(".xlsx"):
            raw_bytes = xlsx_bytes_to_csv_bytes(raw_bytes)
        safe_name = _sanitize_dataset_name(original_filename) + ".csv"
        target_path = self.csv_dir / safe_name

        tmp_path = self.csv_dir / f".tmp_{safe_name}"
        tmp_path.write_bytes(raw_bytes)
        try:
            meta = self._parse_csv_file(tmp_path)
            shutil.move(str(tmp_path), str(target_path))
            meta.file_path = target_path
            meta.name = _sanitize_dataset_name(safe_name)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        with self._lock:
            self._datasets[meta.name] = meta
        return meta

    def set_record_photo(self, record_id: str, photo_ref: str) -> str | None:
        if not record_id or ":" not in record_id:
            return None
        ds_name, idx_str = record_id.split(":", 1)
        if not idx_str.isdigit():
            return None
        with self._lock:
            ds = self._datasets.get(ds_name.strip().lower())
            row_idx = int(idx_str) - 1
            if not ds or row_idx < 0 or row_idx >= len(ds.rows):
                return None
            if not ds.photo_col:
                ds.photo_col = "rasm_url"
                if ds.photo_col not in ds.columns:
                    ds.columns.append(ds.photo_col)
                for r in ds.rows:
                    r.setdefault(ds.photo_col, "")
            ds.rows[row_idx][ds.photo_col] = photo_ref.strip()
            self._save_dataset_to_csv(ds)
            row = ds.rows[row_idx]
            return row.get(ds.title_col or "", "") or record_id

    def clear_record_photo(self, record_id: str) -> str | None:
        """Noto'g'ri rasmni CSV va lokal data/images/ papkasidan o'chiradi."""
        if not record_id or ":" not in record_id:
            return None
        ds_name, idx_str = record_id.split(":", 1)
        if not idx_str.isdigit():
            return None
        with self._lock:
            ds = self._datasets.get(ds_name.strip().lower())
            row_idx = int(idx_str) - 1
            if not ds or row_idx < 0 or row_idx >= len(ds.rows):
                return None
            row = ds.rows[row_idx]
            sku_val = (row.get(ds.id_col or "", "") if ds.id_col else "").strip()
            old_ref = (row.get(ds.photo_col or "", "") if ds.photo_col else "").strip()
            # Lokal faylni ham tozalash (writable images_dir dan)
            clean_sku = re.sub(r"[^a-zA-Z0-9_-]+", "_", sku_val).strip("_")
            if clean_sku:
                for ext in ("jpg", "jpeg", "png", "webp"):
                    (self.images_dir / f"{clean_sku}.{ext}").unlink(missing_ok=True)
            if old_ref and not old_ref.startswith(("http://", "https://")):
                try:
                    p = Path(old_ref)
                    if p.exists() and p.is_file() and self.images_dir.resolve() in p.resolve().parents:
                        p.unlink(missing_ok=True)
                except OSError:
                    pass
            if ds.photo_col:
                row[ds.photo_col] = ""
                self._save_dataset_to_csv(ds)
            return row.get(ds.title_col or "", "") or record_id

    def find_local_image_path(self, sku: str = "", photo_ref: str = "") -> Path | None:
        """Lokal rasm faylini rasm_url yo'li yoki SKU bo'yicha (writable va bundled papkalardan) topadi."""
        ref = (photo_ref or "").strip()
        if ref and not ref.startswith(("http://", "https://")):
            for candidate in (
                Path(ref),
                self.images_dir / Path(ref).name,
                self.bundled_images_dir / Path(ref).name,
                self.settings.writable_data_dir / ref,
                self.settings.bundled_data_dir / ref,
            ):
                try:
                    if candidate.exists() and candidate.is_file() and candidate.stat().st_size > 256:
                        return candidate
                except OSError:
                    continue

        clean_sku = re.sub(r"[^a-zA-Z0-9_-]+", "_", (sku or "").strip()).strip("_")
        if clean_sku:
            for folder in (self.images_dir, self.bundled_images_dir):
                for ext in ("jpg", "jpeg", "png", "webp"):
                    cand = folder / f"{clean_sku}.{ext}"
                    try:
                        if cand.exists() and cand.is_file() and cand.stat().st_size > 256:
                            return cand
                    except OSError:
                        continue
        return None

    def to_stored_photo_ref(self, file_path: Path) -> str:
        """CSV ga saqlash uchun toza nisbiy yo'l (masalan: data/images/WP-ON-CHOC-227.jpg) qaytaradi."""
        try:
            rel = file_path.resolve().relative_to(Path.cwd().resolve())
            return rel.as_posix()
        except Exception:
            return str(file_path)

    def list_all_records_with_meta(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for ds in self._datasets.values():
                for idx, row in enumerate(ds.rows, start=1):
                    out.append(
                        {
                            "record_id": f"{ds.name}:{idx}",
                            "sku": (row.get(ds.id_col or "", "") if ds.id_col else "").strip(),
                            "title": row.get(ds.title_col or "", "") if ds.title_col else f"{ds.name}:{idx}",
                            "brand": row.get(ds.brand_col or "", "") if ds.brand_col else "",
                            "barcode": row.get(ds.barcode_col or "", "") if ds.barcode_col else "",
                        "weight": (row.get("vazn", "") or row.get("weight", "")).strip(),
                            "weight": (row.get("vazn", "") or row.get("weight", "")).strip(),
                            "photo_ref": (row.get(ds.photo_col or "", "") if ds.photo_col else "").strip(),
                        }
                    )
            return out

    def list_all_records_brief(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for ds in self._datasets.values():
                for idx, row in enumerate(ds.rows, start=1):
                    title = row.get(ds.title_col or "", "") or f"{ds.name}:{idx}"
                    sku_val = (row.get(ds.id_col or "", "") if ds.id_col else "").strip()
                    photo_val = (row.get(ds.photo_col or "", "") if ds.photo_col else "").strip()
                    has_photo = bool(photo_val or self.find_local_image_path(sku=sku_val, photo_ref=photo_val))
                    rec_obj = {
                        "record_id": f"{ds.name}:{idx}",
                        "title": title,
                        "title_col": ds.title_col,
                        "brand_col": ds.brand_col,
                        "price_col": ds.price_col,
                        "photo_col": ds.photo_col,
                        "stock_col": ds.stock_col,
                        "id_col": ds.id_col,
                        "barcode_col": ds.barcode_col,
                        "desc_col": ds.desc_col,
                        "keyword_col": ds.keyword_col,
                        "fields": row,
                    }
                    specs = self._extract_short_specs(rec_obj, title, max_specs=2)
                    label = f"{title} ({', '.join(specs)})" if specs else title
                    out.append({"record_id": f"{ds.name}:{idx}", "label": label, "has_photo": has_photo})
            return out

    def delete_dataset(self, dataset_name: str) -> bool:
        with self._lock:
            meta = self._datasets.pop(dataset_name, None)
            if not meta:
                return False
            meta.file_path.unlink(missing_ok=True)
            return True

    def clear_all_datasets(self) -> int:
        with self._lock:
            count = len(self._datasets)
            for meta in self._datasets.values():
                meta.file_path.unlink(missing_ok=True)
            self._datasets.clear()
            return count

    def list_datasets(self) -> list[DatasetMeta]:
        with self._lock:
            return list(self._datasets.values())

    def has_data(self) -> bool:
        with self._lock:
            return any(len(ds.rows) > 0 for ds in self._datasets.values())

    def total_records(self) -> int:
        with self._lock:
            return sum(len(ds.rows) for ds in self._datasets.values())

    def count_with_photos(self) -> int:
        with self._lock:
            cnt = 0
            for ds in self._datasets.values():
                for r in ds.rows:
                    photo_val = (r.get(ds.photo_col or "", "") if ds.photo_col else "").strip()
                    sku_val = (r.get(ds.id_col or "", "") if ds.id_col else "").strip()
                    if photo_val or self.find_local_image_path(sku=sku_val, photo_ref=photo_val):
                        cnt += 1
            return cnt

    def _is_in_stock(self, ds: DatasetMeta, row: dict[str, str]) -> bool:
        if not ds.stock_col:
            return True
        val = (row.get(ds.stock_col) or "").strip()
        if not val:
            return True
        norm = normalize_text(val)
        if norm in {"yo'q", "yoq", "нет", "no", "false", "out of stock", "tugagan", "0"}:
            return False
        num = parse_number(val)
        if num is not None:
            return num > 0
        return True

    def build_schema_overview(self) -> str:
        with self._lock:
            if not self._datasets:
                return "Hozircha birorta ham CSV fayl yuklanmagan."
            blocks: list[str] = []
            for ds in self._datasets.values():
                in_stock_rows = [r for r in ds.rows if self._is_in_stock(ds, r)]
                visible_cols = [c for c in ds.columns if c not in {ds.photo_col, ds.barcode_col, ds.keyword_col}]
                lines = [
                    f"- Fayl: '{ds.name}' (sotuvda {len(in_stock_rows)} ta)",
                    f"  Ustunlar: {', '.join(visible_cols)}",
                ]
                col_summaries: list[str] = []
                for col in visible_cols:
                    if col in {ds.desc_col, ds.id_col}:
                        continue
                    vals = [r.get(col, "").strip() for r in in_stock_rows if r.get(col, "").strip()]
                    if not vals:
                        continue
                    if col == ds.price_col:
                        nums = [n for n in (parse_number(v) for v in vals) if n is not None]
                        if nums:
                            col_summaries.append(f"{col}: {min(nums):g}..{max(nums):g}")
                        continue
                    unique_vals = sorted(set(vals))
                    if 1 <= len(unique_vals) <= 18:
                        sample = ", ".join(unique_vals[:12])
                        if len(unique_vals) > 12:
                            sample += ", ..."
                        col_summaries.append(f"{col} [{sample}]")
                if col_summaries:
                    lines.append("  Qiymatlar: " + " | ".join(col_summaries[:6]))
                blocks.append("\n".join(lines))
            return "\n".join(blocks)

    def get_overview_dict(self) -> dict[str, Any]:
        with self._lock:
            datasets_info = []
            for ds in self._datasets.values():
                in_stock = sum(1 for r in ds.rows if self._is_in_stock(ds, r))
                datasets_info.append(
                    {
                        "dataset": ds.name,
                        "total_rows": len(ds.rows),
                        "in_stock_rows": in_stock,
                        "columns": [c for c in ds.columns if c not in {ds.photo_col, ds.barcode_col, ds.keyword_col}],
                    }
                )
            return {"datasets_count": len(datasets_info), "datasets": datasets_info}

    @staticmethod
    def _resolve_column(ds: DatasetMeta, requested_col: str) -> str | None:
        req_norm = normalize_text(requested_col)
        for col in ds.columns:
            if col == requested_col or normalize_text(col) == req_norm:
                return col
        for col in ds.columns:
            if req_norm and req_norm in normalize_text(col):
                return col
        return None

    @staticmethod
    def _value_matches(cell_value: str, filter_value: str) -> bool:
        cell_norm = normalize_text(cell_value)
        filt_norm = normalize_text(filter_value)
        if not filt_norm:
            return True
        if filt_norm.replace(".", "", 1).isdigit():
            cell_num = parse_number(cell_value)
            filt_num = parse_number(filter_value)
            if cell_num is not None and filt_num is not None and abs(cell_num - filt_num) < 1e-6:
                return True
            if re.search(rf"\b{re.escape(filt_norm)}\b", cell_norm):
                return True
        cell_plain = cell_norm.replace("'", "")
        for term in expand_terms(filter_value):
            if term in cell_norm or term.replace("'", "") in cell_plain:
                return True
        return False

    def search_catalog(
        self,
        dataset: str | None = None,
        query: str | None = None,
        filters: list[dict[str, str]] | None = None,
        min_price: float | None = None,
        max_price: float | None = None,
        sort_by: str | None = None,
        sort_order: str = "asc",
        limit: int = 4,
    ) -> list[dict[str, Any]]:
        with self._lock:
            target_datasets = list(self._datasets.values())
            if dataset:
                ds_norm = normalize_text(dataset)
                filtered = [
                    ds for ds in target_datasets
                    if normalize_text(ds.name) == ds_norm or ds_norm in normalize_text(ds.name)
                ]
                if filtered:
                    target_datasets = filtered

            query_tokens = [t for t in normalize_text(query).split() if len(t) >= 2 or t.isdigit()]
            results: list[tuple[int, float, dict[str, Any]]] = []

            for ds in target_datasets:
                sort_col = self._resolve_column(ds, sort_by) if sort_by else ds.price_col
                for idx, row in enumerate(ds.rows, start=1):
                    if not self._is_in_stock(ds, row):
                        continue

                    price_val = parse_number(row.get(ds.price_col)) if ds.price_col else None
                    if min_price is not None and (price_val is None or price_val < float(min_price)):
                        continue
                    if max_price is not None and (price_val is None or price_val > float(max_price)):
                        continue

                    if filters:
                        passed = True
                        for f in filters:
                            col_req = str(f.get("column") or "").strip()
                            val_req = str(f.get("value") or "").strip()
                            if not col_req or not val_req:
                                continue
                            resolved = self._resolve_column(ds, col_req)
                            if resolved is None:
                                if not self._value_matches(" ".join(row.values()), val_req):
                                    passed = False
                                    break
                            elif not self._value_matches(row.get(resolved, ""), val_req):
                                passed = False
                                break
                        if not passed:
                            continue

                    score = 0
                    if query_tokens:
                        row_blob = " ".join(v for k, v in row.items() if k not in {ds.photo_col, ds.barcode_col})
                        row_norm = normalize_text(row_blob)
                        row_plain = row_norm.replace("'", "")
                        matched = 0
                        for tok in query_tokens:
                            expanded = expand_terms(tok)
                            if any(t in row_norm or t.replace("'", "") in row_plain for t in expanded):
                                matched += 1
                        if matched == 0:
                            continue
                        if len(query_tokens) >= 2 and matched < (len(query_tokens) + 1) // 2:
                            continue
                        score = matched * 10 + (20 if matched == len(query_tokens) else 0)

                    sort_key = 0.0
                    if sort_col:
                        num = parse_number(row.get(sort_col))
                        sort_key = num if num is not None else float("inf")
                    elif price_val is not None:
                        sort_key = price_val

                    record_id = f"{ds.name}:{idx}"
                    compact_fields = {
                        k: v for k, v in row.items()
                        if v != "" and k not in {ds.photo_col, ds.keyword_col, ds.barcode_col}
                    }
                    # Har doim rasm topish imkoni bor (URL, file_id, barcode yoki brend+nom)
                    results.append(
                        (
                            score,
                            sort_key,
                            {
                                "record_id": record_id,
                                "dataset": ds.name,
                                "title": row.get(ds.title_col or "", "") if ds.title_col else record_id,
                                "has_photo": True,
                                "fields": compact_fields,
                            },
                        )
                    )

            reverse_sort = str(sort_order).strip().lower() == "desc"
            if query_tokens and not sort_by:
                results.sort(key=lambda x: (-x[0], x[1]))
            else:
                results.sort(key=lambda x: x[1], reverse=reverse_sort)

            capped = max(1, min(int(limit or 4), 10))
            return [item[2] for item in results[:capped]]

    def get_records_by_ids(self, record_ids: list[str]) -> list[dict[str, Any]]:
        with self._lock:
            found: list[dict[str, Any]] = []
            for rid in record_ids:
                if not rid or ":" not in str(rid):
                    continue
                ds_name, idx_str = str(rid).split(":", 1)
                if not idx_str.isdigit():
                    continue
                ds = self._datasets.get(ds_name.strip().lower())
                row_idx = int(idx_str) - 1
                if not ds or row_idx < 0 or row_idx >= len(ds.rows):
                    continue
                row = ds.rows[row_idx]
                found.append(
                    {
                        "record_id": f"{ds.name}:{row_idx + 1}",
                        "dataset": ds.name,
                        "sku": (row.get(ds.id_col or "", "") if ds.id_col else "").strip(),
                        "title": row.get(ds.title_col or "", "") if ds.title_col else f"{ds.name}:{row_idx + 1}",
                        "brand": row.get(ds.brand_col or "", "") if ds.brand_col else "",
                        "barcode": row.get(ds.barcode_col or "", "") if ds.barcode_col else "",
                        "title_col": ds.title_col,
                        "brand_col": ds.brand_col,
                        "price_col": ds.price_col,
                        "price_raw": row.get(ds.price_col, "") if ds.price_col else "",
                        "photo_ref": (row.get(ds.photo_col, "") if ds.photo_col else "").strip(),
                        "photo_col": ds.photo_col,
                        "stock_col": ds.stock_col,
                        "id_col": ds.id_col,
                        "barcode_col": ds.barcode_col,
                        "desc_col": ds.desc_col,
                        "keyword_col": ds.keyword_col,
                        "fields": dict(row),
                    }
                )
            return found

    def _extract_short_specs(self, record: dict[str, Any], header: str, max_specs: int = 2) -> list[str]:
        fields = record.get("fields") or {}
        hidden_cols = {
            record.get("title_col"),
            record.get("brand_col"),
            record.get("price_col"),
            record.get("photo_col"),
            record.get("stock_col"),
            record.get("id_col"),
            record.get("barcode_col"),
            record.get("desc_col"),
            record.get("keyword_col"),
        }
        specs: list[str] = []
        for col, val in fields.items():
            if col in hidden_cols:
                continue
            col_norm = normalize_text(col)
            if any(h in col_norm for h in CATEGORY_HINTS):
                continue
            clean_val = str(val).strip()
            if not clean_val or len(clean_val) > 30:
                continue
            if clean_val.lower() in header.lower():
                continue
            specs.append(clean_val)
            if len(specs) >= max_specs:
                break
        return specs


    def list_categories(self) -> list[dict[str, Any]]:
        """Katalogdagi barcha kategoriyalar va ularning mahsulot sonini tartibli qaytaradi."""
        with self._lock:
            ordered: list[str] = []
            counts: dict[str, int] = {}
            for ds in self._datasets.values():
                cat_col = None
                for col in ds.columns:
                    cn = normalize_text(col)
                    if any(h in cn for h in CATEGORY_HINTS):
                        cat_col = col
                        break
                for row in ds.rows:
                    cname = str(row.get(cat_col, "") if cat_col else ds.name).strip() or "Boshqa"
                    if cname not in counts:
                        ordered.append(cname)
                        counts[cname] = 0
                    counts[cname] += 1
            return [{"index": idx, "name": name, "count": counts[name]} for idx, name in enumerate(ordered)]

    def list_records_by_category(self, category_name: str) -> list[dict[str, Any]]:
        """Berilgan kategoriya bo'yicha barcha mahsulotlarni aniq qaytaradi."""
        target = normalize_text(category_name)
        rids: list[str] = []
        with self._lock:
            for ds in self._datasets.values():
                cat_col = None
                for col in ds.columns:
                    cn = normalize_text(col)
                    if any(h in cn for h in CATEGORY_HINTS):
                        cat_col = col
                        break
                for idx, row in enumerate(ds.rows, start=1):
                    cname = str(row.get(cat_col, "") if cat_col else ds.name).strip() or "Boshqa"
                    if normalize_text(cname) == target:
                        rids.append(f"{ds.name}:{idx}")
        return self.get_records_by_ids(rids)

    def format_product_card(self, record: dict[str, Any], currency: str) -> str:
        """Mahsulot rasmi tagi uchun tartibli, aniq va tushunarli kartochka matnini yaratadi."""
        fields = record.get("fields") or {}
        title = str(record.get("title") or "").strip()
        brand = str(record.get("brand") or "").strip()
        price_raw = record.get("price_raw") or ""
        price_str = format_price(price_raw, currency) if price_raw else "Kelishiladi"

        def _pick(*keys: str) -> str:
            for col, val in fields.items():
                cn = normalize_text(col)
                if any(k in cn for k in keys):
                    v = str(val or "").strip()
                    if v:
                        return v
            return ""

        taste = _pick("tam", "flavor", "vkus", "ta m")
        weight = _pick("vazn", "weight", "ogirlik", "hajm")
        servings = _pick("porsiya", "serving")
        goal = _pick("maqsad", "goal")
        desc = str(fields.get(record.get("desc_col") or "", "")).strip() if record.get("desc_col") else ""

        header = f"🏷 {brand} — {title}" if brand and brand.lower() not in title.lower() else f"🏷 {title}"
        lines = [header, ""]
        if taste:
            lines.append(f"🍓 Ta'mi: {taste}")
        if weight:
            lines.append(f"⚖️ Hajmi: {weight}" + (f" ({servings})" if servings else ""))
        elif servings:
            lines.append(f"🥄 Porsiya: {servings}")
        if goal:
            lines.append(f"🎯 Maqsad: {goal}")
        lines.append(f"💰 Narxi: {price_str}")
        if desc:
            lines.append(f"\n📝 {desc[:260]}")
        return "\n".join(lines)

    def format_short_lead_item(self, record: dict[str, Any], currency: str) -> str:
        title = str(record.get("title") or "").strip()
        specs = self._extract_short_specs(record, title, max_specs=2)
        item = f"{title} ({', '.join(specs)})" if specs else title
        if record.get("price_raw"):
            item += f" — {format_price(record['price_raw'], currency)}"
        return item

    def save_lead(
        self,
        tg_user_id: int,
        tg_username: str | None,
        customer_name: str,
        phone: str,
        interested_items: list[str],
        extra_info: str,
        notes: str,
        location_url: str = "",
    ) -> None:
        with self._lock:
            self.leads_csv_path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not self.leads_csv_path.exists()
            with self.leads_csv_path.open("a", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                if is_new:
                    writer.writerow([
                        "created_at", "tg_user_id", "tg_username",
                        "customer_name", "phone", "interested_items",
                        "extra_info", "location_url", "notes",
                    ])
                writer.writerow([
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    tg_user_id,
                    tg_username or "",
                    customer_name,
                    phone,
                    ", ".join(interested_items),
                    extra_info,
                    location_url,
                    notes,
                ])

    def calculate_records_total(self, records: list[dict[str, Any]]) -> float:
        total = 0.0
        for rec in records:
            num = parse_number(rec.get("price_raw"))
            if num is not None:
                total += num
        return total

    def get_customer_profile(self, tg_user_id: int) -> dict[str, Any]:
        with self._lock:
            if not self.customers_json_path.exists():
                return {}
            try:
                all_data = json.loads(self.customers_json_path.read_text(encoding="utf-8"))
                item = all_data.get(str(tg_user_id))
                return dict(item) if isinstance(item, dict) else {}
            except Exception:
                return {}

    def save_customer_profile(
        self,
        tg_user_id: int,
        customer_name: str = "",
        phone: str = "",
        address: str = "",
        location: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            all_data: dict[str, Any] = {}
            if self.customers_json_path.exists():
                try:
                    loaded = json.loads(self.customers_json_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        all_data = loaded
                except Exception:
                    all_data = {}
            key = str(tg_user_id)
            cur = dict(all_data.get(key) or {})
            if customer_name.strip():
                cur["customer_name"] = customer_name.strip()
            if phone.strip():
                cur["phone"] = phone.strip()
            if address.strip():
                cur["address"] = address.strip()
            if isinstance(location, dict) and location.get("maps_url"):
                cur["location"] = location
            cur["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            all_data[key] = cur
            self.customers_json_path.parent.mkdir(parents=True, exist_ok=True)
            self.customers_json_path.write_text(json.dumps(all_data, ensure_ascii=False, indent=2), encoding="utf-8")
            return cur
