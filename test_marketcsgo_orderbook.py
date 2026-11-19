import unittest

import pandas as pd

from marketcsgo_orderbook import (
    bid_levels_to_json,
    build_sale_units,
    optimize_sale_units,
    parse_bid_levels,
)


class MarketCsgoOrderbookTest(unittest.TestCase):
    def test_parse_bid_levels_keeps_price_and_quantity(self):
        levels = parse_bid_levels('[{"price": 2.5, "qty": 3}, {"price": 2.0, "total": 4}]')

        self.assertEqual(levels, [(2.5, 3), (2.0, 4)])

    def test_bid_levels_to_json_accepts_api_level_list(self):
        text = bid_levels_to_json([{"price": 2.5, "total": 3}, {"price": 2.0, "total": 1}])

        self.assertEqual(text, '[{"price":2.5,"qty":3},{"price":2.0,"qty":1}]')

    def test_optimizer_can_choose_multiple_units_of_same_skin(self):
        rows = pd.DataFrame(
            [
                {
                    "merge_name": "Skin A",
                    "exterior": "Field-Tested",
                    "buff_sell_min_price_num": 10.0,
                    "buff_sell_num": 10,
                    "marketcsgo_bid_levels_json": '[{"price": 1.50, "qty": 2}]',
                },
                {
                    "merge_name": "Skin B",
                    "exterior": "Well-Worn",
                    "buff_sell_min_price_num": 19.0,
                    "buff_sell_num": 10,
                    "marketcsgo_bid_levels_json": '[{"price": 2.60, "qty": 1}]',
                },
            ]
        )
        units = build_sale_units(rows, rub_per_cny=10.0, usd_to_rub=100.0, market_fee=0.05)

        result = optimize_sale_units(units, budget_cny=20.0)

        self.assertEqual(result.total_quantity, 2)
        self.assertEqual(result.by_skin["Skin A"]["quantity"], 2)
        self.assertGreater(result.total_profit_rub, 80)


if __name__ == "__main__":
    unittest.main()
