import json
import time
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import requests

from marketcsgo_orderbook import parse_bid_levels


MARKET_GRAPHQL_URL = "https://market.csgo.com/api/graphql"
BUFF_SELL_ORDERS_URL = "https://buff.163.com/api/market/goods/sell_order"

MARKET_BID_ASK_QUERY = """
query bidAsk($market_hash_name: String!, $phase: String) {
  bidAsk(market_hash_name: $market_hash_name, phase: $phase) {
    bid { price total currency }
    ask { price total }
    currency
  }
}
"""

MARKET_HISTORY_QUERY = """
query history($market_hash_name: String!, $phase: String) {
  history(market_hash_name: $market_hash_name, phase: $phase) {
    price
    time
    count
    currency
  }
}
"""


def to_float(value):
    try:
        if value in (None, "") or pd.isna(value):
            return None
        return float(value)
    except Exception:
        return None


def to_int(value):
    try:
        if value in (None, "") or pd.isna(value):
            return 0
        return int(float(value))
    except Exception:
        return 0


def resolve_skin_selection(
    available_names,
    picker_name=None,
    selected_row_name=None,
    last_selected_row_name=None,
):
    names = list(available_names or [])
    if not names:
        return None, last_selected_row_name
    if selected_row_name in names and selected_row_name != last_selected_row_name:
        return selected_row_name, selected_row_name
    if picker_name in names:
        return picker_name, last_selected_row_name
    return names[0], last_selected_row_name


def skin_name_from_cell_selection(names, selected_cells):
    if not selected_cells:
        return None
    try:
        row_index = int(selected_cells[0][0])
    except (TypeError, ValueError, IndexError):
        return None
    names = list(names or [])
    if row_index < 0 or row_index >= len(names):
        return None
    return names[row_index]


def skin_name_from_row_selection(names, selected_rows):
    if not selected_rows:
        return None
    try:
        row_index = int(selected_rows[0])
    except (TypeError, ValueError, IndexError):
        return None
    names = list(names or [])
    if row_index < 0 or row_index >= len(names):
        return None
    return names[row_index]


def _format_scanner_value(column, value):
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass

    if column in {"BUFF цена, ₽", "Маркет buy order, ₽", "Чистая прибыль, ₽", "ROI, %"}:
        try:
            return f"{float(value):.2f}"
        except (TypeError, ValueError):
            return str(value)

    if column in {
        "BUFF кол-во",
        "Ордер кол-во",
        "Маркет продаж 7д",
        "Оценка выгодного кол-ва",
    }:
        try:
            return str(int(float(value)))
        except (TypeError, ValueError):
            return str(value)

    return str(value)


def build_scanner_table_html(rows, selected_name=""):
    columns = [
        "★",
        "Название",
        "BUFF цена, ₽",
        "BUFF кол-во",
        "Маркет buy order, ₽",
        "Ордер кол-во",
        "Маркет продаж 7д",
        "Чистая прибыль, ₽",
        "ROI, %",
        "Оценка выгодного кол-ва",
        "BUFF",
        "Маркет",
    ]
    service_labels = {"BUFF": "BUFF", "Маркет": "CSM"}
    numeric_columns = set(columns) - {"★", "Название", "BUFF", "Маркет"}

    header = "".join(f"<th>{escape(column)}</th>" for column in columns)
    body_rows = []
    for row in rows:
        name = str(row.get("Название", ""))
        select_url = f"?selected_skin={quote(name)}"
        row_classes = ["scanner-row"]
        if name == selected_name:
            row_classes.append("scanner-row-selected")

        cells = []
        for column in columns:
            raw_value = row.get(column, "")
            if column in service_labels:
                url = "" if raw_value is None else str(raw_value)
                if url.startswith("http"):
                    cells.append(
                        '<td class="scanner-service-cell">'
                        f'<a class="scanner-service-link" href="{escape(url, quote=True)}" '
                        f'target="_blank" rel="noopener noreferrer">{service_labels[column]}</a>'
                        "</td>"
                    )
                else:
                    cells.append('<td class="scanner-service-cell"></td>')
                continue

            value = _format_scanner_value(column, raw_value)
            cell_class = "scanner-number-cell" if column in numeric_columns else "scanner-text-cell"
            cells.append(
                f'<td class="{cell_class}">'
                f'<a class="scanner-row-link" href="{select_url}" target="_self">{escape(value)}</a>'
                "</td>"
            )

        body_rows.append(
            f'<tr class="{" ".join(row_classes)}">' + "".join(cells) + "</tr>"
        )

    return (
        '<div class="scanner-table-shell">'
        '<table class="scanner-table">'
        f"<thead><tr>{header}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table>"
        "</div>"
    )


