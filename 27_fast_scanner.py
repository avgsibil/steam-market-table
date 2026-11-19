from __future__ import annotations

import argparse
import json
import random
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

from scanner_db import (
    DEFAULT_DB_PATH,
    connect,
    initialize_database,
    update_status,
    upsert_buff_quotes,
    upsert_market_asks,
    upsert_market_quotes,
    upsert_steam_quotes,
    update_steam_sales,
    utc_now_iso,
)
from steam_official_market import fetch_market_group, load_cbr_rub_rates, market_group_key


BASE_DIR = Path(__file__).resolve().parent
BUFF_STATE_FILE = BASE_DIR / "buff_state.json"
BUFF_GOODS_URL = "https://buff.163.com/api/market/goods"
BUFF_AGGREGATE_PRICES_URL = "https://prices.csgotrader.app/latest/buff163.json"
BUFF_AGGREGATE_RATES_URL = "https://prices.csgotrader.app/latest/exchange_rates.json"
STEAM_AGGREGATE_PRICES_URL = "https://prices.csgotrader.app/latest/steam.json"
MARKET_GRAPHQL_URL = "https://market.csgo.com/api/graphql"
MARKET_PRICES_URL = "https://market.csgo.com/api/v2/prices/USD.json"
BUFF_BATCH_SIZE = 20
WRITE_BATCH_SIZE = 20

MARKET_BID_ASK_QUERY = """
query bidAsk($market_hash_name: String!, $phase: String) {
  bidAsk(market_hash_name: $market_hash_name, phase: $phase) {
    bid { price total currency }
    ask { price total currency }
    currency
  }
}
"""


class BuffAccessForbidden(RuntimeError):
    pass


def to_float(value):
    try:
        if value in (None, ""):
            return None
        return float(value)
    except Exception:
        return None


def to_int(value):
    value = to_float(value)
    return int(value) if value is not None else None


def chunks(values, size):
    for index in range(0, len(values), size):
        yield values[index : index + size]


