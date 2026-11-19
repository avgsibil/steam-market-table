import importlib.util
import unittest
from pathlib import Path
from unittest import mock

import requests


def load_scanner_module():
    path = Path(__file__).with_name("27_fast_scanner.py")
    spec = importlib.util.spec_from_file_location("fast_scanner_for_tests", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeResponse:
    status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return {"code": "OK", "data": {"items": [{"id": "2"}]}}


class BuffRecoveryTest(unittest.TestCase):
    def test_buff_aggregate_converts_usd_prices_to_cny(self):
        module = load_scanner_module()
        rows = module.build_buff_aggregate_rows(
            [("one", "1"), ("missing", "2")],
            {
                "one": {
                    "starting_at": {"price": 10},
                    "highest_order": {"price": 8.5},
                }
            },
            7.0,
            "2026-08-18T00:00:00+00:00",
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sell_min_cny"], 70.0)
        self.assertEqual(rows[0]["buy_max_cny"], 59.5)
        self.assertIsNone(rows[0]["sell_quantity"])
        self.assertIsNone(rows[0]["buy_quantity"])

    def test_steam_aggregate_keeps_recent_price_periods(self):
        module = load_scanner_module()
        rows = module.build_steam_aggregate_rows(
            [("one", "1"), ("missing", "2")],
            {"one": {"last_24h": 12.5, "last_7d": 12.0, "last_30d": 11.0}},
            "2026-08-18T00:00:00+00:00",
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["last_24h_usd"], 12.5)
        self.assertEqual(rows[0]["last_7d_usd"], 12.0)
        self.assertEqual(rows[0]["last_30d_usd"], 11.0)

    def test_buff_request_retries_after_connection_error(self):
        module = load_scanner_module()
        session = mock.Mock()
        session.get.side_effect = [requests.ConnectionError("closed"), FakeResponse()]

        with mock.patch.object(module.time, "sleep"):
            result = module.fetch_buff_batch(session, ["2"], max_retries=2)

        self.assertEqual(result, [{"id": "2"}])
        self.assertEqual(session.get.call_count, 2)

    def test_buff_cycle_skips_failed_batch_and_keeps_updating(self):
        module = load_scanner_module()
        session = mock.Mock()
        statuses = []

        def fetch(_session, goods_ids):
            if goods_ids == ["1", "2"]:
                raise RuntimeError("temporary network failure")
            return [{"id": "3", "sell_min_price": "10", "sell_num": 1}]

        with (
            mock.patch.object(module, "BUFF_BATCH_SIZE", 2),
            mock.patch.object(module, "load_items", return_value=[("one", "1"), ("two", "2"), ("three", "3")]),
            mock.patch.object(module, "load_buff_session", return_value=session),
            mock.patch.object(module, "fetch_buff_batch", side_effect=fetch),
            mock.patch.object(module, "upsert_buff_quotes", side_effect=lambda rows, _db: len(rows)),
            mock.patch.object(module, "update_status", side_effect=lambda source, state, **kwargs: statuses.append((state, kwargs))),
            mock.patch.object(module.time, "sleep"),
        ):
            module.run_buff_cycle(Path("unused.db"))

        self.assertEqual(statuses[-1][0], "degraded")
        self.assertEqual(statuses[-1][1]["rows_updated"], 1)
        self.assertIn("temporary network failure", statuses[-1][1]["last_error"])

    def test_buff_cycle_stops_immediately_when_access_is_forbidden(self):
        module = load_scanner_module()
        statuses = []
        with (
            mock.patch.object(module, "load_items", return_value=[("one", "1"), ("two", "2")]),
            mock.patch.object(module, "load_buff_session", return_value=mock.Mock()),
            mock.patch.object(
                module,
                "fetch_buff_batch",
                side_effect=module.BuffAccessForbidden("BUFF returned Action Forbidden"),
            ) as fetch,
            mock.patch.object(
                module,
                "update_status",
                side_effect=lambda source, state, **kwargs: statuses.append((state, kwargs)),
            ),
        ):
            with self.assertRaises(module.BuffAccessForbidden):
                module.run_buff_cycle(Path("unused.db"))

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(statuses[-1][0], "error")


if __name__ == "__main__":
    unittest.main()