def group_price_levels(items, price_key="price", quantity_key=None, ascending=True):
    grouped = {}
    for item in items or []:
        price = to_float(item.get(price_key))
        quantity = to_int(item.get(quantity_key)) if quantity_key else 1
        if price is None or price <= 0 or quantity <= 0:
            continue
        grouped[price] = grouped.get(price, 0) + quantity
    return sorted(grouped.items(), key=lambda level: level[0], reverse=not ascending)


def _empty_plan():
    return {
        "rows": [],
        "blocked_row": None,
        "profitable_quantity": 0,
        "total_cost_rub": 0.0,
        "total_gross_rub": 0.0,
        "total_net_rub": 0.0,
        "total_profit_rub": 0.0,
        "next_unit_profit_rub": None,
    }


def match_instant_sale_ladders(
    buff_asks,
    market_bids,
    cny_to_rub,
    usd_to_rub,
    market_fee=0.05,
):
    plan = _empty_plan()
    ask_levels = [[float(price), int(quantity)] for price, quantity in buff_asks if quantity > 0]
    bid_levels = [[float(price), int(quantity)] for price, quantity in market_bids if quantity > 0]
    ask_index = 0
    bid_index = 0

    while ask_index < len(ask_levels) and bid_index < len(bid_levels):
        ask_price_cny, ask_quantity = ask_levels[ask_index]
        bid_price_usd, bid_quantity = bid_levels[bid_index]
        quantity = min(ask_quantity, bid_quantity)
        cost_rub = ask_price_cny * cny_to_rub
        gross_rub = bid_price_usd * usd_to_rub
        net_rub = gross_rub * (1 - market_fee)
        profit_rub = net_rub - cost_rub

        if profit_rub <= 0:
            plan["next_unit_profit_rub"] = profit_rub
            plan["blocked_row"] = {
                "buff_price_cny": ask_price_cny,
                "market_price_usd": bid_price_usd,
                "quantity": quantity,
                "cost_rub": cost_rub * quantity,
                "gross_rub": gross_rub * quantity,
                "net_rub": net_rub * quantity,
                "profit_rub": profit_rub * quantity,
                "profit_per_unit_rub": profit_rub,
            }
            break

        plan["rows"].append(
            {
                "buff_price_cny": ask_price_cny,
                "market_price_usd": bid_price_usd,
                "quantity": quantity,
                "cost_rub": cost_rub * quantity,
                "gross_rub": gross_rub * quantity,
                "net_rub": net_rub * quantity,
                "profit_rub": profit_rub * quantity,
                "profit_per_unit_rub": profit_rub,
            }
        )
        plan["profitable_quantity"] += quantity
        plan["total_cost_rub"] += cost_rub * quantity
        plan["total_gross_rub"] += gross_rub * quantity
        plan["total_net_rub"] += net_rub * quantity
        plan["total_profit_rub"] += profit_rub * quantity

        ask_levels[ask_index][1] -= quantity
        bid_levels[bid_index][1] -= quantity
        if ask_levels[ask_index][1] <= 0:
            ask_index += 1
        if bid_levels[bid_index][1] <= 0:
            bid_index += 1

    return plan


