from __future__ import annotations

import json
import math
import random
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import quote

import requests


STEAM_LISTING_URL = "https://steamcommunity.com/market/listings/730/{name}"
CBR_DAILY_RATES_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
STEAM_CURRENCY_CODES = {
    1: "USD",
    3: "EUR",
    5: "RUB",
    6: "PLN",
    23: "CNY",
}
EXTERIOR_SUFFIX_RE = re.compile(
    r" \((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$"
)
QUALITY_PREFIX_RE = re.compile(r"^(?:StatTrak™|Souvenir)\s+")
_REQUEST_LOCK = threading.Lock()
_NEXT_REQUEST_AT = 0.0


@dataclass(frozen=True)
class SteamOfficialQuote:
    item_name: str
    current_native: float
    average_7d_native: float | None
    sales_7d: int
    currency_code: str


def market_group_key(item_name: str) -> str:
    name = EXTERIOR_SUFFIX_RE.sub("", str(item_name).strip())
    return QUALITY_PREFIX_RE.sub("", name)


def _decode_json_assignment(source: str, marker: str):
    marker_at = source.find(marker)
    if marker_at < 0:
        raise ValueError(f"Steam page misses {marker}")
    value_at = source.find("=", marker_at) + 1
    if value_at <= 0:
        raise ValueError(f"Steam page has an invalid {marker} assignment")
    value, _end = json.JSONDecoder().raw_decode(source[value_at:].lstrip())
    return value


def _decode_render_context(source: str):
    marker = "window.SSR.renderContext"
    marker_at = source.find(marker)
    if marker_at < 0:
        raise ValueError("Steam page misses renderContext")
    value_at = source.find("JSON.parse(", marker_at)
    if value_at < 0:
        raise ValueError("Steam page has an invalid renderContext assignment")
    value_at += len("JSON.parse(")
    encoded, _end = json.JSONDecoder().raw_decode(source[value_at:])
    return json.loads(encoded)


def parse_market_page(
    html: str,
    wanted_names: Iterable[str] | None = None,
    now_timestamp: float | None = None,
) -> list[SteamOfficialQuote]:
    embedded = re.search(
        r'<script\b[^>]*\bid=["\']valve-ssr-data["\'][^>]*>(.*?)</script>',
        html, re.DOTALL,
    )
    ssr_data = json.loads(embedded.group(1)) if embedded else None
    loader_data = ssr_data["loaderData"] if ssr_data else _decode_json_assignment(html, "window.SSR.loaderData")
    decoded_loader = [json.loads(value) if isinstance(value, str) else value for value in loader_data]
    config = next(
        (
            value
            for value in decoded_loader
            if isinstance(value, dict) and isinstance(value.get("filterConfig"), dict)
        ),
        None,
    )
    route = next(
        (
            value
            for value in reversed(decoded_loader)
            if isinstance(value, dict) and isinstance(value.get("buckets"), list)
        ),
        None,
    )
    if config is None or route is None:
        raise ValueError("Steam did not return market buckets")

    currency = config["filterConfig"].get("currency", {})
    currency_id = int(currency.get("eCurrency", 0))
    currency_code = STEAM_CURRENCY_CODES.get(currency_id)
    if not currency_code:
        raise ValueError(f"Unsupported Steam currency id: {currency_id}")
    # min_price is a wallet minor-unit integer for every supported currency.
    # bWholeUnitsOnly controls formatted display, not the min_price unit.
    price_divisor = 100

    context = ssr_data["renderContext"] if ssr_data else _decode_render_context(html)
    query_data = context.get("queryData", {})
    if isinstance(query_data, str):
        query_data = json.loads(query_data)
    histories = {}
    for query in query_data.get("queries", []):
        key = query.get("queryKey") or []
        data = (query.get("state") or {}).get("data")
        if (
            len(key) >= 4
            and key[0:3] == ["market", "pricehistory", 730]
            and isinstance(data, dict)
        ):
            histories[str(key[3])] = data.get("prices") or []

    wanted = set(wanted_names or [])
    cutoff = (now_timestamp if now_timestamp is not None else time.time()) - 7 * 86400
    rows = []
    for bucket in route["buckets"]:
        item_name = str(bucket.get("bucket_id", "")).strip()
        if not item_name or (wanted and item_name not in wanted):
            continue
        try:
            current_native = float(bucket["min_price"]) / price_divisor
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(current_native) or current_native <= 0:
            continue
        formatted = bucket.get("strPrice")
        if formatted:
            numeric = re.search(r"[0-9](?:[0-9.,\s]*[0-9])?", str(formatted))
            if not numeric:
                raise ValueError(f"Cannot verify Steam displayed price: {formatted}")
            displayed = re.sub(r"[^0-9,.]", "", numeric.group(0))
            thousands = currency.get("strThousandsSeparator", "")
            decimal = currency.get("strDecimalSymbol", ".")
            if thousands in (",", ".") and thousands != decimal:
                displayed = displayed.replace(thousands, "")
            if decimal != ".":
                displayed = displayed.replace(decimal, ".")
            try:
                displayed_value = float(displayed)
            except ValueError:
                raise ValueError(f"Cannot verify Steam displayed price: {formatted}")
            tolerance = 1.0 if currency.get("bWholeUnitsOnly") else 0.02
            if abs(displayed_value - current_native) > tolerance:
                raise ValueError(f"Steam price unit mismatch for {item_name}: {current_native} vs {formatted}")

        recent = [point for point in histories.get(item_name, []) if float(point.get("time", 0)) >= cutoff]
        sales_7d = sum(max(0, int(point.get("purchases", 0) or 0)) for point in recent)
        weighted_total = sum(
            float(point.get("price_median", 0) or 0) * int(point.get("purchases", 0) or 0)
            for point in recent
        )
        average_7d_native = weighted_total / sales_7d if sales_7d else None
        rows.append(
            SteamOfficialQuote(
                item_name=item_name,
                current_native=current_native,
                average_7d_native=average_7d_native,
                sales_7d=sales_7d,
                currency_code=currency_code,
            )
        )
    return rows


