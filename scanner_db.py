from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

import pandas as pd


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "scanner.db"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ClosingConnection(sqlite3.Connection):
    """Commit/rollback and release the file handle on leaving a with block."""

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    connection = sqlite3.connect(Path(db_path), timeout=30, factory=ClosingConnection)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=30000")
    return connection


@contextmanager
def transaction(db_path: Path | str = DEFAULT_DB_PATH):
    connection = connect(db_path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    with transaction(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS items (
                item_name TEXT PRIMARY KEY,
                goods_id TEXT UNIQUE,
                exterior TEXT,
                steam_market_url TEXT,
                market_sales_7d INTEGER,
                steam_sales_7d INTEGER,
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS buff_quotes (
                item_name TEXT PRIMARY KEY REFERENCES items(item_name) ON DELETE CASCADE,
                goods_id TEXT NOT NULL,
                sell_min_cny REAL,
                sell_quantity INTEGER,
                buy_max_cny REAL,
                buy_quantity INTEGER,
                fetched_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS market_quotes (
                item_name TEXT PRIMARY KEY REFERENCES items(item_name) ON DELETE CASCADE,
                best_bid_usd REAL,
                best_bid_quantity INTEGER,
                min_ask_usd REAL,
                min_ask_quantity INTEGER,
                bid_levels_json TEXT NOT NULL DEFAULT '[]',
                ask_levels_json TEXT NOT NULL DEFAULT '[]',
                fetched_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS steam_quotes (
                item_name TEXT PRIMARY KEY REFERENCES items(item_name) ON DELETE CASCADE,
                last_24h_usd REAL,
                last_7d_usd REAL,
                last_30d_usd REAL,
                last_90d_usd REAL,
                current_min_rub REAL,
                current_min_native REAL,
                currency_code TEXT,
                fetched_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scanner_status (
                source TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                cycle_started_at TEXT,
                last_success_at TEXT,
                rows_updated INTEGER NOT NULL DEFAULT 0,
                cycle_seconds REAL,
                last_error TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS deal_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_name TEXT NOT NULL REFERENCES items(item_name) ON DELETE CASCADE,
                buff_sell_min_cny REAL,
                market_best_bid_usd REAL,
                market_min_ask_usd REAL,
                observed_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_items_goods_id ON items(goods_id);
            CREATE INDEX IF NOT EXISTS idx_deal_observations_item_time
                ON deal_observations(item_name, observed_at DESC);

            """
        )
        steam_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(steam_quotes)").fetchall()
        }
        for column, column_type in {
            "current_min_rub": "REAL",
            "current_min_native": "REAL",
            "currency_code": "TEXT",
        }.items():
            if column not in steam_columns:
                connection.execute(f"ALTER TABLE steam_quotes ADD COLUMN {column} {column_type}")

        connection.executescript(
            """
            DROP VIEW IF EXISTS latest_scanner_quotes;
            CREATE VIEW latest_scanner_quotes AS
            SELECT
                i.item_name,
                i.goods_id,
                i.exterior,
                i.steam_market_url,
                i.market_sales_7d,
                i.steam_sales_7d,
                b.sell_min_cny AS buff_sell_min_cny_live,
                b.sell_quantity AS buff_sell_quantity_live,
                b.buy_max_cny AS buff_buy_max_cny_live,
                b.buy_quantity AS buff_buy_quantity_live,
                b.fetched_at AS buff_fetched_at_live,
                m.best_bid_usd AS market_best_bid_usd_live,
                m.best_bid_quantity AS market_best_bid_quantity_live,
                m.min_ask_usd AS market_min_ask_usd_live,
                m.min_ask_quantity AS market_min_ask_quantity_live,
                m.bid_levels_json AS market_bid_levels_json_live,
                m.ask_levels_json AS market_ask_levels_json_live,
                m.fetched_at AS market_fetched_at_live,
                s.last_24h_usd AS steam_last_24h_usd_live,
                s.last_7d_usd AS steam_last_7d_usd_live,
                s.last_30d_usd AS steam_last_30d_usd_live,
                s.last_90d_usd AS steam_last_90d_usd_live,
                s.current_min_rub AS steam_current_min_rub_live,
                s.current_min_native AS steam_current_min_native_live,
                s.currency_code AS steam_currency_code_live,
                s.fetched_at AS steam_fetched_at_live
            FROM items i
            LEFT JOIN buff_quotes b ON b.item_name = i.item_name
            LEFT JOIN market_quotes m ON m.item_name = i.item_name
            LEFT JOIN steam_quotes s ON s.item_name = i.item_name
            WHERE i.enabled = 1;
            """
        )


def _text(value) -> str:
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def _float(value):
    try:
        if value in (None, "") or pd.isna(value):
            return None
        return float(value)
    except Exception:
        return None


def _int(value):
    value = _float(value)
    return int(value) if value is not None else None


def import_items_from_frame(frame: pd.DataFrame, db_path: Path | str = DEFAULT_DB_PATH) -> int:
    initialize_database(db_path)
    now = utc_now_iso()
    rows = []
    for _, row in frame.iterrows():
        item_name = _text(row.get("merge_name", row.get("market_hash_name")))
        goods_id = _text(row.get("goods_id")).removesuffix(".0")
        if not item_name or not goods_id:
            continue
        rows.append(
            (
                item_name,
                goods_id,
                _text(row.get("exterior")),
                _text(row.get("steam_market_url")),
                _int(row.get("marketcsgo_sales_7d")),
                _int(row.get("steam_sales_7d")),
                now,
            )
        )

    with transaction(db_path) as connection:
        connection.executemany(
            """
            INSERT INTO items (
                item_name, goods_id, exterior, steam_market_url,
                market_sales_7d, steam_sales_7d, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_name) DO UPDATE SET
                goods_id = excluded.goods_id,
                exterior = excluded.exterior,
                steam_market_url = excluded.steam_market_url,
                market_sales_7d = excluded.market_sales_7d,
                steam_sales_7d = excluded.steam_sales_7d,
                enabled = 1,
                updated_at = excluded.updated_at
            """,
            rows,
        )
    return len(rows)


def replace_enabled_catalog(frame: pd.DataFrame, db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """Make the supplied frame the complete enabled scanner catalog.

    Quotes for items that temporarily leave the catalog are preserved, while
    the view exposes only rows present in the latest BUFF/Market intersection.
    """
    initialize_database(db_path)
    now = utc_now_iso()
    rows = []
    for _, row in frame.iterrows():
        item_name = _text(row.get("merge_name", row.get("market_hash_name")))
        goods_id = _text(row.get("goods_id")).removesuffix(".0")
        if not item_name:
            continue
        rows.append(
            (
                item_name,
                goods_id or None,
                _text(row.get("exterior")),
                _text(row.get("steam_market_url")),
                _int(row.get("marketcsgo_sales_7d")),
                _int(row.get("steam_sales_7d")),
                now,
            )
        )

    with transaction(db_path) as connection:
        connection.execute("UPDATE items SET enabled = 0")
        connection.executemany(
            """
            INSERT INTO items (
                item_name, goods_id, exterior, steam_market_url,
                market_sales_7d, steam_sales_7d, enabled, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(item_name) DO UPDATE SET
                goods_id = excluded.goods_id,
                exterior = excluded.exterior,
                steam_market_url = excluded.steam_market_url,
                market_sales_7d = excluded.market_sales_7d,
                steam_sales_7d = excluded.steam_sales_7d,
                enabled = 1,
                updated_at = excluded.updated_at
            """,
            rows,
        )
    return len(rows)


def seed_missing_quotes(frame: pd.DataFrame, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Seed newly discovered rows without replacing newer live quotes."""
    buff_values = []
    market_values = []
    for _, row in frame.iterrows():
        item_name = _text(row.get("merge_name", row.get("market_hash_name")))
        goods_id = _text(row.get("goods_id")).removesuffix(".0")
        if not item_name:
            continue

        buff_values.append(
            (
                item_name,
                goods_id,
                _float(row.get("buff_sell_min_price_num", row.get("sell_min_price"))),
                _int(row.get("buff_sell_num", row.get("sell_num"))),
                _float(row.get("buff_buy_max_price_num", row.get("buy_max_price"))),
                _int(row.get("buff_buy_num", row.get("buy_num"))),
                _text(row.get("buff_current_price_fetched_at")) or utc_now_iso(),
            )
        )

        min_ask = _float(row.get("marketcsgo_min_price_usd"))
        bid = _float(
            row.get("marketcsgo_bid_top_price_usd", row.get("marketcsgo_buy_order_max_usd"))
        )
        market_values.append(
            (
                item_name,
                bid,
                _int(row.get("marketcsgo_bid_top_qty")),
                min_ask,
                1 if min_ask else None,
                _text(row.get("marketcsgo_bid_levels_json")) or "[]",
                json.dumps(
                    [{"price": min_ask, "qty": 1}] if min_ask else [],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                _text(row.get("marketcsgo_orderbook_fetched_at", row.get("marketcsgo_prices_updated_at")))
                or utc_now_iso(),
            )
        )

    with transaction(db_path) as connection:
        connection.executemany(
            """
            INSERT OR IGNORE INTO buff_quotes (
                item_name, goods_id, sell_min_cny, sell_quantity,
                buy_max_cny, buy_quantity, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            buff_values,
        )
        connection.executemany(
            """
            INSERT OR IGNORE INTO market_quotes (
                item_name, best_bid_usd, best_bid_quantity, min_ask_usd,
                min_ask_quantity, bid_levels_json, ask_levels_json, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            market_values,
        )


def import_legacy_snapshot(frame: pd.DataFrame, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    import_items_from_frame(frame, db_path)
    buff_rows = []
    market_rows = []
    for _, row in frame.iterrows():
        item_name = _text(row.get("merge_name", row.get("market_hash_name")))
        goods_id = _text(row.get("goods_id")).removesuffix(".0")
        if not item_name or not goods_id:
            continue

        buff_time = _text(row.get("buff_current_price_fetched_at")) or utc_now_iso()
        buff_rows.append(
            {
                "item_name": item_name,
                "goods_id": goods_id,
                "sell_min_cny": _float(row.get("buff_sell_min_price_num")),
                "sell_quantity": _int(row.get("buff_sell_num")),
                "buy_max_cny": _float(row.get("buff_buy_max_price_num")),
                "buy_quantity": _int(row.get("buff_buy_num")),
                "fetched_at": buff_time,
            }
        )

        bid_levels = _text(row.get("marketcsgo_bid_levels_json")) or "[]"
        min_ask = _float(row.get("marketcsgo_min_price_usd"))
        ask_levels = json.dumps(
            [{"price": min_ask, "qty": 1}] if min_ask else [],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        market_time = _text(row.get("marketcsgo_orderbook_fetched_at")) or utc_now_iso()
        market_rows.append(
            {
                "item_name": item_name,
                "best_bid_usd": _float(
                    row.get("marketcsgo_bid_top_price_usd", row.get("marketcsgo_buy_order_max_usd"))
                ),
                "best_bid_quantity": _int(row.get("marketcsgo_bid_top_qty")),
                "min_ask_usd": min_ask,
                "min_ask_quantity": 1 if min_ask else None,
                "bid_levels_json": bid_levels,
                "ask_levels_json": ask_levels,
                "fetched_at": market_time,
            }
        )

    upsert_buff_quotes(buff_rows, db_path)
    upsert_market_quotes(market_rows, db_path)


def upsert_buff_quotes(rows: Iterable[Mapping], db_path: Path | str = DEFAULT_DB_PATH) -> int:
    values = [
        (
            row["item_name"],
            str(row["goods_id"]),
            row.get("sell_min_cny"),
            row.get("sell_quantity"),
            row.get("buy_max_cny"),
            row.get("buy_quantity"),
            row.get("fetched_at") or utc_now_iso(),
        )
        for row in rows
    ]
    if not values:
        return 0
    with transaction(db_path) as connection:
        connection.executemany(
            """
            INSERT INTO buff_quotes (
                item_name, goods_id, sell_min_cny, sell_quantity,
                buy_max_cny, buy_quantity, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_name) DO UPDATE SET
                goods_id = excluded.goods_id,
                sell_min_cny = excluded.sell_min_cny,
                sell_quantity = excluded.sell_quantity,
                buy_max_cny = excluded.buy_max_cny,
                buy_quantity = excluded.buy_quantity,
                fetched_at = excluded.fetched_at
            """,
            values,
        )
    return len(values)


def upsert_market_quotes(rows: Iterable[Mapping], db_path: Path | str = DEFAULT_DB_PATH) -> int:
    values = [
        (
            row["item_name"],
            row.get("best_bid_usd"),
            row.get("best_bid_quantity"),
            row.get("min_ask_usd"),
            row.get("min_ask_quantity"),
            row.get("bid_levels_json") or "[]",
            row.get("ask_levels_json") or "[]",
            row.get("fetched_at") or utc_now_iso(),
        )
        for row in rows
    ]
    if not values:
        return 0
    with transaction(db_path) as connection:
        connection.executemany(
            """
            INSERT INTO market_quotes (
                item_name, best_bid_usd, best_bid_quantity, min_ask_usd,
                min_ask_quantity, bid_levels_json, ask_levels_json, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_name) DO UPDATE SET
                best_bid_usd = excluded.best_bid_usd,
                best_bid_quantity = excluded.best_bid_quantity,
                min_ask_usd = excluded.min_ask_usd,
                min_ask_quantity = excluded.min_ask_quantity,
                bid_levels_json = excluded.bid_levels_json,
                ask_levels_json = excluded.ask_levels_json,
                fetched_at = excluded.fetched_at
            """,
            values,
        )
    return len(values)


def upsert_steam_quotes(rows: Iterable[Mapping], db_path: Path | str = DEFAULT_DB_PATH) -> int:
    values = [
        (
            row["item_name"],
            row.get("last_24h_usd"),
            row.get("last_7d_usd"),
            row.get("last_30d_usd"),
            row.get("last_90d_usd"),
            row.get("current_min_rub"),
            row.get("current_min_native"),
            row.get("currency_code"),
            row.get("fetched_at") or utc_now_iso(),
        )
        for row in rows
    ]
    if not values:
        return 0
    with transaction(db_path) as connection:
        connection.executemany(
            """
            INSERT INTO steam_quotes (
                item_name, last_24h_usd, last_7d_usd,
                last_30d_usd, last_90d_usd, current_min_rub,
                current_min_native, currency_code, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_name) DO UPDATE SET
                last_24h_usd = excluded.last_24h_usd,
                last_7d_usd = excluded.last_7d_usd,
                last_30d_usd = excluded.last_30d_usd,
                last_90d_usd = excluded.last_90d_usd,
                current_min_rub = excluded.current_min_rub,
                current_min_native = excluded.current_min_native,
                currency_code = excluded.currency_code,
                fetched_at = excluded.fetched_at
            """,
            values,
        )
    return len(values)


def update_steam_sales(rows: Iterable[Mapping], db_path: Path | str = DEFAULT_DB_PATH) -> int:
    values = [
        (_int(row.get("steam_sales_7d")), _text(row.get("item_name")))
        for row in rows
        if _text(row.get("item_name"))
    ]
    if not values:
        return 0
    with transaction(db_path) as connection:
        connection.executemany(
            "UPDATE items SET steam_sales_7d = ?, updated_at = ? WHERE item_name = ?",
            [(sales, utc_now_iso(), item_name) for sales, item_name in values],
        )
    return len(values)


def upsert_market_asks(rows: Iterable[Mapping], db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """Refresh bulk Market listings without erasing separately collected bids."""
    values = [
        (
            row["item_name"],
            row.get("min_ask_usd"),
            row.get("min_ask_quantity"),
            row.get("ask_levels_json") or "[]",
            row.get("fetched_at") or utc_now_iso(),
        )
        for row in rows
    ]
    if not values:
        return 0
    with transaction(db_path) as connection:
        connection.executemany(
            """
            INSERT INTO market_quotes (
                item_name, best_bid_usd, best_bid_quantity, min_ask_usd,
                min_ask_quantity, bid_levels_json, ask_levels_json, fetched_at
            ) VALUES (?, NULL, NULL, ?, ?, '[]', ?, ?)
            ON CONFLICT(item_name) DO UPDATE SET
                min_ask_usd = excluded.min_ask_usd,
                min_ask_quantity = excluded.min_ask_quantity,
                ask_levels_json = excluded.ask_levels_json,
                fetched_at = excluded.fetched_at
            """,
            values,
        )
    return len(values)


def update_status(
    source: str,
    state: str,
    *,
    cycle_started_at: str | None = None,
    last_success_at: str | None = None,
    rows_updated: int = 0,
    cycle_seconds: float | None = None,
    last_error: str = "",
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    with transaction(db_path) as connection:
        connection.execute(
            """
            INSERT INTO scanner_status (
                source, state, cycle_started_at, last_success_at,
                rows_updated, cycle_seconds, last_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source) DO UPDATE SET
                state = excluded.state,
                cycle_started_at = COALESCE(excluded.cycle_started_at, scanner_status.cycle_started_at),
                last_success_at = COALESCE(excluded.last_success_at, scanner_status.last_success_at),
                rows_updated = excluded.rows_updated,
                cycle_seconds = excluded.cycle_seconds,
                last_error = excluded.last_error
            """,
            (
                source,
                state,
                cycle_started_at,
                last_success_at,
                rows_updated,
                cycle_seconds,
                last_error[:1000],
            ),
        )


def load_latest_quotes(db_path: Path | str = DEFAULT_DB_PATH) -> pd.DataFrame:
    initialize_database(db_path)
    with connect(db_path) as connection:
        return pd.read_sql_query("SELECT * FROM latest_scanner_quotes", connection)


def load_status(db_path: Path | str = DEFAULT_DB_PATH) -> pd.DataFrame:
    initialize_database(db_path)
    with connect(db_path) as connection:
        return pd.read_sql_query("SELECT * FROM scanner_status ORDER BY source", connection)
