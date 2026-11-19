import tempfile
import unittest
from pathlib import Path

import pandas as pd

from scanner_db import (
    import_legacy_snapshot,
    load_latest_quotes,
    load_status,
    replace_enabled_catalog,
    seed_missing_quotes,
    update_status,
    upsert_buff_quotes,
    upsert_market_quotes,
    upsert_market_asks,
)


class ScannerDatabaseTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "scanner.db"
        frame = pd.DataFrame(
            [
                {
                    "merge_name": "AK-47 | Test (Field-Tested)",
                    "goods_id": "123.0",
                    "exterior": "Field-Tested",
                    "marketcsgo_sales_7d": 30,
                    "buff_sell_min_price_num": 100,
                    "buff_sell_num": 4,
                    "marketcsgo_bid_top_price_usd": 17,
                    "marketcsgo_bid_top_qty": 2,
                    "marketcsgo_min_price_usd": 18,
                    "marketcsgo_bid_levels_json": '[{"price":17,"qty":2}]',
                    "buff_current_price_fetched_at": "2026-08-01T10:00:00+00:00",
                    "marketcsgo_orderbook_fetched_at": "2026-08-01T10:00:00+00:00",
                }
            ]
        )
        import_legacy_snapshot(frame, self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_import_and_live_upsert_replace_current_quote(self):
        upsert_buff_quotes(
            [
                {
                    "item_name": "AK-47 | Test (Field-Tested)",
                    "goods_id": "123",
                    "sell_min_cny": 90,
                    "sell_quantity": 1,
                    "buy_max_cny": 80,
                    "buy_quantity": 2,
                    "fetched_at": "2026-08-01T11:00:00+00:00",
                }
            ],
            self.db_path,
        )
        upsert_market_quotes(
            [
                {
                    "item_name": "AK-47 | Test (Field-Tested)",
                    "best_bid_usd": 18,
                    "best_bid_quantity": 3,
                    "min_ask_usd": 19,
                    "min_ask_quantity": 1,
                    "bid_levels_json": '[{"price":18,"qty":3}]',
                    "ask_levels_json": '[{"price":19,"qty":1}]',
                    "fetched_at": "2026-08-01T11:00:01+00:00",
                }
            ],
            self.db_path,
        )
        quotes = load_latest_quotes(self.db_path)
        self.assertEqual(len(quotes), 1)
        self.assertEqual(quotes.iloc[0]["buff_sell_min_cny_live"], 90)
        self.assertEqual(quotes.iloc[0]["market_best_bid_usd_live"], 18)
        self.assertEqual(quotes.iloc[0]["market_min_ask_usd_live"], 19)

    def test_status_is_upserted(self):
        update_status(
            "buff",
            "ok",
            last_success_at="2026-08-01T11:00:00+00:00",
            rows_updated=1,
            cycle_seconds=2.5,
            db_path=self.db_path,
        )
        status = load_status(self.db_path)
        self.assertEqual(status.iloc[0]["state"], "ok")
        self.assertEqual(status.iloc[0]["rows_updated"], 1)

    def test_bulk_market_ask_does_not_erase_existing_bid(self):
        upsert_market_quotes(
            [
                {
                    "item_name": "AK-47 | Test (Field-Tested)",
                    "best_bid_usd": 18,
                    "best_bid_quantity": 3,
                    "min_ask_usd": 19,
                    "min_ask_quantity": 1,
                    "fetched_at": "2026-08-01T11:00:00+00:00",
                }
            ],
            self.db_path,
        )
        upsert_market_asks(
            [
                {
                    "item_name": "AK-47 | Test (Field-Tested)",
                    "min_ask_usd": 20,
                    "min_ask_quantity": 5,
                    "fetched_at": "2026-08-01T11:01:00+00:00",
                }
            ],
            self.db_path,
        )

        quote = load_latest_quotes(self.db_path).iloc[0]
        self.assertEqual(quote["market_best_bid_usd_live"], 18)
        self.assertEqual(quote["market_min_ask_usd_live"], 20)

    def test_replacing_catalog_disables_missing_rows_and_preserves_live_quote(self):
        upsert_buff_quotes(
            [
                {
                    "item_name": "AK-47 | Test (Field-Tested)",
                    "goods_id": "123",
                    "sell_min_cny": 90,
                    "sell_quantity": 1,
                    "buy_max_cny": 80,
                    "buy_quantity": 2,
                    "fetched_at": "2026-08-01T12:00:00+00:00",
                }
            ],
            self.db_path,
        )
        replacement = pd.DataFrame(
            [
                {
                    "merge_name": "M4A4 | New (Factory New)",
                    "goods_id": "456",
                    "buff_sell_min_price_num": 1,
                    "marketcsgo_min_price_usd": 2,
                }
            ]
        )

        replace_enabled_catalog(replacement, self.db_path)
        seed_missing_quotes(replacement, self.db_path)
        quotes = load_latest_quotes(self.db_path)

        self.assertEqual(quotes["item_name"].tolist(), ["M4A4 | New (Factory New)"])
        self.assertEqual(quotes.iloc[0]["buff_sell_min_cny_live"], 1)


if __name__ == "__main__":
    unittest.main()
