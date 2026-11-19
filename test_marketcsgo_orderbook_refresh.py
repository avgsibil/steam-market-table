import csv
import importlib.util
import tempfile
import unittest
from pathlib import Path


def load_orderbook_module():
    module_path = Path(__file__).with_name("25_marketcsgo_orderbook.py")
    spec = importlib.util.spec_from_file_location("marketcsgo_orderbook_refresh", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MarketCsgoOrderbookRefreshTest(unittest.TestCase):
    def test_default_refresh_does_not_skip_existing_names(self):
        module = load_orderbook_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            output_file = Path(temp_dir) / "orderbook.csv"
            with output_file.open("w", newline="", encoding="utf-8-sig") as file:
                writer = csv.DictWriter(file, fieldnames=module.FIELDNAMES)
                writer.writeheader()
                writer.writerow({"market_hash_name": "Skin A"})

            rows, done_names = module.load_existing_rows(output_file, resume=False)

        self.assertEqual(rows, [])
        self.assertEqual(done_names, set())

    def test_resume_keeps_existing_names(self):
        module = load_orderbook_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            output_file = Path(temp_dir) / "orderbook.csv"
            with output_file.open("w", newline="", encoding="utf-8-sig") as file:
                writer = csv.DictWriter(file, fieldnames=module.FIELDNAMES)
                writer.writeheader()
                writer.writerow({"market_hash_name": "Skin A"})

            rows, done_names = module.load_existing_rows(output_file, resume=True)

        self.assertEqual(len(rows), 1)
        self.assertEqual(done_names, {"Skin A"})


if __name__ == "__main__":
    unittest.main()
