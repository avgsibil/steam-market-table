import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import pandas as pd

from process_lock import ProcessLock
from refresh_expanded_catalog import refresh_from_snapshots
from scanner_db import connect, load_latest_quotes
import sqlite3


class CleanStartTest(unittest.TestCase):
    def test_database_context_closes_file_handle(self):
        with tempfile.TemporaryDirectory() as directory:
            with connect(Path(directory) / "scanner.db") as connection:
                connection.execute("SELECT 1")
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def snapshots(self, root, buff=True):
        name = "AK-47 | Test (Field-Tested)"
        payloads = {
            "buff.data": {name: {"starting_at": {"price": 10}}} if buff else {},
            "market.data": {"success": True, "time": 1795000000,
                            "items": [{"market_hash_name": name, "price": "11", "volume": "5"}]},
            "exchange.data": {"CNY": 7},
            "buff.meta.json": {"last_modified": "Wed, 18 Nov 2026 12:00:00 GMT"},
        }
        for path, value in payloads.items():
            (root / path).write_text(json.dumps(value), encoding="utf-8")
        (root / "rates.data").write_text(
            '<ValCurs><Valute><CharCode>USD</CharCode><Nominal>1</Nominal><Value>80</Value></Valute>'
            '<Valute><CharCode>CNY</CharCode><Nominal>1</Nominal><Value>12</Value></Valute></ValCurs>',
            encoding="utf-8",
        )
        return name

    def test_empty_installation_creates_catalog_database_and_quotes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "snapshots", root / "new installation"
            source.mkdir()
            name = self.snapshots(source)
            summary = refresh_from_snapshots(source, target)
            self.assertEqual(summary["total_catalog"], 1)
            frame = pd.read_csv(target / "scanner_catalog.csv")
            self.assertEqual(frame.iloc[0]["merge_name"], name)
            self.assertTrue(pd.isna(frame.iloc[0]["goods_id"]))
            quotes = load_latest_quotes(target / "scanner.db")
            self.assertEqual(quotes.iloc[0]["market_min_ask_usd_live"], 11)
            self.assertEqual(quotes.iloc[0]["buff_sell_min_cny_live"], 70)
            refresh_from_snapshots(source, target)
            self.assertEqual(len(load_latest_quotes(target / "scanner.db")), 1)

    def test_market_only_bootstrap_does_not_need_buff_session_or_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "snapshots"
            source.mkdir()
            self.snapshots(source, buff=False)
            refresh_from_snapshots(source, root / "app")
            row = load_latest_quotes(root / "app" / "scanner.db").iloc[0]
            self.assertEqual(row["market_min_ask_usd_live"], 11)
            self.assertTrue(pd.isna(row["buff_sell_min_cny_live"]))

    def test_empty_feed_does_not_replace_an_existing_catalog(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "snapshots"
            source.mkdir()
            self.snapshots(source)
            target = root / "app"
            refresh_from_snapshots(source, target)
            original = (target / "scanner_catalog.csv").read_bytes()
            (source / "buff.data").write_text("{}", encoding="utf-8")
            (source / "market.data").write_text('{"items": []}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "no items"):
                refresh_from_snapshots(source, target)
            self.assertEqual((target / "scanner_catalog.csv").read_bytes(), original)

    def test_lock_blocks_another_process_and_releases_on_close(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scanner.lock"
            lock = ProcessLock(path)
            self.assertTrue(lock.acquire())
            code = "from process_lock import ProcessLock; import sys; sys.exit(0 if ProcessLock(sys.argv[1]).acquire() else 2)"
            args = [sys.executable, "-c", code, str(path)]
            self.assertEqual(subprocess.run(args, check=False).returncode, 2)
            lock.close()
            self.assertEqual(subprocess.run(args, check=False).returncode, 0)


if __name__ == "__main__":
    unittest.main()
