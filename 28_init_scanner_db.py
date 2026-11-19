from pathlib import Path

import pandas as pd

from scanner_db import (
    DEFAULT_DB_PATH,
    initialize_database,
    replace_enabled_catalog,
    seed_missing_quotes,
)


BASE_DIR = Path(__file__).resolve().parent
FULL_CATALOG_FILE = BASE_DIR / "scanner_catalog.csv"
LEGACY_FILE = BASE_DIR / "merged_full_marketcsgo.csv"


def main():
    data_file = FULL_CATALOG_FILE if FULL_CATALOG_FILE.exists() else LEGACY_FILE
    if not data_file.exists():
        raise SystemExit(f"Missing {data_file.name}")
    frame = pd.read_csv(data_file, low_memory=False)
    initialize_database(DEFAULT_DB_PATH)
    imported = replace_enabled_catalog(frame, DEFAULT_DB_PATH)
    seed_missing_quotes(frame, DEFAULT_DB_PATH)
    print(
        f"Enabled complete catalog in {DEFAULT_DB_PATH.name}: {imported} items "
        f"from {data_file.name}; existing live quotes preserved"
    )


if __name__ == "__main__":
    main()
