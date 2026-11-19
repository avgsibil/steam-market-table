import json
import math
from dataclasses import dataclass
from typing import Any

import pandas as pd


@dataclass(frozen=True)
class SaleUnit:
    name: str
    exterior: str
    buff_price_cny: float
    buy_order_usd: float
    cost_rub: float
    gross_rub: float
    net_rub: float
    profit_rub: float


@dataclass(frozen=True)
class OptimizationResult:
    units: list[SaleUnit]
    by_skin: dict[str, dict[str, Any]]
    total_quantity: int
    total_cost_cny: float
    total_cost_rub: float
    total_gross_rub: float
    total_net_rub: float
    total_profit_rub: float


def _to_float(value):
    try:
        if value in (None, "") or pd.isna(value):
            return None
        return float(value)
    except Exception:
        return None


def _to_int(value):
    try:
        if value in (None, "") or pd.isna(value):
            return 0
        return int(float(value))
    except Exception:
        return 0


def parse_bid_levels(raw_value):
    if raw_value is None:
        return []

    if isinstance(raw_value, str):
        if raw_value == "":
            return []
        try:
            raw_levels = json.loads(raw_value)
        except Exception:
            return []
    else:
        if not isinstance(raw_value, (list, tuple)):
            try:
                if pd.isna(raw_value):
                    return []
            except Exception:
                return []
        raw_levels = raw_value

    levels = []
    for level in raw_levels or []:
        price = _to_float(level.get("price"))
        quantity = _to_int(level.get("qty", level.get("total")))
        if price is not None and quantity > 0:
            levels.append((price, quantity))

    return sorted(levels, key=lambda item: item[0], reverse=True)


def bid_levels_to_json(levels):
    normalized = [
        {"price": round(float(price), 6), "qty": int(quantity)}
        for price, quantity in parse_bid_levels(levels)
    ]
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))


def build_sale_units(rows, rub_per_cny, usd_to_rub, market_fee=0.05, budget_cny=None):
    units = []

    for _, row in rows.iterrows():
        buff_price_cny = _to_float(row.get("buff_sell_min_price_num"))
        if not buff_price_cny or buff_price_cny <= 0:
            continue

        if budget_cny is not None and buff_price_cny > budget_cny:
            continue

        max_units_by_budget = math.inf
        if budget_cny is not None:
            max_units_by_budget = int(budget_cny // buff_price_cny)
            if max_units_by_budget <= 0:
                continue

        buff_available = _to_int(row.get("buff_sell_num")) or math.inf
        levels = parse_bid_levels(row.get("marketcsgo_bid_levels_json"))
        if not levels:
            top_price = _to_float(
                row.get("marketcsgo_bid_top_price_usd", row.get("marketcsgo_buy_order_max_usd"))
            )
            top_qty = _to_int(row.get("marketcsgo_bid_top_qty", row.get("marketcsgo_buy_order_top_volume")))
            if top_price is not None and top_qty > 0:
                levels = [(top_price, top_qty)]

        remaining_item_qty = int(min(buff_available, max_units_by_budget))
        if remaining_item_qty <= 0:
            continue

        name = str(row.get("merge_name", row.get("market_hash_name", ""))).strip()
        exterior = "" if pd.isna(row.get("exterior", "")) else str(row.get("exterior", ""))
        cost_rub = buff_price_cny * rub_per_cny

        for buy_order_usd, market_qty in levels:
            quantity = min(int(market_qty), remaining_item_qty)
            if quantity <= 0:
                continue

            gross_rub = buy_order_usd * usd_to_rub
            net_rub = gross_rub * (1 - market_fee)
            profit_rub = net_rub - cost_rub
            if profit_rub > 0:
                units.extend(
                    SaleUnit(
                        name=name,
                        exterior=exterior,
                        buff_price_cny=buff_price_cny,
                        buy_order_usd=buy_order_usd,
                        cost_rub=cost_rub,
                        gross_rub=gross_rub,
                        net_rub=net_rub,
                        profit_rub=profit_rub,
                    )
                    for _ in range(quantity)
                )

            remaining_item_qty -= quantity
            if remaining_item_qty <= 0:
                break

    return units


def optimize_sale_units(units, budget_cny):
    budget_units = int(budget_cny * 100)
    dp = [0.0] * (budget_units + 1)
    keep = [tuple() for _ in range(budget_units + 1)]

    for index, unit in enumerate(units):
        cost_units = int(math.ceil(unit.buff_price_cny * 100))
        if cost_units <= 0 or cost_units > budget_units:
            continue

        for budget in range(budget_units, cost_units - 1, -1):
            value = dp[budget - cost_units] + unit.profit_rub
            if value > dp[budget] + 1e-9:
                dp[budget] = value
                keep[budget] = keep[budget - cost_units] + (index,)

    best_budget = max(range(budget_units + 1), key=lambda value: dp[value])
    selected_units = [units[index] for index in keep[best_budget]]
    return summarize_units(selected_units)


def summarize_units(units):
    by_skin = {}
    for unit in units:
        entry = by_skin.setdefault(
            unit.name,
            {
                "name": unit.name,
                "exterior": unit.exterior,
                "quantity": 0,
                "buff_price_cny": unit.buff_price_cny,
                "cost_rub": 0.0,
                "gross_rub": 0.0,
                "net_rub": 0.0,
                "profit_rub": 0.0,
                "orders_usd": [],
            },
        )
        entry["quantity"] += 1
        entry["cost_rub"] += unit.cost_rub
        entry["gross_rub"] += unit.gross_rub
        entry["net_rub"] += unit.net_rub
        entry["profit_rub"] += unit.profit_rub
        entry["orders_usd"].append(unit.buy_order_usd)

    return OptimizationResult(
        units=units,
        by_skin=by_skin,
        total_quantity=len(units),
        total_cost_cny=sum(unit.buff_price_cny for unit in units),
        total_cost_rub=sum(unit.cost_rub for unit in units),
        total_gross_rub=sum(unit.gross_rub for unit in units),
        total_net_rub=sum(unit.net_rub for unit in units),
        total_profit_rub=sum(unit.profit_rub for unit in units),
    )
