"""Download public data and build a catalog without saved sessions."""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import requests
from refresh_expanded_catalog import refresh_from_snapshots

BASE = Path(__file__).resolve().parent
URLS = {
    "buff": "https://prices.csgotrader.app/latest/buff163.json",
    "market": "https://market.csgo.com/api/v2/prices/USD.json",
    "exchange": "https://prices.csgotrader.app/latest/exchange_rates.json",
    "rates": "https://www.cbr.ru/scripts/XML_daily.asp",
}


def refresh(base=BASE, max_price_rub=2000):
    with TemporaryDirectory(prefix="skin_catalog_") as folder:
        root = Path(folder)

        def fetch(pair):
            name, url = pair
            try:
                response = requests.get(url, timeout=(15, 60))
                response.raise_for_status()
                if name in {"buff", "market", "exchange"}:
                    payload = response.json()
                    if name == "market" and (payload.get("success") is False or not payload.get("time")):
                        raise RuntimeError("Market returned an unsuccessful or undated response")
                content = response.content
                modified = response.headers.get("Last-Modified")
            except (requests.RequestException, ValueError) as exc:
                if name not in {"buff", "exchange"}:
                    raise
                print(f"Optional {name} source unavailable: {exc}", flush=True)
                content, modified = b"{}", None
            (root / (name + ".data")).write_bytes(content)
            (root / (name + ".meta.json")).write_text(
                json.dumps({"last_modified": modified}), encoding="utf-8"
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(fetch, URLS.items()))
        return refresh_from_snapshots(root, base, max_price_rub=max_price_rub)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-price-rub", type=float, default=2000)
    args = parser.parse_args()
    if args.max_price_rub <= 0:
        parser.error("--max-price-rub must be positive")
    refresh(max_price_rub=args.max_price_rub)


if __name__ == "__main__":
    main()