def build_listing_sale_plan(
    buff_asks,
    market_sell_price_usd,
    cny_to_rub,
    usd_to_rub,
    market_fee=0.05,
):
    plan = _empty_plan()
    gross_rub = market_sell_price_usd * usd_to_rub
    net_rub = gross_rub * (1 - market_fee)

    for ask_price_cny, quantity in buff_asks:
        cost_rub = ask_price_cny * cny_to_rub
        profit_rub = net_rub - cost_rub
        if profit_rub <= 0:
            plan["next_unit_profit_rub"] = profit_rub
            plan["blocked_row"] = {
                "buff_price_cny": ask_price_cny,
                "market_price_usd": market_sell_price_usd,
                "quantity": quantity,
                "cost_rub": cost_rub * quantity,
                "gross_rub": gross_rub * quantity,
                "net_rub": net_rub * quantity,
                "profit_rub": profit_rub * quantity,
                "profit_per_unit_rub": profit_rub,
            }
            break

        plan["rows"].append(
            {
                "buff_price_cny": ask_price_cny,
                "market_price_usd": market_sell_price_usd,
                "quantity": quantity,
                "cost_rub": cost_rub * quantity,
                "gross_rub": gross_rub * quantity,
                "net_rub": net_rub * quantity,
                "profit_rub": profit_rub * quantity,
                "profit_per_unit_rub": profit_rub,
            }
        )
        plan["profitable_quantity"] += quantity
        plan["total_cost_rub"] += cost_rub * quantity
        plan["total_gross_rub"] += gross_rub * quantity
        plan["total_net_rub"] += net_rub * quantity
        plan["total_profit_rub"] += profit_rub * quantity

    return plan


def summarize_plan_for_display(plan, market_fee=0.05):
    rows = list(plan.get("rows") or [])
    uses_blocked_preview = False
    if not rows and plan.get("blocked_row"):
        rows = [plan["blocked_row"]]
        uses_blocked_preview = True

    quantity = sum(to_int(row.get("quantity")) for row in rows)
    total_cost_rub = sum(to_float(row.get("cost_rub")) or 0.0 for row in rows)
    total_net_rub = sum(to_float(row.get("net_rub")) or 0.0 for row in rows)
    total_profit_rub = sum(to_float(row.get("profit_rub")) or 0.0 for row in rows)

    average_cost_rub = total_cost_rub / quantity if quantity else 0.0
    average_net_sale_rub = total_net_rub / quantity if quantity else 0.0
    roi_pct = total_profit_rub / total_cost_rub * 100 if total_cost_rub else 0.0
    break_even_buyer_rub = average_cost_rub / (1 - market_fee) if average_cost_rub else 0.0

    return {
        "rows": rows,
        "uses_blocked_preview": uses_blocked_preview,
        "quantity": quantity,
        "total_cost_rub": total_cost_rub,
        "total_net_rub": total_net_rub,
        "total_profit_rub": total_profit_rub,
        "average_cost_rub": average_cost_rub,
        "average_net_sale_rub": average_net_sale_rub,
        "roi_pct": roi_pct,
        "break_even_buyer_rub": break_even_buyer_rub,
    }


def estimate_profitable_quantity(row, market_fee=0.05):
    buff_price_rub = to_float(row.get("buff_sell_min_price_rub"))
    buff_quantity = to_int(row.get("buff_sell_num"))
    if not buff_price_rub or buff_quantity <= 0:
        return 0

    usd_to_rub = infer_usd_to_rub(pd.DataFrame([row]))
    if not usd_to_rub:
        return 0

    levels = parse_bid_levels(row.get("marketcsgo_bid_levels_json"))
    profitable = 0
    for price_usd, quantity in levels:
        if price_usd * usd_to_rub * (1 - market_fee) <= buff_price_rub:
            break
        profitable += quantity
        if profitable >= buff_quantity:
            return buff_quantity
    return min(profitable, buff_quantity)


def aggregate_sale_history(history, period_hours, now_timestamp=None):
    if history is None or len(history) == 0:
        return pd.DataFrame(columns=["timestamp", "weighted_price", "sales"])

    frame = history.copy()
    for column in ["time", "price", "count"]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna(subset=["time", "price"]).copy()
    frame["count"] = frame["count"].fillna(1).clip(lower=1)
    now_timestamp = now_timestamp or datetime.now(timezone.utc).timestamp()
    frame = frame[frame["time"] >= now_timestamp - period_hours * 3600].copy()
    if frame.empty:
        return pd.DataFrame(columns=["timestamp", "weighted_price", "sales"])

    frame["timestamp"] = pd.to_datetime(frame["time"], unit="s", utc=True)
    frame["weighted_total"] = frame["price"] * frame["count"]
    frequency = "1h" if period_hours <= 48 else ("4h" if period_hours <= 24 * 7 else "1D")
    grouped = (
        frame.set_index("timestamp")
        .resample(frequency)
        .agg(sales=("count", "sum"), weighted_total=("weighted_total", "sum"))
        .reset_index()
    )
    grouped = grouped[grouped["sales"] > 0].copy()
    grouped["weighted_price"] = grouped["weighted_total"] / grouped["sales"].replace(0, pd.NA)
    return grouped[["timestamp", "weighted_price", "sales"]]