def fetch_market_group(
    item_name: str,
    wanted_names: Iterable[str] | None = None,
    session: requests.Session | None = None,
    timeout=(20, 120),
    max_retries: int = 6,
    request_interval: float = 3.0,
) -> list[SteamOfficialQuote]:
    global _NEXT_REQUEST_AT
    client = session or requests.Session()
    last_error = None
    for attempt in range(1, max_retries + 1):
        with _REQUEST_LOCK:
            wait_for_slot = max(0.0, _NEXT_REQUEST_AT - time.monotonic())
            if wait_for_slot:
                time.sleep(wait_for_slot)
            _NEXT_REQUEST_AT = time.monotonic() + request_interval
        try:
            response = client.get(
                STEAM_LISTING_URL.format(name=quote(item_name, safe="")),
                headers={
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                    # Steam currently sends the complete new-market SSR payload for
                    # this locale. It contains official buckets and price histories.
                    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
                },
                timeout=timeout,
            )
            if response.status_code == 429:
                raise RuntimeError("Steam HTTP 429")
            response.raise_for_status()
            return parse_market_page(response.text, wanted_names=wanted_names)
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            last_error = exc
            if attempt == max_retries:
                break
            time.sleep(min(15 * attempt, 90) + random.uniform(0.5, 4.0))
    raise RuntimeError(f"Steam page failed after {max_retries} attempts: {last_error}")


def load_cbr_rub_rates(session: requests.Session | None = None) -> tuple[dict[str, float], str]:
    client = session or requests.Session()
    response = client.get(CBR_DAILY_RATES_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    response.raise_for_status()
    root = ET.fromstring(response.content)
    rates = {"RUB": 1.0}
    for node in root.findall("Valute"):
        code = str(node.findtext("CharCode") or "").strip()
        try:
            nominal = float(str(node.findtext("Nominal") or "1").replace(",", "."))
            value = float(str(node.findtext("Value") or "0").replace(",", "."))
        except ValueError:
            continue
        if code and nominal > 0 and value > 0:
            rates[code] = value / nominal
    return rates, str(root.attrib.get("Date", ""))
