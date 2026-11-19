"""Build a catalog and SQLite database on an empty installation."""
import json
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import xml.etree.ElementTree as ET

import pandas as pd

from affordable_catalog import build_affordable_catalog
from scanner_db import initialize_database, replace_enabled_catalog, seed_missing_quotes


def refresh_from_snapshots(root, base, max_price_rub=2000):
    root, base = Path(root), Path(base)
    base.mkdir(parents=True, exist_ok=True)
    metadata_file = base / "buff_items_full.csv"
    metadata = (pd.read_csv(metadata_file, low_memory=False) if metadata_file.exists()
                else pd.DataFrame(columns=["market_hash_name", "goods_id"]))
    buff = json.loads((root / "buff.data").read_text(encoding="utf-8"))
    market = json.loads((root / "market.data").read_text(encoding="utf-8"))
    if not market.get("items") and not buff:
        raise RuntimeError("Sources returned no items; existing catalog was not changed")
    rates = {}
    for item in ET.fromstring((root / "rates.data").read_bytes()).findall("Valute"):
        rates[item.findtext("CharCode")] = (
            float(item.findtext("Value").replace(",", "."))
            / float(item.findtext("Nominal").replace(",", "."))
        )
    if not rates.get("USD") or not rates.get("CNY"):
        raise RuntimeError("CBR response is missing USD or CNY exchange rates")
    exchange = json.loads((root / "exchange.data").read_text(encoding="utf-8"))
    usd_to_cny = float(exchange.get("CNY") or rates["USD"] / rates["CNY"])
    meta = json.loads((root / "buff.meta.json").read_text(encoding="utf-8"))
    modified = meta.get("last_modified")
    buff_time = parsedate_to_datetime(modified).isoformat() if modified else ""
    market_time = datetime.fromtimestamp(int(market["time"]), timezone.utc).isoformat()
    fresh = build_affordable_catalog(
        metadata, buff, market, usd_to_rub=rates["USD"], cny_to_rub=rates["CNY"],
        usd_to_cny=usd_to_cny, buff_fetched_at=buff_time,
        market_fetched_at=market_time, max_price_rub=max_price_rub,
    )
    if fresh.empty:
        raise RuntimeError("No skins match the budget; existing catalog was not changed")
    catalog = base / "scanner_catalog.csv"
    old = pd.read_csv(catalog, low_memory=False) if catalog.exists() else fresh.iloc[:0].copy()
    extras = old[~old["merge_name"].isin(fresh["merge_name"])].copy()
    extras["usd_to_rub"], extras["cny_to_rub"] = rates["USD"], rates["CNY"]
    combined = pd.concat([fresh, extras], ignore_index=True).sort_values("merge_name")
    db = base / "scanner.db"
    initialize_database(db)
    replace_enabled_catalog(combined, db)
    seed_missing_quotes(combined, db)
    pending = catalog.with_suffix(".tmp")
    combined.to_csv(pending, index=False, encoding="utf-8-sig")
    pending.replace(catalog)
    summary = {
        "affordable_skins": len(fresh), "total_catalog": len(combined),
        "added_to_table": len(set(fresh.merge_name) - set(old.merge_name)),
        "buff_snapshot": buff_time, "market_snapshot": market_time,
        "usd_rub": rates["USD"], "cny_rub": rates["CNY"],
    }
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return summary
