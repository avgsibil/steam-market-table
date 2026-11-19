from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

import pandas as pd
import requests


MARKET_PRICES_URL = "https://market.csgo.com/api/v2/prices/USD.json"
MARKET_CLASS_INSTANCE_URL = "https://market.csgo.com/api/v2/prices/class_instance/USD.json"
CBR_RATES_URL = "https://www.cbr.ru/scripts/XML_daily.asp"


def normalize_name(values: pd.Series) -> pd.Series:
    return values.fillna("").astype(str).str.strip()


def market_frame_from_payload(payload: dict) -> pd.DataFrame:
    rows = []
    for item in payload.get("items", []):
        name = str(item.get("market_hash_name", "")).strip()
        price = pd.to_numeric(item.get("price"), errors="coerce")
        volume = pd.to_numeric(item.get("volume"), errors="coerce")
        if not name or pd.isna(price) or float(price) <= 0:
            continue
        rows.append(
            {
                "merge_name": name,
                "marketcsgo_min_price_usd": float(price),
                "marketcsgo_volume": int(volume) if pd.notna(volume) else 0,
            }
        )
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    return (
        frame.sort_values("marketcsgo_min_price_usd")
        .drop_duplicates("merge_name", keep="first")
        .reset_index(drop=True)
    )


def market_sales_frame_from_payload(payload: dict) -> pd.DataFrame:
    sales_by_name: dict[str, int] = {}
    raw_items = payload.get("items", {})
    values = raw_items.values() if isinstance(raw_items, dict) else raw_items
    for item in values:
        name = str(item.get("market_hash_name", "")).strip()
        sales = pd.to_numeric(item.get("popularity_7d"), errors="coerce")
        if not name or pd.isna(sales):
            continue
        sales_by_name[name] = sales_by_name.get(name, 0) + int(sales)
    return pd.DataFrame(
        {
            "merge_name": list(sales_by_name),
            "marketcsgo_sales_7d": list(sales_by_name.values()),
        }
    )


def build_full_catalog(
    buff_frame: pd.DataFrame,
    market_frame: pd.DataFrame,
    *,
    usd_to_rub: float,
    cny_to_rub: float,
    buff_fetched_at: str,
    market_fetched_at: str,
    min_price_usd: float = 2.0,
    min_market_sales_7d: int = 25,
) -> pd.DataFrame:
    buff = buff_frame.copy()
    buff_name_column = "market_hash_name" if "market_hash_name" in buff else "merge_name"
    buff["merge_name"] = normalize_name(buff[buff_name_column])
    buff["goods_id"] = normalize_name(buff["goods_id"]).str.replace(r"\.0$", "", regex=True)
    buff = buff[(buff["merge_name"] != "") & (buff["goods_id"] != "")]
    buff = buff.drop_duplicates("merge_name", keep="last")

    rename = {
        "sell_min_price": "buff_sell_min_price_num",
        "buy_max_price": "buff_buy_max_price_num",
        "sell_num": "buff_sell_num",
        "buy_num": "buff_buy_num",
    }
    for source, target in rename.items():
        if target not in buff and source in buff:
            buff[target] = buff[source]
    for target in rename.values():
        if target not in buff:
            buff[target] = pd.NA

    market = market_frame.copy()
    market["merge_name"] = normalize_name(market["merge_name"])
    market = market[market["merge_name"] != ""].drop_duplicates("merge_name", keep="last")
    market["marketcsgo_min_price_usd"] = pd.to_numeric(
        market["marketcsgo_min_price_usd"], errors="coerce"
    )
    if "marketcsgo_sales_7d" not in market:
        market["marketcsgo_sales_7d"] = 0
    else:
        market["marketcsgo_sales_7d"] = pd.to_numeric(
            market["marketcsgo_sales_7d"], errors="coerce"
        ).fillna(0)
    market = market[
        (market["marketcsgo_min_price_usd"] >= min_price_usd)
        & (market["marketcsgo_sales_7d"] >= min_market_sales_7d)
    ]

    catalog = pd.merge(buff, market, on="merge_name", how="inner")
    for column in [
        "buff_sell_min_price_num",
        "buff_buy_max_price_num",
        "buff_sell_num",
        "buff_buy_num",
        "marketcsgo_min_price_usd",
        "marketcsgo_volume",
    ]:
        if column in catalog:
            catalog[column] = pd.to_numeric(catalog[column], errors="coerce")

    catalog["buff_sell_min_price_rub"] = catalog["buff_sell_min_price_num"] * cny_to_rub
    catalog["buff_buy_max_price_rub"] = catalog["buff_buy_max_price_num"] * cny_to_rub
    catalog["marketcsgo_min_price_rub"] = catalog["marketcsgo_min_price_usd"] * usd_to_rub
    min_price_rub = min_price_usd * usd_to_rub
    catalog = catalog[catalog["buff_sell_min_price_rub"] >= min_price_rub].copy()
    catalog["buff_current_price_fetched_at"] = buff_fetched_at
    catalog["marketcsgo_prices_updated_at"] = market_fetched_at
    catalog["marketcsgo_orderbook_fetched_at"] = market_fetched_at
    catalog["catalog_source"] = (
        f"BUFF ∩ Market; price >= ${min_price_usd:g}; "
        f"Market sales 7d >= {min_market_sales_7d}"
    )
    return catalog.sort_values("merge_name").reset_index(drop=True)


def fetch_market_prices(session: requests.Session | None = None) -> tuple[pd.DataFrame, str]:
    client = session or requests.Session()
    prices_response = client.get(
        MARKET_PRICES_URL,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=(30, 120),
    )
    prices_response.raise_for_status()
    prices_payload = prices_response.json()
    if prices_payload.get("success") is False:
        raise RuntimeError("Market prices API returned success=false")
    sales_response = client.get(
        MARKET_CLASS_INSTANCE_URL,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=(30, 180),
    )
    sales_response.raise_for_status()
    sales_payload = sales_response.json()
    if sales_payload.get("success") is False:
        raise RuntimeError("Market class/instance API returned success=false")

    market = pd.merge(
        market_frame_from_payload(prices_payload),
        market_sales_frame_from_payload(sales_payload),
        on="merge_name",
        how="left",
    )
    market["marketcsgo_sales_7d"] = market["marketcsgo_sales_7d"].fillna(0).astype(int)
    fetched_at = datetime.fromtimestamp(
        int(prices_payload.get("time") or datetime.now(timezone.utc).timestamp()),
        tz=timezone.utc,
    ).isoformat()
    return market, fetched_at


def fetch_cbr_rates(session: requests.Session | None = None) -> tuple[float, float]:
    client = session or requests.Session()
    response = client.get(
        CBR_RATES_URL,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=(30, 60),
    )
    response.raise_for_status()
    root = ElementTree.fromstring(response.content)
    rates = {}
    for valute in root.findall("Valute"):
        code = valute.findtext("CharCode", "")
        if code not in {"USD", "CNY"}:
            continue
        nominal = float(valute.findtext("Nominal", "1").replace(",", "."))
        value = float(valute.findtext("Value", "0").replace(",", "."))
        rates[code] = value / nominal
    if set(rates) != {"USD", "CNY"}:
        raise RuntimeError("CBR response misses USD or CNY")
    return rates["USD"], rates["CNY"]


def file_timestamp(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