def load_items(db_path=DEFAULT_DB_PATH):
    with connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT i.item_name, i.goods_id
            FROM items i
            LEFT JOIN buff_quotes b ON b.item_name = i.item_name
            LEFT JOIN market_quotes m ON m.item_name = i.item_name
            WHERE i.enabled = 1
            ORDER BY
                CASE
                    WHEN b.sell_min_cny > 0
                    THEN MAX(COALESCE(m.best_bid_usd, 0), COALESCE(m.min_ask_usd, 0))
                         / b.sell_min_cny
                    ELSE 0
                END DESC,
                i.item_name
            """
        ).fetchall()
    return [(row["item_name"], row["goods_id"]) for row in rows]


def load_items_missing_official_steam(db_path=DEFAULT_DB_PATH):
    with connect(db_path) as connection:
        rows = connection.execute(
            """
            SELECT i.item_name
            FROM items i
            LEFT JOIN steam_quotes s ON s.item_name = i.item_name
            WHERE i.enabled = 1 AND s.current_min_rub IS NULL
            ORDER BY i.item_name
            """
        ).fetchall()
    return {row["item_name"] for row in rows}


def count_official_steam_prices(db_path=DEFAULT_DB_PATH):
    with connect(db_path) as connection:
        return int(
            connection.execute(
                "SELECT COUNT(*) FROM steam_quotes WHERE current_min_rub IS NOT NULL"
            ).fetchone()[0]
        )


def load_buff_session(state_file=BUFF_STATE_FILE):
    if not state_file.exists():
        raise RuntimeError(f"BUFF state file not found: {state_file}")
    with state_file.open("r", encoding="utf-8") as file:
        state = json.load(file)
    session = requests.Session()
    for cookie in state.get("cookies", []):
        session.cookies.set(cookie["name"], cookie["value"])
    session.headers.update(
        {
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://buff.163.com/market/csgo",
        }
    )
    return session


def fetch_buff_batch(session, goods_ids, max_retries=5):
    params = {"game": "csgo", "goods_ids": ",".join(goods_ids)}
    last_error = None
    for attempt in range(1, max_retries + 1):
        try:
            response = session.get(BUFF_GOODS_URL, params=params, timeout=(15, 60))
        except requests.RequestException as exc:
            last_error = exc
            if attempt == max_retries:
                break
            wait_seconds = min(2 * attempt, 10) + random.random()
            print(
                f"BUFF network error ({attempt}/{max_retries}); "
                f"waiting {wait_seconds:.1f}s: {exc}",
                flush=True,
            )
            time.sleep(wait_seconds)
            continue
        if response.status_code == 429:
            wait_seconds = min(10 * attempt, 60) + random.random()
            print(f"BUFF 429; waiting {wait_seconds:.1f}s", flush=True)
            time.sleep(wait_seconds)
            continue
        if response.status_code >= 500:
            last_error = RuntimeError(f"BUFF HTTP {response.status_code}")
            wait_seconds = min(3 * attempt, 15) + random.random()
            print(f"BUFF HTTP {response.status_code}; waiting {wait_seconds:.1f}s", flush=True)
            time.sleep(wait_seconds)
            continue
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") == "Login Required":
            raise RuntimeError("BUFF session expired; run 01_buff_login.py")
        if payload.get("code") != "OK":
            code = payload.get("code")
            if code == "Action Forbidden":
                raise BuffAccessForbidden("BUFF returned Action Forbidden")
            if code in {"Internal Server Timeout", "Request Timeout", "System Error"}:
                wait_seconds = min(5 * attempt, 30) + random.random()
                print(f"BUFF {code}; waiting {wait_seconds:.1f}s", flush=True)
                time.sleep(wait_seconds)
                continue
            raise RuntimeError(f"BUFF returned {code}: {payload.get('msg', '')}")
        return payload.get("data", {}).get("items", [])
    detail = f": {last_error}" if last_error else ""
    raise RuntimeError(f"BUFF request failed after {max_retries} retries{detail}")


def run_buff_cycle(db_path=DEFAULT_DB_PATH):
    started = time.monotonic()
    started_at = utc_now_iso()
    updated = 0
    failures = []
    update_status("buff", "running", cycle_started_at=started_at, db_path=db_path)
    try:
        items = load_items(db_path)
        by_goods_id = {str(goods_id).removesuffix(".0"): name for name, goods_id in items if goods_id}
        session = load_buff_session()
        goods_ids = list(by_goods_id)
        for index, batch in enumerate(chunks(goods_ids, BUFF_BATCH_SIZE), start=1):
            try:
                raw_items = fetch_buff_batch(session, batch)
            except Exception as exc:
                if isinstance(exc, BuffAccessForbidden):
                    raise
                if "session expired" in str(exc).lower():
                    raise
                failures.append(f"{','.join(batch)}: {exc}")
                update_status(
                    "buff",
                    "running",
                    rows_updated=updated,
                    cycle_seconds=time.monotonic() - started,
                    last_error=" | ".join(failures[-3:]),
                    db_path=db_path,
                )
                print(
                    f"BUFF batch {index} skipped after retries: {exc}",
                    flush=True,
                )
                session.close()
                session = load_buff_session()
                continue
            fetched_at = utc_now_iso()
            rows = []
            for item in raw_items:
                goods_id = str(item.get("id", "")).removesuffix(".0")
                item_name = by_goods_id.get(goods_id) or str(item.get("market_hash_name", "")).strip()
                if not item_name:
                    continue
                rows.append(
                    {
                        "item_name": item_name,
                        "goods_id": goods_id,
                        "sell_min_cny": to_float(item.get("sell_min_price")),
                        "sell_quantity": to_int(item.get("sell_num")),
                        "buy_max_cny": to_float(item.get("buy_max_price")),
                        "buy_quantity": to_int(item.get("buy_num")),
                        "fetched_at": fetched_at,
                    }
                )
            updated += upsert_buff_quotes(rows, db_path)
            update_status(
                "buff",
                "running",
                rows_updated=updated,
                cycle_seconds=time.monotonic() - started,
                last_error=" | ".join(failures[-3:]),
                db_path=db_path,
            )
            print(
                f"BUFF {index}/{(len(goods_ids) + BUFF_BATCH_SIZE - 1) // BUFF_BATCH_SIZE}: "
                f"{updated}/{len(goods_ids)}",
                flush=True,
            )
            time.sleep(0.8 + random.random() * 0.4)

        elapsed = time.monotonic() - started
        update_status(
            "buff",
            "degraded" if failures else "ok",
            last_success_at=utc_now_iso() if updated else None,
            rows_updated=updated,
            cycle_seconds=elapsed,
            last_error=" | ".join(failures[-3:]),
            db_path=db_path,
        )
        print(
            f"BUFF cycle finished: {updated} rows in {elapsed:.1f}s; "
            f"failed batches={len(failures)}",
            flush=True,
        )
    except Exception as exc:
        update_status(
            "buff",
            "degraded" if updated else "error",
            last_success_at=utc_now_iso() if updated else None,
            rows_updated=updated,
            cycle_seconds=time.monotonic() - started,
            last_error=str(exc),
            db_path=db_path,
        )
        print(f"BUFF cycle failed: {exc}", flush=True)
        raise


def aggregate_snapshot_time(response):
    value = response.headers.get("Last-Modified", "")
    if not value:
        return utc_now_iso()
    try:
        return parsedate_to_datetime(value).isoformat()
    except (TypeError, ValueError, OverflowError):
        return utc_now_iso()


def build_buff_aggregate_rows(items, prices, usd_to_cny, fetched_at):
    rows = []
    for item_name, goods_id in items:
        quote = prices.get(item_name) or {}
        sell_usd = to_float((quote.get("starting_at") or {}).get("price"))
        buy_usd = to_float((quote.get("highest_order") or {}).get("price"))
        if sell_usd is None or sell_usd <= 0:
            continue
        rows.append(
            {
                "item_name": item_name,
                "goods_id": str(goods_id).removesuffix(".0") if goods_id else "",
                "sell_min_cny": round(sell_usd * usd_to_cny, 6),
                "sell_quantity": None,
                "buy_max_cny": round(buy_usd * usd_to_cny, 6)
                if buy_usd is not None and buy_usd > 0
                else None,
                "buy_quantity": None,
                "fetched_at": fetched_at,
            }
        )
    return rows


def run_buff_aggregate_cycle(db_path=DEFAULT_DB_PATH):
    """Refresh BUFF quotes from the public CSGOTrader/Pricempire snapshot.

    The feed is denominated in USD. Values are converted back to CNY because
    the rest of the scanner stores BUFF-native prices in yuan. Listing/order
    quantities are not published by this feed and deliberately remain NULL.
    """
    started = time.monotonic()
    started_at = utc_now_iso()
    update_status("buff", "running", cycle_started_at=started_at, db_path=db_path)
    try:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": "buff-market-scanner/1.0",
                "Accept": "application/json",
            }
        )
        prices_response = session.get(BUFF_AGGREGATE_PRICES_URL, timeout=(15, 90))
        prices_response.raise_for_status()
        rates_response = session.get(BUFF_AGGREGATE_RATES_URL, timeout=(15, 60))
        rates_response.raise_for_status()
        prices = prices_response.json()
        rates = rates_response.json()
        usd_to_cny = to_float(rates.get("CNY"))
        if not isinstance(prices, dict) or not prices:
            raise RuntimeError("BUFF aggregate returned an empty price map")
        if usd_to_cny is None or usd_to_cny <= 0:
            raise RuntimeError("BUFF aggregate returned an invalid USD/CNY rate")

        items = load_items(db_path)
        fetched_at = aggregate_snapshot_time(prices_response)
        rows = build_buff_aggregate_rows(items, prices, usd_to_cny, fetched_at)
        updated = upsert_buff_quotes(rows, db_path)
        missing = max(0, len(items) - updated)
        elapsed = time.monotonic() - started
        state = "агрегатор" if updated == len(items) else "агрегатор: неполные данные"
        detail = (
            f"CSGOTrader/Pricempire snapshot {fetched_at}; "
            f"coverage {updated}/{len(items)}; quantities unavailable"
        )
        update_status(
            "buff",
            state,
            last_success_at=utc_now_iso() if updated else None,
            rows_updated=updated,
            cycle_seconds=elapsed,
            last_error=detail if missing else "",
            db_path=db_path,
        )
        print(
            f"BUFF aggregate cycle finished: {updated}/{len(items)} rows in {elapsed:.1f}s; "
            f"snapshot={fetched_at}",
            flush=True,
        )
    except Exception as exc:
        update_status(
            "buff",
            "error",
            rows_updated=0,
            cycle_seconds=time.monotonic() - started,
            last_error=f"aggregate: {exc}",
            db_path=db_path,
        )
        print(f"BUFF aggregate cycle failed: {exc}", flush=True)
        raise


def build_steam_aggregate_rows(items, prices, fetched_at):
    rows = []
    for item_name, _goods_id in items:
        quote = prices.get(item_name) or {}
        last_24h = to_float(quote.get("last_24h"))
        last_7d = to_float(quote.get("last_7d"))
        if not any(value is not None and value > 0 for value in (last_24h, last_7d)):
            continue
        rows.append(
            {
                "item_name": item_name,
                "last_24h_usd": last_24h if last_24h and last_24h > 0 else None,
                "last_7d_usd": last_7d if last_7d and last_7d > 0 else None,
                "last_30d_usd": to_float(quote.get("last_30d")),
                "last_90d_usd": to_float(quote.get("last_90d")),
                "fetched_at": fetched_at,
            }
        )
    return rows


def run_steam_aggregate_cycle(db_path=DEFAULT_DB_PATH):
    started = time.monotonic()
    started_at = utc_now_iso()
    update_status("steam", "running", cycle_started_at=started_at, db_path=db_path)
    try:
        response = requests.get(
            STEAM_AGGREGATE_PRICES_URL,
            headers={"User-Agent": "buff-market-scanner/1.0", "Accept": "application/json"},
            timeout=(15, 90),
        )
        response.raise_for_status()
        prices = response.json()
        if not isinstance(prices, dict) or not prices:
            raise RuntimeError("Steam aggregate returned an empty price map")
        items = load_items(db_path)
        fetched_at = aggregate_snapshot_time(response)
        rows = build_steam_aggregate_rows(items, prices, fetched_at)
        updated = upsert_steam_quotes(rows, db_path)
        elapsed = time.monotonic() - started
        detail = f"CSGOTrader Steam snapshot {fetched_at}; coverage {updated}/{len(items)}"
        update_status(
            "steam",
            "агрегатор" if updated else "error",
            last_success_at=utc_now_iso() if updated else None,
            rows_updated=updated,
            cycle_seconds=elapsed,
            last_error=detail if updated < len(items) else "",
            db_path=db_path,
        )
        print(
            f"Steam aggregate cycle finished: {updated}/{len(items)} rows in {elapsed:.1f}s; "
            f"snapshot={fetched_at}",
            flush=True,
        )
    except Exception as exc:
        update_status(
            "steam",
            "error",
            rows_updated=0,
            cycle_seconds=time.monotonic() - started,
            last_error=f"aggregate: {exc}",
            db_path=db_path,
        )
        print(f"Steam aggregate cycle failed: {exc}", flush=True)
        raise


def run_steam_official_cycle(db_path=DEFAULT_DB_PATH, workers=2, limit=0, purchase_budget_rub=2000):
    """Collect current asks and seven-day sales from Steam's own market pages."""
    started = time.monotonic()
    started_at = utc_now_iso()
    update_status("steam", "running: официальный Steam", cycle_started_at=started_at, db_path=db_path)
    # Scope Steam requests by purchase prices; Steam prices have no ceiling.
    try:
        rub_rates, rates_date = load_cbr_rub_rates()
        with connect(db_path) as connection:
            eligible = connection.execute(
                """SELECT i.item_name, i.goods_id, s.fetched_at, s.current_min_rub
                FROM items i
                LEFT JOIN buff_quotes b ON b.item_name=i.item_name
                LEFT JOIN market_quotes m ON m.item_name=i.item_name
                LEFT JOIN steam_quotes s ON s.item_name=i.item_name
                WHERE i.enabled=1 AND (
                    (b.sell_min_cny>0 AND b.sell_min_cny*?<=?) OR
                    (m.min_ask_usd>0 AND m.min_ask_usd*?<=?))""",
                (rub_rates['CNY'], purchase_budget_rub, rub_rates['USD'], purchase_budget_rub),
            ).fetchall()
        from affordable_catalog import SKIN_SUFFIX
        eligible = [row for row in eligible if SKIN_SUFFIX.search(row['item_name'])]
        items = [(row['item_name'], row['goods_id']) for row in eligible]
        names = [name for name, _ in items]
        wanted = set(names)
        representatives = {}
        needed_groups = set()
        for row in eligible:
            key = market_group_key(row['item_name'])
            representatives.setdefault(key, row['item_name'])
            # Resume unfinished work without repeating quotes fetched today.
            if not row['current_min_rub'] or (row['fetched_at'] or '') < started_at[:10]:
                needed_groups.add(key)
        group_names = [representative for key, representative in representatives.items() if key in needed_groups]
        print(f"Steam queue: {len(names)} affordable skins; {len(group_names)} groups require refresh", flush=True)
    except Exception as exc:
        update_status('steam', 'error', last_error=str(exc), db_path=db_path)
        raise
    if limit:
        group_names = group_names[:limit]

    updated_names = set()
    failures = []
    try:
        rub_rates, rates_date = load_cbr_rub_rates()
        usd_rub = rub_rates.get("USD")
        if not usd_rub:
            raise RuntimeError("ЦБ РФ не отдал курс USD/RUB")

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {
                pool.submit(fetch_market_group, representative, wanted): representative
                for representative in group_names
            }
            completed = 0
            for future in as_completed(futures):
                representative = futures[future]
                completed += 1
                try:
                    official_quotes = future.result()
                    if not official_quotes:
                        raise RuntimeError("Steam page returned no matching buckets")
                    fetched_at = utc_now_iso()
                    quote_rows = []
                    sales_rows = []
                    for quote_row in official_quotes:
                        rub_per_native = rub_rates.get(quote_row.currency_code)
                        if not rub_per_native:
                            raise RuntimeError(
                                f"ЦБ РФ не отдал курс {quote_row.currency_code}/RUB"
                            )
                        current_rub = quote_row.current_native * rub_per_native
                        average_7d_rub = (
                            quote_row.average_7d_native * rub_per_native
                            if quote_row.average_7d_native is not None
                            else None
                        )
                        quote_rows.append(
                            {
                                "item_name": quote_row.item_name,
                                # This field now stores the official current
                                # minimum ask converted to USD for compatibility
                                # with the existing SQLite schema.
                                "last_24h_usd": current_rub / usd_rub,
                                "last_7d_usd": average_7d_rub / usd_rub
                                if average_7d_rub is not None
                                else None,
                                "last_30d_usd": None,
                                "last_90d_usd": None,
                                "current_min_rub": current_rub,
                                "current_min_native": quote_row.current_native,
                                "currency_code": quote_row.currency_code,
                                "fetched_at": fetched_at,
                            }
                        )
                        sales_rows.append(
                            {
                                "item_name": quote_row.item_name,
                                "steam_sales_7d": quote_row.sales_7d,
                            }
                        )
                        updated_names.add(quote_row.item_name)
                    upsert_steam_quotes(quote_rows, db_path)
                    update_steam_sales(sales_rows, db_path)
                except Exception as exc:
                    failures.append(f"{representative}: {exc}")

                if completed == 1 or completed % 10 == 0 or completed == len(group_names):
                    elapsed = time.monotonic() - started
                    coverage = len(updated_names)
                    update_status(
                        "steam",
                        "running: официальный Steam",
                        rows_updated=coverage,
                        cycle_seconds=elapsed,
                        last_error=" | ".join(failures[-3:]),
                        db_path=db_path,
                    )
                    print(
                        f"Steam official {completed}/{len(group_names)} groups: "
                        f"{coverage}/{len(names)} items; failures={len(failures)}",
                        flush=True,
                    )

        elapsed = time.monotonic() - started
        coverage = len(updated_names)
        state = "официальный Steam" if not failures else "официальный Steam: неполные данные"
        detail = (
            f"Current minimum asks and 7d sales from Steam; CBR rates {rates_date}; "
            f"coverage {coverage}/{len(names)}; failed groups {len(failures)}"
        )
        if failures:
            detail += "; " + " | ".join(failures[-3:])
        update_status(
            "steam",
            state,
            last_success_at=utc_now_iso() if updated_names else None,
            rows_updated=coverage,
            cycle_seconds=elapsed,
            last_error=detail if failures or len(updated_names) < len(names) else "",
            db_path=db_path,
        )
        print(
            f"Steam official cycle finished: {coverage}/{len(names)} items "
            f"in {elapsed:.1f}s; failures={len(failures)}; CBR={rates_date}",
            flush=True,
        )
        if group_names and not updated_names:
            raise RuntimeError("Steam official cycle updated no items")
    except Exception as exc:
        update_status(
            "steam",
            "error" if not updated_names else "официальный Steam: неполные данные",
            last_success_at=utc_now_iso() if updated_names else None,
            rows_updated=len(updated_names),
            cycle_seconds=time.monotonic() - started,
            last_error=str(exc),
            db_path=db_path,
        )
        print(f"Steam official cycle failed: {exc}", flush=True)
        raise


