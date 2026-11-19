import unittest

import pandas as pd

from full_catalog import (
    build_full_catalog,
    market_frame_from_payload,
    market_sales_frame_from_payload,
)


class FullCatalogTest(unittest.TestCase):
    def test_market_payload_keeps_every_positive_active_name(self):
        payload = {
            "items": [
                {"market_hash_name": "Cheap", "price": "0.10", "volume": "1"},
                {"market_hash_name": "Unpopular", "price": "2.00", "volume": "1"},
                {"market_hash_name": "Unavailable", "price": "0", "volume": "0"},
            ]
        }

        result = market_frame_from_payload(payload)

        self.assertEqual(result["merge_name"].tolist(), ["Cheap", "Unpopular"])

    def test_catalog_keeps_valid_intersection_without_profit_buy_order_or_steam(self):
        buff = pd.DataFrame(
            [
                {"goods_id": "1", "market_hash_name": "Valid", "sell_min_price": "20"},
                {"goods_id": "2", "market_hash_name": "Cheap BUFF", "sell_min_price": "1"},
                {"goods_id": "3", "market_hash_name": "No Market", "sell_min_price": "100"},
            ]
        )
        market = pd.DataFrame(
            [
                {
                    "merge_name": "Valid",
                    "marketcsgo_min_price_usd": 3,
                    "marketcsgo_volume": 1,
                    "marketcsgo_sales_7d": 25,
                },
                {
                    "merge_name": "Cheap BUFF",
                    "marketcsgo_min_price_usd": 3,
                    "marketcsgo_volume": 1,
                    "marketcsgo_sales_7d": 25,
                },
                {
                    "merge_name": "No BUFF",
                    "marketcsgo_min_price_usd": 100,
                    "marketcsgo_volume": 1,
                    "marketcsgo_sales_7d": 100,
                },
            ]
        )

        result = build_full_catalog(
            buff,
            market,
            usd_to_rub=80,
            cny_to_rub=12,
            buff_fetched_at="2026-08-01T00:00:00+00:00",
            market_fetched_at="2026-08-05T00:00:00+00:00",
        )

        self.assertEqual(result["merge_name"].tolist(), ["Valid"])
        self.assertAlmostEqual(result.iloc[0]["buff_sell_min_price_rub"], 240)
        self.assertEqual(result.iloc[0]["marketcsgo_sales_7d"], 25)

    def test_catalog_filters_market_price_and_sales_but_not_buy_order_or_steam(self):
        buff = pd.DataFrame(
            [
                {"goods_id": "1", "market_hash_name": "Low Market Price", "sell_min_price": 20},
                {"goods_id": "2", "market_hash_name": "Low Sales", "sell_min_price": 20},
                {"goods_id": "3", "market_hash_name": "Allowed", "sell_min_price": 20},
            ]
        )
        market = pd.DataFrame(
            [
                {"merge_name": "Low Market Price", "marketcsgo_min_price_usd": 1.99, "marketcsgo_sales_7d": 100},
                {"merge_name": "Low Sales", "marketcsgo_min_price_usd": 3, "marketcsgo_sales_7d": 24},
                {"merge_name": "Allowed", "marketcsgo_min_price_usd": 3, "marketcsgo_sales_7d": 25},
            ]
        )

        result = build_full_catalog(
            buff,
            market,
            usd_to_rub=80,
            cny_to_rub=12,
            buff_fetched_at="2026-08-01T00:00:00+00:00",
            market_fetched_at="2026-08-05T00:00:00+00:00",
        )

        self.assertEqual(result["merge_name"].tolist(), ["Allowed"])

    def test_market_sales_are_summed_across_class_instances(self):
        payload = {
            "items": {
                "1_1": {"market_hash_name": "Same", "popularity_7d": "10"},
                "1_2": {"market_hash_name": "Same", "popularity_7d": "15"},
            }
        }

        result = market_sales_frame_from_payload(payload)

        self.assertEqual(result.iloc[0]["marketcsgo_sales_7d"], 25)


if __name__ == "__main__":
    unittest.main()
