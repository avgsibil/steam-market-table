import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import requests

from skin_dashboard_data import (
    aggregate_sale_history,
    build_listing_sale_plan,
    fetch_buff_sell_ladder,
    build_scanner_table_html,
    group_price_levels,
    match_instant_sale_ladders,
    resolve_skin_selection,
    skin_name_from_cell_selection,
    skin_name_from_row_selection,
    summarize_plan_for_display,
)


class SkinDashboardDataTest(unittest.TestCase):
    def test_group_price_levels_combines_identical_prices(self):
        items = [{"price": "10.00"}, {"price": "10.00"}, {"price": "10.50"}]

        levels = group_price_levels(items, price_key="price", ascending=True)

        self.assertEqual(levels, [(10.0, 2), (10.5, 1)])

    def test_match_instant_sale_ladders_accounts_for_different_prices_and_quantities(self):
        buff_asks = [(10.0, 1), (11.0, 2), (14.0, 2)]
        market_bids = [(2.0, 2), (1.7, 2)]

        plan = match_instant_sale_ladders(
            buff_asks,
            market_bids,
            cny_to_rub=10.0,
            usd_to_rub=100.0,
            market_fee=0.05,
        )

        self.assertEqual(plan["profitable_quantity"], 4)
        self.assertAlmostEqual(plan["total_cost_rub"], 460.0)
        self.assertAlmostEqual(plan["total_net_rub"], 703.0)
        self.assertAlmostEqual(plan["total_profit_rub"], 243.0)

    def test_unprofitable_instant_sale_keeps_blocked_trade_preview(self):
        plan = match_instant_sale_ladders(
            buff_asks=[(23.5, 1), (24.04, 9)],
            market_bids=[(3.546, 30)],
            cny_to_rub=11.707,
            usd_to_rub=71.172131,
            market_fee=0.05,
        )

        self.assertEqual(plan["profitable_quantity"], 0)
        self.assertEqual(plan["blocked_row"]["buff_price_cny"], 23.5)
        self.assertEqual(plan["blocked_row"]["market_price_usd"], 3.546)
        self.assertEqual(plan["blocked_row"]["quantity"], 1)
        self.assertAlmostEqual(plan["blocked_row"]["profit_per_unit_rub"], -35.356942300300034)
        self.assertAlmostEqual(plan["next_unit_profit_rub"], -35.356942300300034)

    def test_display_summary_uses_blocked_row_when_profitable_plan_is_empty(self):
        plan = match_instant_sale_ladders(
            buff_asks=[(15.92, 3)],
            market_bids=[(1.992, 21)],
            cny_to_rub=11.707,
            usd_to_rub=77.755,
            market_fee=0.05,
        )

        summary = summarize_plan_for_display(plan, market_fee=0.05)

        self.assertTrue(summary["uses_blocked_preview"])
        self.assertEqual(summary["quantity"], 3)
        self.assertAlmostEqual(summary["average_cost_rub"], 186.37544)
        self.assertAlmostEqual(summary["average_net_sale_rub"], 147.143562)
        self.assertLess(summary["total_profit_rub"], 0)
        self.assertLess(summary["roi_pct"], 0)
        self.assertGreater(summary["break_even_buyer_rub"], 0)

    def test_listing_plan_stops_when_next_buff_listing_is_unprofitable(self):
        plan = build_listing_sale_plan(
            buff_asks=[(10.0, 2), (12.0, 2)],
            market_sell_price_usd=1.2,
            cny_to_rub=10.0,
            usd_to_rub=100.0,
            market_fee=0.05,
        )

        self.assertEqual(plan["profitable_quantity"], 2)
        self.assertAlmostEqual(plan["total_profit_rub"], 28.0)

    def test_aggregate_sale_history_filters_period_and_sums_sales(self):
        history = pd.DataFrame(
            [
                {"time": 1_000_000, "price": 2.0, "count": 2},
                {"time": 1_003_600, "price": 4.0, "count": 1},
                {"time": 800_000, "price": 10.0, "count": 5},
            ]
        )

        result = aggregate_sale_history(history, period_hours=48, now_timestamp=1_010_000)

        self.assertEqual(int(result["sales"].sum()), 3)
        self.assertAlmostEqual(result["weighted_price"].dropna().iloc[0], 2.0)

    def test_aggregate_sale_history_omits_empty_buckets_so_price_line_is_continuous(self):
        history = pd.DataFrame(
            [
                {"time": 1_000_000, "price": 2.0, "count": 1},
                {"time": 1_018_000, "price": 3.0, "count": 1},
            ]
        )

        result = aggregate_sale_history(history, period_hours=48, now_timestamp=1_020_000)

        self.assertEqual(result["sales"].tolist(), [1, 1])

    @patch("skin_dashboard_data._buff_session")
    def test_buff_ladder_keeps_loaded_pages_when_later_page_is_rate_limited(self, buff_session):
        first_response = Mock()
        first_response.raise_for_status.return_value = None
        first_response.json.return_value = {
            "code": "OK",
            "data": {
                "items": [{"price": "10.0"}, {"price": "11.0"}],
                "total_count": 25,
                "total_page": 3,
            },
        }
        rate_limited_response = Mock()
        rate_limited_response.raise_for_status.side_effect = requests.HTTPError("429 Too Many Requests")
        buff_session.return_value.get.side_effect = [first_response, rate_limited_response]

        result = fetch_buff_sell_ladder("123", "unused.json", max_pages=3)

        self.assertEqual(result["levels"], [(10.0, 1), (11.0, 1)])
        self.assertEqual(result["items_loaded"], 2)
        self.assertTrue(result["partial"])

    def test_existing_row_selection_does_not_override_new_picker_selection(self):
        selected, last_row = resolve_skin_selection(
            available_names=["Skin A", "Skin B", "Skin C"],
            picker_name="Skin C",
            selected_row_name="Skin B",
            last_selected_row_name="Skin B",
        )

        self.assertEqual(selected, "Skin C")
        self.assertEqual(last_row, "Skin B")

    def test_new_row_selection_opens_that_skin(self):
        selected, last_row = resolve_skin_selection(
            available_names=["Skin A", "Skin B", "Skin C"],
            picker_name="Skin A",
            selected_row_name="Skin B",
            last_selected_row_name=None,
        )

        self.assertEqual(selected, "Skin B")
        self.assertEqual(last_row, "Skin B")

    def test_clicking_any_table_cell_returns_its_skin_name(self):
        selected = skin_name_from_cell_selection(
            ["Skin A", "Skin B", "Skin C"],
            [[1, "Название"]],
        )

        self.assertEqual(selected, "Skin B")

    def test_invalid_cell_selection_is_ignored(self):
        selected = skin_name_from_cell_selection(["Skin A"], [[5, "Цена"]])

        self.assertIsNone(selected)

    def test_clicking_table_row_returns_its_skin_name(self):
        selected = skin_name_from_row_selection(["Skin A", "Skin B", "Skin C"], [1])

        self.assertEqual(selected, "Skin B")

    def test_invalid_row_selection_is_ignored(self):
        selected = skin_name_from_row_selection(["Skin A"], [5])

        self.assertIsNone(selected)

    def test_scanner_table_html_uses_row_links_and_selected_class(self):
        html = build_scanner_table_html(
            [
                {
                    "★": "",
                    "Название": "Skin A",
                    "Steam продаж 7д": 10,
                    "BUFF цена, ₽": 100.0,
                    "BUFF кол-во": 2,
                    "Маркет buy order, ₽": 130.0,
                    "Ордер кол-во": 1,
                    "Маркет продаж 7д": 20,
                    "Чистая прибыль, ₽": 23.5,
                    "ROI, %": 12.3,
                    "Оценка выгодного кол-ва": 1,
                    "Steam": "https://steam.example/skin-a",
                    "BUFF": "https://buff.example/skin-a",
                    "Маркет": "https://market.example/skin-a",
                }
            ],
            selected_name="Skin A",
        )

        self.assertIn('class="scanner-row scanner-row-selected"', html)
        self.assertIn("?selected_skin=Skin%20A", html)
        self.assertIn('class="scanner-row-link" href="?selected_skin=Skin%20A" target="_self"', html)
        self.assertIn('target="_blank"', html)
        self.assertNotIn("st.dataframe", html)

    def test_scanner_component_selects_without_url_navigation(self):
        component_html = Path("components/scanner_table/index.html").read_text(encoding="utf-8")

        self.assertIn("streamlit:setComponentValue", component_html)
        self.assertIn("streamlit:componentReady", component_html)
        self.assertNotIn("selected_skin=", component_html)
        self.assertNotIn("window.location", component_html)


if __name__ == "__main__":
    unittest.main()
