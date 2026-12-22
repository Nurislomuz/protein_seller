from __future__ import annotations

import logging
import sys

from config import load_settings
from csv_catalog import UniversalCSVCatalog
from photo_resolver import resolve_missing_catalog_photos

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    stream=sys.stdout,
)


def main() -> None:
    settings = load_settings()
    catalog = UniversalCSVCatalog(settings)
    catalog.init_storage()

    total = catalog.total_records()
    print(f"=== Mahsulot rasmlarini yuklash ({total} ta mahsulot) ===")
    print(f"Rasmlar papkasi: {catalog.images_dir}")

    saved, checked = resolve_missing_catalog_photos(catalog, pause_sec=0.35, verbose=True)
    with_img = catalog.count_with_photos()
    print(f"\nYakunlandi! Yangi yuklandi: {saved} / {checked} | Jami rasmli: {with_img} / {total}")


if __name__ == "__main__":
    main()