_thread_local = threading.local()


def market_session():
    session = getattr(_thread_local, "market_session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": "Mozilla/5.0",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Referer": "https://market.csgo.com/en/",
            }
        )
        _thread_local.market_session = session
    return session


def normalize_levels(raw_levels, descending):
    grouped = {}
    for level in raw_levels or []:
        price = to_float(level.get("price"))
        quantity = to_int(level.get("total", level.get("qty")))
        if price is None or price <= 0 or not quantity or quantity <= 0:
            continue
        grouped[price] = grouped.get(price, 0) + quantity
    return sorted(grouped.items(), key=lambda value: value[0], reverse=descending)


def levels_json(levels):
    return json.dumps(
        [{"price": round(price, 6), "qty": quantity} for price, quantity in levels],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def fetch_market_quote(item_name, max_retries=4):
    payload = {
        "operationName": "bidAsk",
        "variables": {"market_hash_name": item_name, "phase": ""},
        "query": MARKET_BID_ASK_QUERY,
    }
    for attempt in range(1, max_retries + 1):
        response = market_session().post(
            MARKET_GRAPHQL_URL,
            params={"lang": "en"},
            json=payload,
            timeout=(15, 60),
        )
        if response.status_code in (403, 429):
            time.sleep(min(5 * attempt, 30) + random.random())
            continue
        response.raise_for_status()
        body = response.json()
        if body.get("errors"):
            raise RuntimeError(str(body["errors"]))
        orderbook = body.get("data", {}).get("bidAsk", {}) or {}
        bids = normalize_levels(orderbook.get("bid"), descending=True)
        asks = normalize_levels(orderbook.get("ask"), descending=False)
        return {
            "item_name": item_name,
            "best_bid_usd": bids[0][0] if bids else None,
            "best_bid_quantity": bids[0][1] if bids else None,
            "min_ask_usd": asks[0][0] if asks else None,
            "min_ask_quantity": asks[0][1] if asks else None,
            "bid_levels_json": levels_json(bids),
            "ask_levels_json": levels_json(asks),
            "fetched_at": utc_now_iso(),
        }
    raise RuntimeError(f"Market request failed after retries: {item_name}")


def fetch_market_bulk_asks(item_names):
    response = requests.get(
        MARKET_PRICES_URL,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        timeout=(30, 120),
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("success") is False:
        raise RuntimeError("Market prices API returned success=false")
    wanted = set(item_names)
    fetched_at = utc_now_iso()
    rows = []
    for item in payload.get("items", []):
        item_name = str(item.get("market_hash_name", "")).strip()
        price = to_float(item.get("price"))
        if item_name not in wanted or price is None or price <= 0:
            continue
        rows.append(
            {
                "item_name": item_name,
                "min_ask_usd": price,
                "min_ask_quantity": to_int(item.get("volume")),
                "ask_levels_json": levels_json([(price, to_int(item.get("volume")) or 1)]),
                "fetched_at": fetched_at,
            }
        )
    return rows


def run_market_cycle(db_path=DEFAULT_DB_PATH, workers=4, limit=0):
    started = time.monotonic()
    started_at = utc_now_iso()
    update_status("market", "running", cycle_started_at=started_at, db_path=db_path)
    items = load_items(db_path)
    names = [name for name, _ in items]
    if limit:
        names = names[:limit]
    try:
        rows = fetch_market_bulk_asks(names)
        updated = upsert_market_asks(rows, db_path)
        elapsed = time.monotonic() - started
        update_status(
            "market",
            "ok",
            last_success_at=utc_now_iso(),
            rows_updated=updated,
            cycle_seconds=elapsed,
            db_path=db_path,
        )
        print(
            f"Market bulk cycle finished: {updated}/{len(names)} rows in {elapsed:.1f}s",
            flush=True,
        )
    except Exception as exc:
        update_status(
            "market",
            "error",
            rows_updated=0,
            cycle_seconds=time.monotonic() - started,
            last_error=str(exc),
            db_path=db_path,
        )
        print(f"Market cycle failed: {exc}", flush=True)
        raise


def periodic_loop(name, interval_seconds, callback, stop_event):
    while not stop_event.is_set():
        cycle_started = time.monotonic()
        try:
            callback()
        except Exception:
            pass
        remaining = max(1.0, interval_seconds - (time.monotonic() - cycle_started))
        print(f"{name} next cycle in {remaining:.1f}s", flush=True)
        stop_event.wait(remaining)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--buff-source", choices=("aggregate", "direct"), default="aggregate")
    parser.add_argument("--buff-interval", type=float, default=900.0)
    parser.add_argument("--market-interval", type=float, default=180.0)
    parser.add_argument("--steam-source", choices=("official", "aggregate"), default="official")
    parser.add_argument("--steam-interval", type=float, default=21600.0)
    parser.add_argument("--steam-workers", type=int, default=2)
    parser.add_argument("--steam-limit", type=int, default=0)
    parser.add_argument("--market-workers", type=int, default=4)
    parser.add_argument("--market-limit", type=int, default=0)
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    args = parser.parse_args()

    db_path = Path(args.db)
    from process_lock import ProcessLock
    scanner_lock = ProcessLock(db_path.with_suffix(".scanner.lock"))
    if not scanner_lock.acquire():
        print("Scanner is already running for this database", flush=True)
        return
    initialize_database(db_path)
    if not load_items(db_path):
        raise SystemExit("Database has no enabled items. Run 28_init_scanner_db.py first.")

    buff_callback = run_buff_aggregate_cycle if args.buff_source == "aggregate" else run_buff_cycle
    steam_callback = (
        run_steam_official_cycle if args.steam_source == "official" else run_steam_aggregate_cycle
    )

    def call_steam():
        if args.steam_source == "official":
            return steam_callback(db_path, args.steam_workers, args.steam_limit)
        return steam_callback(db_path)

    if args.once:
        with ThreadPoolExecutor(max_workers=3) as pool:
            buff_future = pool.submit(buff_callback, db_path)
            market_future = pool.submit(
                run_market_cycle,
                db_path,
                args.market_workers,
                args.market_limit,
            )
            steam_future = pool.submit(call_steam)
            buff_future.result()
            market_future.result()
            steam_future.result()
        return

    stop_event = threading.Event()

    def stop_handler(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)

    threads = [
        threading.Thread(
            target=periodic_loop,
            args=("BUFF", args.buff_interval, lambda: buff_callback(db_path), stop_event),
            daemon=True,
        ),
        threading.Thread(
            target=periodic_loop,
            args=("Steam", args.steam_interval, call_steam, stop_event),
            daemon=True,
        ),
        threading.Thread(
            target=periodic_loop,
            args=(
                "Market",
                args.market_interval,
                lambda: run_market_cycle(db_path, args.market_workers, args.market_limit),
                stop_event,
            ),
            daemon=True,
        ),
    ]
    for thread in threads:
        thread.start()
    while not stop_event.is_set():
        stop_event.wait(1)
    for thread in threads:
        thread.join(timeout=10)


if __name__ == "__main__":
    main()
