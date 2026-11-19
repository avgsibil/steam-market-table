import json
import unittest

from steam_official_market import market_group_key, parse_market_page


class SteamOfficialMarketTests(unittest.TestCase):
    def test_market_group_key_removes_quality_and_exterior(self):
        self.assertEqual(
            market_group_key("StatTrak™ Glock-18 | Vogue (Field-Tested)"),
            "Glock-18 | Vogue",
        )

    def test_parse_embedded_ssr_data(self):
        name = "AK-47 | Elite Build (Field-Tested)"
        data = {
            "loaderData": [
                json.dumps({"filterConfig": {"currency": {"eCurrency": 3, "bWholeUnitsOnly": False}}}),
                json.dumps({"buckets": [{"bucket_id": name, "min_price": "250"}]}),
            ],
            "renderContext": {"queryData": json.dumps({"queries": [{
                "queryKey": ["market", "pricehistory", 730, name],
                "state": {"data": {"prices": [{"time": 990000, "price_median": 2.0, "purchases": 7}]}},
            }]})},
        }
        html = '<script type="application/json" id="valve-ssr-data">' + json.dumps(data) + '</script>'
        rows = parse_market_page(html, wanted_names={name}, now_timestamp=1000000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].currency_code, "EUR")
        self.assertEqual(rows[0].current_native, 2.5)
        self.assertEqual(rows[0].sales_7d, 7)

    def test_ruble_minor_units_with_whole_units_display(self):
        name = "M4A4 | Faded Zebra (Field-Tested)"
        for whole_units in (True, False):
            data = {
                "loaderData": [
                    {"filterConfig": {"currency": {"eCurrency": 5, "bWholeUnitsOnly": whole_units, "strDecimalSymbol": ",", "strThousandsSeparator": " "}}},
                    {"buckets": [{"bucket_id": name, "min_price": "56396", "strPrice": "564 руб." if whole_units else "563,96 руб."}]},
                ],
                "renderContext": {"queryData": {"queries": []}},
            }
            html = '<script id="valve-ssr-data">' + json.dumps(data) + '</script>'
            rows = parse_market_page(html)
            self.assertEqual(rows[0].current_native, 563.96)
            self.assertEqual(rows[0].currency_code, "RUB")

    def test_rejects_mismatched_price_units(self):
        data = {
            "loaderData": [
                {"filterConfig": {"currency": {"eCurrency": 3, "strDecimalSymbol": ","}}},
                {"buckets": [{"bucket_id": "Example", "min_price": "56396", "strPrice": "€5,64"}]},
            ],
            "renderContext": {"queryData": {"queries": []}},
        }
        with self.assertRaisesRegex(ValueError, "price unit mismatch"):
            parse_market_page('<script id="valve-ssr-data">' + json.dumps(data) + '</script>')

    def test_parse_current_price_and_weekly_sales(self):
        name = "Glock-18 | Nuclear Garden (Minimal Wear)"
        loader = [
            json.dumps(
                {
                    "filterConfig": {
                        "currency": {"eCurrency": 6, "bWholeUnitsOnly": False}
                    }
                }
            ),
            json.dumps(
                {
                    "buckets": [
                        {"bucket_id": name, "min_price": "2917"},
                        {"bucket_id": "Another item", "min_price": "100"},
                    ]
                }
            ),
        ]
        query_data = {
            "queries": [
                {
                    "queryKey": ["market", "pricehistory", 730, name],
                    "state": {
                        "data": {
                            "prices": [
                                {"time": 300_000, "price_median": 20, "purchases": 99},
                                {"time": 950_000, "price_median": 30, "purchases": 2},
                                {"time": 990_000, "price_median": 40, "purchases": 3},
                            ]
                        }
                    },
                }
            ]
        }
        context = {"queryData": json.dumps(query_data)}
        html = (
            f"window.SSR.loaderData = {json.dumps(loader)};"
            f"window.SSR.renderContext=JSON.parse({json.dumps(json.dumps(context))});"
        )

        rows = parse_market_page(html, wanted_names={name}, now_timestamp=1_000_000)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].currency_code, "PLN")
        self.assertAlmostEqual(rows[0].current_native, 29.17)
        self.assertEqual(rows[0].sales_7d, 5)
        self.assertAlmostEqual(rows[0].average_7d_native, 36.0)


if __name__ == "__main__":
    unittest.main()