def infer_usd_to_rub(table):
    pairs = []
    for rub_column, usd_column in [
        ("marketcsgo_buy_order_max_rub", "marketcsgo_buy_order_max_usd"),
        ("marketcsgo_min_price_rub", "marketcsgo_min_price_usd"),
    ]:
        if rub_column in table.columns and usd_column in table.columns:
            rub = pd.to_numeric(table[rub_column], errors="coerce")
            usd = pd.to_numeric(table[usd_column], errors="coerce")
            pairs.append((rub / usd).replace([float("inf"), -float("inf")], pd.NA))
    if not pairs:
        return None
    values = pd.concat(pairs).dropna()
    return float(values.median()) if not values.empty else None


def infer_cny_to_rub(table):
    if "buff_sell_min_price_rub" not in table.columns or "buff_sell_min_price_num" not in table.columns:
        return None
    rub = pd.to_numeric(table["buff_sell_min_price_rub"], errors="coerce")
    cny = pd.to_numeric(table["buff_sell_min_price_num"], errors="coerce")
    values = (rub / cny).replace([float("inf"), -float("inf")], pd.NA).dropna()
    return float(values.median()) if not values.empty else None


def _buff_session(state_file):
    with Path(state_file).open("r", encoding="utf-8") as file:
        state = json.load(file)
    session = requests.Session()
    for cookie in state.get("cookies", []):
        session.cookies.set(cookie["name"], cookie["value"])
    session.headers.update(
        {
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://buff.163.com/market/csgo",
        }
    )
    return session


def fetch_buff_sell_ladder(goods_id, state_file, max_pages=10):
    session = _buff_session(state_file)
    items = []
    total_count = 0
    partial_reason = ""

    for page_num in range(1, max_pages + 1):
        try:
            response = session.get(
                BUFF_SELL_ORDERS_URL,
                params={
                    "game": "csgo",
                    "goods_id": str(goods_id).split(".")[0],
                    "page_num": page_num,
                    "sort_by": "default",
                    "mode": "",
                    "allow_tradable_cooldown": 1,
                },
                timeout=(30, 90),
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("code") != "OK":
                raise RuntimeError(f"BUFF returned {payload.get('code')}")
        except Exception as exc:
            if not items:
                raise
            partial_reason = str(exc)
            break
        data = payload.get("data", {})
        page_items = data.get("items", [])
        items.extend(page_items)
        total_count = to_int(data.get("total_count"))
        if page_num >= to_int(data.get("total_page")) or not page_items:
            break
        time.sleep(0.25)

    return {
        "levels": group_price_levels(items, price_key="price", ascending=True),
        "items_loaded": len(items),
        "total_count": total_count,
        "partial": bool(partial_reason),
        "partial_reason": partial_reason,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def _market_graphql(operation_name, query, market_hash_name):
    response = requests.post(
        MARKET_GRAPHQL_URL,
        params={"lang": "en"},
        json={
            "operationName": operation_name,
            "variables": {"market_hash_name": market_hash_name, "phase": ""},
            "query": query,
        },
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Referer": "https://market.csgo.com/en/",
        },
        timeout=(30, 90),
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("errors"):
        raise RuntimeError(str(payload["errors"]))
    return payload.get("data", {})


def fetch_market_dashboard(market_hash_name):
    bid_ask = _market_graphql("bidAsk", MARKET_BID_ASK_QUERY, market_hash_name).get("bidAsk", {})
    history = _market_graphql("history", MARKET_HISTORY_QUERY, market_hash_name).get("history", [])
    return {
        "bids": group_price_levels(bid_ask.get("bid", []), "price", "total", ascending=False),
        "asks": group_price_levels(bid_ask.get("ask", []), "price", "total", ascending=True),
        "history": pd.DataFrame(history),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
