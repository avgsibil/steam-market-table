"""Cross-platform launcher; Ctrl+C stops the processes started here."""
import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen
import webbrowser

from process_lock import ProcessLock
from scanner_db import initialize_database, replace_enabled_catalog, seed_missing_quotes

BASE = Path(__file__).resolve().parent


def load_refresh():
    spec = importlib.util.spec_from_file_location("catalog_refresh", BASE / "29_refresh_full_catalog.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.refresh


def prepare(max_price_rub=2000, refresh=False):
    import pandas as pd
    catalog = BASE / "scanner_catalog.csv"
    if refresh or not catalog.exists():
        try:
            load_refresh()(base=BASE, max_price_rub=max_price_rub)
        except Exception:
            if not catalog.exists():
                raise
            print("Catalog refresh failed; using saved catalog with original quote dates.")
    frame = pd.read_csv(catalog, low_memory=False)
    if frame.empty:
        raise RuntimeError("Catalog is empty")
    initialize_database(BASE / "scanner.db")
    replace_enabled_catalog(frame, BASE / "scanner.db")
    seed_missing_quotes(frame, BASE / "scanner.db")


def healthy(port):
    try:
        with urlopen(f"http://127.0.0.1:{port}/_stcore/health", timeout=1) as response:
            return response.status == 200 and response.read().strip() == b"ok"
    except (URLError, TimeoutError, OSError):
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8501)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--refresh-catalog", action="store_true")
    parser.add_argument("--max-price-rub", type=float, default=2000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or args.max_price_rub <= 0:
        parser.error("Invalid port or budget")
    os.chdir(BASE)
    url = f"http://127.0.0.1:{args.port}"
    if not args.prepare_only and healthy(args.port):
        print(f"An existing Streamlit application is already available at {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return
    launch_lock = ProcessLock(BASE / ".launcher.lock")
    if not launch_lock.acquire():
        raise SystemExit("Project launcher is already running")
    children = []
    try:
        prepare(args.max_price_rub, args.refresh_catalog)
        if args.prepare_only:
            print("Catalog and SQLite database are ready")
            return
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        children.append(subprocess.Popen([sys.executable, "-u", str(BASE / "27_fast_scanner.py")], env=env))
        ui = subprocess.Popen([
            sys.executable, "-m", "streamlit", "run", str(BASE / "10_streamlit_app.py"),
            "--server.headless=true", "--server.address=127.0.0.1", f"--server.port={args.port}",
        ], env=env)
        children.append(ui)
        for _ in range(60):
            if ui.poll() is not None:
                raise RuntimeError("Streamlit stopped before it became ready")
            if healthy(args.port):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Streamlit did not become ready within 30 seconds")
        print(f"Table: {url}. Keep this window open; Ctrl+C stops the application.", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        while ui.poll() is None:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Stopping application...")
    finally:
        for process in reversed(children):
            if process.poll() is None:
                process.terminate()
        for process in children:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        launch_lock.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Startup failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
