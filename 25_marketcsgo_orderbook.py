import argparse
import csv
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

import pandas as pd
import requests

from marketcsgo_orderbook import bid_levels_to_json, parse_bid_levels
from steam_currency_rates import load_steam_currency_rates


INPUT_FILE = Path("merged_full_marketcsgo.csv")
OUTPUT_FILE = Path("marketcsgo_orderbook.csv")
GRAPHQL_URL = "https://market.csgo.com/api/graphql"
CBR_USD_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
FIELDNAMES = [
    "market_hash_name",
    "marketcsgo_bid_levels_json",
    "marketcsgo_bid_level_count",
    "marketcsgo_bid_total_qty",
    "marketcsgo_bid_top_price_usd",
    "marketcsgo_bid_top_price_rub",
    "marketcsgo_bid_top_qty",
    "marketcsgo_bid_1_price_usd",
    "marketcsgo_bid_1_price_rub",
    "marketcsgo_bid_1_qty",
    "marketcsgo_bid_2_price_usd",
    "marketcsgo_bid_2_price_rub",
    "marketcsgo_bid_2_qty",
    "marketcsgo_bid_3_price_usd",
    "marketcsgo_bid_3_price_rub",
    "marketcsgo_bid_3_qty",
    "marketcsgo_orderbook_fetched_at",
]

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


BID_ASK_QUERY = """
query bidAsk($market_hash_name: String!, $phase: String) {
  bidAsk(market_hash_name: $market_hash_name, phase: $phase) {
    bid {
      price
      total
      currency
      __typename
    }
    currency
    __typename
  }
}
"""


def get_usd_to_rub_rate():
    try:
        response = requests.get(CBR_USD_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=(30, 60))
        response.raise_for_status()
        root = ElementTree.fromstring(response.content)
        for valute in root.findall("Valute"):
            if valute.findtext("CharCode") == "USD":
                value = valute.findtext("Value", "").replace(",", ".")
                nominal = valute.findtext("Nominal", "1").replace(",", ".")
                return float(value) / float(nominal)
    except Exception as exc:
        print(f"CBR USD/RUB failed: {exc}. Falling back to steam-currency.ru.")

    return load_steam_currency_rates()["RUB"]


def fetch_bid_ask(session, market_hash_name, max_retries=4):
    payload = {
        "operationName": "bidAsk",
        "variables": {"market_hash_name": market_hash_name},
        "query": BID_ASK_QUERY,
    }

    for attempt in range(1, max_retries + 1):
        response = session.post(
            GRAPHQL_URL,
            params={"lang": "en"},
            json=payload,
            timeout=(30, 90),
        )

        if response.status_code in (403, 429):
            wait_seconds = min(60 * attempt, 300)
            print(f"Market.CSGO {response.status_code}. Waiting {wait_seconds}s...")
            time.sleep(wait_seconds)
            continue

        response.raise_for_status()
        data = response.json()
        if data.get("errors"):
            raise RuntimeError(f"GraphQL errors for {market_hash_name}: {data['errors']}")

        return data.get("data", {}).get("bidAsk", {}).get("bid", []) or []

    raise RuntimeError(f"Market.CSGO bidAsk failed after retries for {market_hash_name}")


def convert_row(market_hash_name, raw_bids, usd_to_rub):
    levels = [
        {"price": bid.get("price"), "qty": bid.get("total", bid.get("qty"))}
        for bid in raw_bids
        if bid.get("price") is not None
    ]
    parsed_levels = parse_bid_levels(levels)

    row = {
        "market_hash_name": market_hash_name,
        "marketcsgo_bid_levels_json": bid_levels_to_json(levels),
        "marketcsgo_bid_level_count": len(parsed_levels),
        "marketcsgo_bid_total_qty": sum(quantity for _, quantity in parsed_levels),
        "marketcsgo_orderbook_fetched_at": datetime.now(timezone.utc).isoformat(),
    }

    for index in range(3):
        number = index + 1
        if index < len(parsed_levels):
            price_usd, quantity = parsed_levels[index]
            row[f"marketcsgo_bid_{number}_price_usd"] = price_usd
            row[f"marketcsgo_bid_{number}_price_rub"] = price_usd * usd_to_rub
            row[f"marketcsgo_bid_{number}_qty"] = quantity
        else:
            row[f"marketcsgo_bid_{number}_price_usd"] = ""
            row[f"marketcsgo_bid_{number}_price_rub"] = ""
            row[f"marketcsgo_bid_{number}_qty"] = ""

    row["marketcsgo_bid_top_price_usd"] = row["marketcsgo_bid_1_price_usd"]
    row["marketcsgo_bid_top_price_rub"] = row["marketcsgo_bid_1_price_rub"]
    row["marketcsgo_bid_top_qty"] = row["marketcsgo_bid_1_qty"]
    return row


def write_rows(output_file, rows):
    with output_file.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)


def load_existing_rows(output_file, resume=False):
    if not resume or not output_file.exists():
        return [], set()

    existing_df = pd.read_csv(output_file, dtype=str)
    rows = existing_df.to_dict("records")
    done_names = set(existing_df.get("market_hash_name", pd.Series(dtype=str)).dropna().astype(str))
    return rows, done_names


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default=str(INPUT_FILE))
    parser.add_argument("--output", default=str(OUTPUT_FILE))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--delay", type=float, default=0.35)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Keep existing output rows and request only names not already saved.",
    )
    args = parser.parse_args()

    input_file = Path(args.input)
    output_file = Path(args.output)
    if not input_file.exists():
        raise SystemExit(f"Input file not found: {input_file}")

    table = pd.read_csv(input_file, dtype=str)
    name_column = "merge_name" if "merge_name" in table.columns else "market_hash_name"
    market_hash_names = (
        table[name_column]
        .dropna()
        .astype(str)
        .map(str.strip)
        .loc[lambda series: series != ""]
        .drop_duplicates()
        .tolist()
    )
    if args.limit:
        market_hash_names = market_hash_names[: args.limit]

    usd_to_rub = get_usd_to_rub_rate()
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Referer": "https://market.csgo.com/en/",
        }
    )

    rows, done_names = load_existing_rows(output_file, resume=args.resume)

    pending_names = [name for name in market_hash_names if name not in done_names]

    print(f"Market.CSGO orderbooks to refresh: {len(pending_names)} of {len(market_hash_names)}")
    for index, market_hash_name in enumerate(pending_names, start=1):
        raw_bids = fetch_bid_ask(session, market_hash_name)
        rows.append(convert_row(market_hash_name, raw_bids, usd_to_rub))
        write_rows(output_file, rows)
        print(f"{index}/{len(pending_names)} {market_hash_name}: {len(raw_bids)} bid levels")
        if args.delay:
            time.sleep(args.delay)

    print(f"USD/RUB: {usd_to_rub:.4f}")
    print(f"Saved {len(rows)} Market.CSGO orderbooks to {output_file}")


if __name__ == "__main__":
    main()
