from pathlib import Path
from urllib.parse import quote
from html import escape
from datetime import datetime, timezone

import altair as alt
import pandas as pd
import streamlit as st
from streamlit.components.v1 import declare_component

from marketcsgo_orderbook import parse_bid_levels
from scanner_db import DEFAULT_DB_PATH, load_latest_quotes, load_status
from skin_dashboard_data import (
    aggregate_sale_history,
    build_listing_sale_plan,
    estimate_profitable_quantity,
    fetch_buff_sell_ladder,
    fetch_market_dashboard,
    infer_cny_to_rub,
    infer_usd_to_rub,
    match_instant_sale_ladders,
    summarize_plan_for_display,
)


BASE_DIR = Path(__file__).resolve().parent
FULL_CATALOG_FILE = BASE_DIR / "scanner_catalog.csv"
LEGACY_DATA_FILE = BASE_DIR / "merged_full_marketcsgo.csv"
DATA_FILE = FULL_CATALOG_FILE if FULL_CATALOG_FILE.exists() else LEGACY_DATA_FILE
FAVORITES_FILE = BASE_DIR / "favorites.csv"
BUFF_STATE_FILE = BASE_DIR / "buff_state.json"
MARKET_FEE = 0.05
MARKET_LISTING_TICK_USD = 0.001
MAX_LIVE_AGE_SECONDS = 300
scanner_table_component = declare_component(
    "scanner_table",
    path=BASE_DIR / "components" / "scanner_table",
)


def load_favorites():
    if not FAVORITES_FILE.exists():
        return set()
    try:
        favorites = pd.read_csv(FAVORITES_FILE, dtype=str)
    except Exception:
        return set()
    if "skin_name" not in favorites.columns:
        return set()
    return set(favorites["skin_name"].dropna().astype(str))


def save_favorites(names):
    pd.DataFrame({"skin_name": sorted(names)}).to_csv(
        FAVORITES_FILE,
        index=False,
        encoding="utf-8-sig",
    )


def to_number(data, columns):
    for column in columns:
        if column in data.columns:
            data[column] = pd.to_numeric(data[column], errors="coerce")


def safe_float(value, default=0.0):
    try:
        if value in (None, "") or pd.isna(value):
            return default
        return float(value)
    except Exception:
        return default


def safe_int(value, default=0):
    return int(safe_float(value, default))


def build_steam_link(name, existing_url):
    if isinstance(existing_url, str) and existing_url.startswith("http"):
        return existing_url
    return f"https://steamcommunity.com/market/listings/730/{quote(str(name))}"


def build_buff_link(goods_id):
    if pd.isna(goods_id) or str(goods_id).strip() == "":
        return ""
    normalized_id = str(goods_id).strip().split(".")[0]
    return f"https://buff.163.com/goods/{normalized_id}?from=market#tab=selling"


def build_market_link(name):
    return f"https://market.csgo.com/en/{quote(str(name).strip())}"


def apply_skin_name_filter(data, search_value):
    query = str(search_value or "").strip()
    if not query:
        return data
    names = data["skin_name"].astype(str)
    exact = names.str.casefold() == query.casefold()
    if exact.any():
        return data[exact]
    return data[names.str.contains(query, case=False, regex=False, na=False)]


def first_existing_series(data, columns, default=0.0):
    result = pd.Series(default, index=data.index, dtype=float)
    has_value = pd.Series(False, index=data.index)
    for column in columns:
        if column not in data.columns:
            continue
        values = pd.to_numeric(data[column], errors="coerce")
        use = values.notna() & ~has_value
        result.loc[use] = values.loc[use]
        has_value |= values.notna()
    return result


def seconds_old(values):
    timestamps = pd.to_datetime(values, errors="coerce", utc=True)
    now = pd.Timestamp.now(tz="UTC")
    return (now - timestamps).dt.total_seconds()


def load_scanner_data():
    legacy = pd.read_csv(DATA_FILE, low_memory=False)
    if not DEFAULT_DB_PATH.exists():
        return legacy
    try:
        live = load_latest_quotes(DEFAULT_DB_PATH)
    except Exception:
        return legacy
    if live.empty:
        return legacy
    live = live.rename(columns={"item_name": "merge_name"})
    result = pd.merge(legacy, live, on="merge_name", how="left", suffixes=("", "_db"))

    replacements = {
        "goods_id": "goods_id_db",
        "exterior": "exterior_db",
        "steam_market_url": "steam_market_url_db",
        "marketcsgo_sales_7d": "market_sales_7d",
        "steam_sales_7d": "steam_sales_7d_db",
        "steam_last_24h_usd": "steam_last_24h_usd_live",
        "steam_last_7d_usd": "steam_last_7d_usd_live",
        "steam_last_30d_usd": "steam_last_30d_usd_live",
        "steam_current_min_rub": "steam_current_min_rub_live",
        "steam_current_min_native": "steam_current_min_native_live",
        "steam_currency_code": "steam_currency_code_live",
        "steam_price_fetched_at": "steam_fetched_at_live",
        "buff_sell_min_price_num": "buff_sell_min_cny_live",
        "buff_sell_num": "buff_sell_quantity_live",
        "buff_buy_max_price_num": "buff_buy_max_cny_live",
        "buff_buy_num": "buff_buy_quantity_live",
        "marketcsgo_bid_top_price_usd": "market_best_bid_usd_live",
        "marketcsgo_bid_top_qty": "market_best_bid_quantity_live",
        "marketcsgo_min_price_usd": "market_min_ask_usd_live",
        "marketcsgo_bid_levels_json": "market_bid_levels_json_live",
        "buff_current_price_fetched_at": "buff_fetched_at_live",
        "marketcsgo_orderbook_fetched_at": "market_fetched_at_live",
    }
    for target, source in replacements.items():
        if source not in result.columns:
            continue
        if target not in result.columns:
            result[target] = result[source]
        else:
            result[target] = result[source].combine_first(result[target])
    return result


def levels_frame(levels, native_currency, native_to_rub):
    rows = []
    cumulative_quantity = 0
    cumulative_value = 0.0
    for price, quantity in levels:
        cumulative_quantity += int(quantity)
        cumulative_value += float(price) * int(quantity) * native_to_rub
        rows.append(
            {
                f"Цена, {native_currency}": float(price),
                "Цена, ₽": float(price) * native_to_rub,
                "Кол-во": int(quantity),
                "Накоплено": cumulative_quantity,
                "Сумма, ₽": cumulative_value,
            }
        )
    return pd.DataFrame(rows)


def plan_frame(plan):
    display_rows = plan["rows"]
    if not display_rows and plan.get("blocked_row"):
        display_rows = [plan["blocked_row"]]

    rows = [
        {
            "BUFF, ¥": row["buff_price_cny"],
            "Маркет, $": row["market_price_usd"],
            "Кол-во": row["quantity"],
            "Прибыль/шт., ₽": row["profit_per_unit_rub"],
            "Прибыль, ₽": row["profit_rub"],
        }
        for row in display_rows
    ]
    return pd.DataFrame(
        rows,
        columns=["BUFF, ¥", "Маркет, $", "Кол-во", "Прибыль/шт., ₽", "Прибыль, ₽"],
    )


def fallback_buff_ladder(row):
    price = safe_float(row.get("buff_sell_min_price_num"))
    return [(price, 1)] if price > 0 else []


def fallback_market_bids(row):
    levels = parse_bid_levels(row.get("marketcsgo_bid_levels_json"))
    if levels:
        return levels
    price = safe_float(
        row.get("marketcsgo_bid_top_price_usd"),
        safe_float(row.get("marketcsgo_buy_order_max_usd")),
    )
    quantity = safe_int(row.get("marketcsgo_bid_top_qty"), 1)
    return [(price, quantity)] if price > 0 and quantity > 0 else []


def fallback_market_asks(row):
    price = safe_float(row.get("marketcsgo_min_price_usd"))
    return [(price, 1)] if price > 0 else []


def show_ladder(frame, native_currency, height=370):
    st.dataframe(
        frame.head(40),
        hide_index=True,
        width="stretch",
        height=height,
        column_config={
            f"Цена, {native_currency}": st.column_config.NumberColumn(
                f"Цена, {native_currency}",
                format="%.3f" if native_currency == "$" else "%.2f",
            ),
            "Цена, ₽": st.column_config.NumberColumn("Цена, ₽", format="%.2f"),
            "Сумма, ₽": st.column_config.NumberColumn("Сумма, ₽", format="%.2f"),
        },
    )


@st.cache_data(ttl=30, show_spinner=False)
def cached_buff_ladder(goods_id):
    return fetch_buff_sell_ladder(goods_id, BUFF_STATE_FILE, max_pages=10)


@st.cache_data(ttl=30, show_spinner=False)
def cached_market_dashboard(skin_name):
    return fetch_market_dashboard(skin_name)


st.set_page_config(page_title="Маркет → Steam", layout="wide")
st.markdown(
    """
    <style>
    :root {
        --soft-green-bg: #07110d;
        --soft-green-panel: #0d1812;
        --soft-green-panel-2: #121f17;
        --soft-green-line: #274231;
        --soft-green-muted: #91a99a;
        --soft-green-text: #edf7f0;
        --soft-green-accent: #83c79a;
        --soft-green-accent-2: #5fae79;
        --soft-green-selected: #193826;
    }
    html, body, .stApp, [data-testid="stAppViewContainer"] {
        background: var(--soft-green-bg);
        color: var(--soft-green-text);
    }
    [data-testid="stHeader"] {
        display: none !important;
        height: 0 !important;
    }
    [data-testid="stToolbar"],
    [data-testid="stDecoration"],
    #MainMenu {
        display: none !important;
    }
    .block-container,
    [data-testid="stMainBlockContainer"] {
        width: 100% !important;
        max-width: none !important;
        padding: 1.1rem 14px 2rem !important;
    }
    h1, h2, h3, h4, label, p, span {
        color: var(--soft-green-text);
    }
    a {
        color: var(--soft-green-accent);
    }
    div[data-baseweb="input"] > div,
    div[data-baseweb="select"] > div,
    div[data-baseweb="base-input"],
    textarea {
        background: #111a15;
        border-color: var(--soft-green-line);
    }
    [data-testid="stNumberInput"] button,
    [data-testid="stButton"] button {
        border-color: var(--soft-green-line);
        color: var(--soft-green-text);
    }
    [data-testid="stCheckbox"] [data-checked="true"],
    [data-testid="stToggle"] [data-checked="true"] {
        background-color: var(--soft-green-accent-2);
    }
    [data-testid="stMetric"] {
        background: var(--soft-green-panel);
        border: 1px solid var(--soft-green-line);
        padding: 9px 11px;
    }
    [data-testid="stMetricLabel"] {font-size: 0.76rem;}
    [data-testid="stMetricLabel"], [data-testid="stMetricValue"] {color: var(--soft-green-text);}
    [data-testid="stDataFrame"] {border: 1px solid var(--soft-green-line);}
    .scanner-heading {
        color: var(--soft-green-text);
        font-size: 2rem;
        font-weight: 700;
        line-height: 1.15;
        margin: 0.2rem 0 1rem 0;
    }
    .route-note {color: #94a3b8; font-size: 0.86rem; margin-top: -0.5rem; margin-bottom: 0.8rem;}
    .scanner-table-shell {
        height: 440px;
        overflow: auto;
        border: 1px solid var(--soft-green-line);
        border-radius: 8px;
        background: var(--soft-green-panel);
        box-shadow: inset 0 1px 0 rgba(131, 199, 154, 0.08);
    }
    .scanner-table {
        border-collapse: separate;
        border-spacing: 0;
        min-width: 1600px;
        width: 100%;
        font-size: 0.82rem;
        line-height: 1.25;
    }
    .scanner-table th {
        position: sticky;
        top: 0;
        z-index: 2;
        background: #132019;
        color: #b8d8c1;
        text-align: left;
        font-weight: 650;
        padding: 10px 8px;
        border-bottom: 1px solid var(--soft-green-line);
        border-right: 1px solid #203427;
        white-space: nowrap;
    }
    .scanner-table td {
        border-bottom: 1px solid #1d2b23;
        border-right: 1px solid #1d2b23;
        white-space: nowrap;
        background: #0b120f;
    }
    .scanner-table tr:hover td {
        background: #13251a;
    }
    .scanner-table .scanner-row-selected td {
        background: var(--soft-green-selected);
    }
    .scanner-table a.scanner-row-link {
        display: block;
        min-height: 20px;
        padding: 9px 8px;
        color: var(--soft-green-text) !important;
        text-decoration: none !important;
    }
    .scanner-table a.scanner-row-link:hover {
        color: #dff7e5 !important;
        text-decoration: none !important;
    }
    .scanner-number-cell {
        text-align: right;
    }
    .scanner-number-cell .scanner-row-link {
        text-align: right;
    }
    .scanner-service-cell {
        text-align: center;
        padding: 0 8px;
    }
    .scanner-table a.scanner-service-link {
        color: var(--soft-green-accent) !important;
        font-weight: 700;
        text-decoration: none !important;
    }
    .scanner-table a.scanner-service-link:hover {
        color: #b7e3c2 !important;
        text-decoration: underline !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

st.markdown('<div class="scanner-heading">Сканер</div>', unsafe_allow_html=True)
if not DATA_FILE.exists():
    st.error(f"Файл данных не найден: {DATA_FILE.name}")
    st.stop()

df = load_scanner_data()
data_updated_at_text = datetime.fromtimestamp(DATA_FILE.stat().st_mtime).strftime("%d.%m.%Y %H:%M:%S")
numeric_columns = [
    "buff_sell_min_price_num",
    "buff_sell_min_price_rub",
    "buff_sell_num",
    "marketcsgo_price_rub",
    "marketcsgo_buy_order_max_usd",
    "marketcsgo_buy_order_max_rub",
    "marketcsgo_bid_top_price_usd",
    "marketcsgo_bid_top_price_rub",
    "marketcsgo_bid_top_qty",
    "marketcsgo_min_price_usd",
    "marketcsgo_min_price_rub",
    "market_min_ask_usd_live",
    "marketcsgo_sales_7d",
    "steam_sales_7d",
    "steam_last_24h_usd",
    "steam_last_7d_usd",
    "steam_last_30d_usd",
    "steam_current_min_rub",
    "steam_current_min_native",
]
to_number(df, numeric_columns)
df["marketcsgo_sales_7d"] = df["marketcsgo_sales_7d"].fillna(0)

df["skin_name"] = df["merge_name"].fillna("").astype(str)
favorites = load_favorites()
df["favorite"] = df["skin_name"].isin(favorites)
df["buff_link"] = df["goods_id"].apply(build_buff_link)
df["market_link"] = df["skin_name"].apply(build_market_link)
df["steam_link"] = df.apply(
    lambda row: build_steam_link(row["skin_name"], row.get("steam_market_url", "")),
    axis=1,
)
df["market_buy_order_rub"] = first_existing_series(
    df,
    [
        "marketcsgo_bid_top_price_rub",
        "marketcsgo_buy_order_max_rub",
        "marketcsgo_price_rub",
    ],
)
usd_to_rub = float(df["usd_to_rub"].dropna().iloc[0]) if "usd_to_rub" in df and df["usd_to_rub"].notna().any() else (infer_usd_to_rub(df) or 1.0)
cny_to_rub = float(df["cny_to_rub"].dropna().iloc[0]) if "cny_to_rub" in df and df["cny_to_rub"].notna().any() else (infer_cny_to_rub(df) or 1.0)
df["buff_sell_min_price_rub"] = df["buff_sell_min_price_num"] * cny_to_rub
df["market_buy_order_rub"] = first_existing_series(
    df,
    ["market_best_bid_usd_live"],
    default=float("nan"),
).fillna(df["market_buy_order_rub"] / usd_to_rub) * usd_to_rub
df["market_min_listing_usd"] = first_existing_series(
    df,
    ["market_min_ask_usd_live", "marketcsgo_min_price_usd"],
    default=float("nan"),
)
df["market_listing_target_usd"] = (df["market_min_listing_usd"] - MARKET_LISTING_TICK_USD).clip(lower=0)
df["market_listing_target_rub"] = df["market_listing_target_usd"] * usd_to_rub
df["market_net_rub"] = df["market_buy_order_rub"] * (1 - MARKET_FEE)
df["instant_profit_rub"] = df["market_net_rub"] - df["buff_sell_min_price_rub"]
df["instant_roi_pct"] = (df["instant_profit_rub"] / df["buff_sell_min_price_rub"]) * 100
df["listing_net_rub"] = df["market_listing_target_rub"] * (1 - MARKET_FEE)
df["listing_profit_rub"] = df["listing_net_rub"] - df["buff_sell_min_price_rub"]
df["listing_roi_pct"] = (df["listing_profit_rub"] / df["buff_sell_min_price_rub"]) * 100
df["best_profit_rub"] = df[["instant_profit_rub", "listing_profit_rub"]].max(axis=1)
df["best_roi_pct"] = df[["instant_roi_pct", "listing_roi_pct"]].max(axis=1)
df["best_route"] = "Моментально"
df.loc[df["listing_profit_rub"] > df["instant_profit_rub"], "best_route"] = "Выставить"
df["steam_value_24h_rub"] = df["steam_last_24h_usd"] * usd_to_rub
df["steam_value_7d_rub"] = df["steam_last_7d_usd"] * usd_to_rub
df["gift_savings_24h_rub"] = df["steam_value_24h_rub"] - df["buff_sell_min_price_rub"]
df["gift_savings_7d_rub"] = df["steam_value_7d_rub"] - df["buff_sell_min_price_rub"]
df["gift_discount_24h_pct"] = (
    df["gift_savings_24h_rub"] / df["steam_value_24h_rub"]
) * 100
df["gift_discount_7d_pct"] = (
    df["gift_savings_7d_rub"] / df["steam_value_7d_rub"]
) * 100
df["buff_age_seconds"] = seconds_old(df.get("buff_fetched_at_live", df.get("buff_current_price_fetched_at")))
df["market_age_seconds"] = seconds_old(df.get("market_fetched_at_live", df.get("marketcsgo_orderbook_fetched_at")))
df["steam_age_seconds"] = seconds_old(df.get("steam_fetched_at_live", df.get("steam_price_fetched_at")))
df["live_confirmed"] = (
    df["buff_age_seconds"].between(0, MAX_LIVE_AGE_SECONDS)
    & df["market_age_seconds"].between(0, MAX_LIVE_AGE_SECONDS)
)
# The aggregate BUFF endpoint proves only that at least one listing exists at
# the minimum price. Exact profitable depth is confirmed in the lower ladder.
df["profitable_qty_estimate"] = (
    (df["instant_profit_rub"] > 0) & df["live_confirmed"]
).astype(int)

try:
    scanner_status = load_status(DEFAULT_DB_PATH)
except Exception:
    scanner_status = pd.DataFrame()
if scanner_status.empty:
    st.error("Сборщик Маркета и Steam ещё не запускался.")
else:
    status_parts = []
    visible_status = scanner_status[scanner_status["source"].isin(["market", "steam"])]
    for _, status_row in visible_status.iterrows():
        label = {"market": "Маркет", "steam": "Steam"}.get(
            status_row["source"], status_row["source"]
        )
        state = status_row["state"]
        status_parts.append(
            f"{label}: {state}, обновлено {safe_int(status_row.get('rows_updated'))}, "
            f"цикл {safe_float(status_row.get('cycle_seconds')):.1f} с"
        )
    if status_parts:
        st.caption("Сборщик · " + " · ".join(status_parts))

df["steam_sales_7d"] = pd.to_numeric(df.get("steam_sales_7d"), errors="coerce")
# Only the official current minimum ask is shown. Historical aggregate averages
# are deliberately not used as a fallback because they are not a buy price.
df["steam_value_rub"] = pd.to_numeric(df.get("steam_current_min_rub"), errors="coerce")
df["market_purchase_price_rub"] = df["market_min_listing_usd"] * usd_to_rub
# Use sales to corroborate the ask; neither source alone is a reliable valuation.
steam_sale_avg = first_existing_series(df, ["steam_last_7d_usd_live"], default=float("nan")) * usd_to_rub
steam_ask = df["steam_value_rub"]
steam_reference = pd.concat([steam_ask, steam_sale_avg], axis=1).min(axis=1, skipna=False)
steam_roi_age = seconds_old(df.get("steam_fetched_at_live", df.get("steam_price_fetched_at")))
market_roi_age = seconds_old(df.get("market_fetched_at_live", df.get("marketcsgo_prices_updated_at")))
roi_valid = (
    steam_roi_age.between(0, 86400)
    & market_roi_age.between(0, 86400)
    & df["market_purchase_price_rub"].ge(10)
    & df["steam_sales_7d"].ge(10)
    & steam_sale_avg.gt(0)
    & (steam_ask / steam_sale_avg).between(0.8, 1.25)
)
df["market_to_steam_roi_pct"] = (
    (steam_reference / df["market_purchase_price_rub"].where(roi_valid) - 1) * 100
)

filter_row_1 = st.columns([2.5, 0.9, 1, 1])
with filter_row_1[0]:
    search_text = st.text_input(
        "Название скина с состоянием",
        placeholder="Например: AK-47 | Nouveau Rouge (Battle-Scarred)",
    )
with filter_row_1[1]:
    only_favorites = st.checkbox("Только избранные")
with filter_row_1[2]:
    budget_rub = st.number_input("BUFF или Маркет до, ₽", min_value=0.0, value=2000.0, step=100.0)
with filter_row_1[3]:
    min_steam_sales = st.number_input("Продажи Steam 7д от", min_value=0, value=0, step=5)
sort_label = st.session_state.get("table_sort_column", "Название")
sort_direction = st.session_state.get("table_sort_direction", "По возрастанию")
sort_columns = {
    "Название": "skin_name",
    "Цена BUFF": "buff_sell_min_price_rub",
    "Цена Маркет": "market_purchase_price_rub",
    "Цена Steam": "steam_value_rub",
    "ROI": "market_to_steam_roi_pct",
    "Продажи Steam 7д": "steam_sales_7d",
}
if sort_label not in sort_columns:
    sort_label = "Название"
    st.session_state["table_sort_column"] = sort_label

filtered = apply_skin_name_filter(df.copy(), search_text)
filtered = filtered[
    filtered["market_purchase_price_rub"].gt(0)
    | filtered["buff_sell_min_price_rub"].gt(0)
]
if only_favorites:
    filtered = filtered[filtered["favorite"]]
if budget_rub > 0:
    filtered = filtered[
        (filtered["market_purchase_price_rub"].gt(0) & filtered["market_purchase_price_rub"].le(budget_rub))
        | (filtered["buff_sell_min_price_rub"].gt(0) & filtered["buff_sell_min_price_rub"].le(budget_rub))
    ]
if min_steam_sales > 0:
    filtered = filtered[filtered["steam_sales_7d"] >= min_steam_sales]
filtered = filtered.sort_values(
    sort_columns[sort_label],
    ascending=sort_direction == "По возрастанию",
    na_position="last",
)
filtered = filtered.reset_index(drop=True)

filtered_count = len(filtered)
page_controls = st.columns([1, 1, 4])
with page_controls[0]:
    page_size = st.selectbox("Строк на странице", [100, 200, 500], index=1)
page_count = max(1, (filtered_count + page_size - 1) // page_size)
st.session_state["catalog_page"] = min(
    max(int(st.session_state.get("catalog_page", 1)), 1),
    page_count,
)
with page_controls[1]:
    page_number = st.number_input(
        "Страница",
        min_value=1,
        max_value=page_count,
        step=1,
        key="catalog_page",
    )
page_start = (int(page_number) - 1) * page_size
page_end = min(page_start + page_size, filtered_count)
with page_controls[2]:
    st.caption(
        f"Найдено: {filtered_count}. Показаны строки "
        f"{page_start + 1 if filtered_count else 0}–{page_end} из {filtered_count}."
    )
filtered = filtered.iloc[page_start:page_end].reset_index(drop=True)

if filtered.empty:
    st.info("После фильтров нет предметов.")
    st.stop()

scanner = pd.DataFrame(
    {
        "Название": filtered["skin_name"],
        "BUFF, ₽": filtered["buff_sell_min_price_rub"],
        "Маркет, ₽": filtered["market_purchase_price_rub"],
        "Steam, ₽": filtered["steam_value_rub"],
        "ROI, %": filtered["market_to_steam_roi_pct"],
        "Продажи Steam 7д": filtered["steam_sales_7d"].astype("Int64"),
        "BUFF": filtered["buff_link"],
        "Маркет": filtered["market_link"],
        "Steam": filtered["steam_link"],
    }
)
table_event = scanner_table_component(
    rows=scanner.astype(object).where(scanner.notna(), None).to_dict("records"),
    columns=list(scanner.columns),
    selected_name="",
    active_sort_column=sort_label,
    active_sort_direction=sort_direction,
    height=620,
    default="",
    key="scanner_table_component",
)
if isinstance(table_event, dict) and table_event.get("type") == "sort":
    requested_column = table_event.get("column")
    requested_direction = table_event.get("direction")
    if (
        requested_column in {"Цена BUFF", "Цена Маркет", "Цена Steam", "ROI"}
        and requested_direction in {"По возрастанию", "По убыванию"}
        and (
            requested_column != st.session_state.get("table_sort_column")
            or requested_direction != st.session_state.get("table_sort_direction")
        )
    ):
        st.session_state["table_sort_column"] = requested_column
        st.session_state["table_sort_direction"] = requested_direction
        st.rerun()
st.caption(
    "Цена BUFF — последняя сохранённая минимальная цена, пересчитанная в рубли; "
    "данные могут быть устаревшими. "
    "Цена Маркета — текущий минимальный активный лот. "
    "Цена Steam — текущий минимальный лот с официальной страницы Steam, "
    "пересчитанный в рубли по курсу ЦБ РФ. "
    "ROI — разница с ценой покупки на Маркете до комиссии: для оценки берём меньшую из "
    "минимального лота и средней цены продаж Steam за 7 дней. ROI пустой, если котировки старше суток, "
    "цена покупки ниже 10 ₽, продаж меньше 10 или цены Steam расходятся более чем в 1,25 раза. "
    "Продажи за 7 дней посчитаны по официальной истории Steam. "
    "Пустая цена Steam означает, что она ещё не получена."
)
st.stop()

st.divider()
st.subheader("Детали выбранного скина")

selected_name = st.session_state["skin_picker"]
st.session_state["selected_skin"] = selected_name
selected_row = df[df["skin_name"] == selected_name].iloc[0]

detail_title, detail_actions = st.columns([4, 1])
with detail_title:
    st.markdown(f"<h3>{escape(selected_name)}</h3>", unsafe_allow_html=True)
    st.caption(
        f"Состояние: {selected_row.get('exterior', '') or '—'} · "
        f"Маркет продаж 7д: {safe_int(selected_row.get('marketcsgo_sales_7d'))}"
    )
with detail_actions:
    is_favorite = selected_name in favorites
    if st.button(
        "Удалить из избранного" if is_favorite else "Добавить в избранное",
        width="stretch",
    ):
        if is_favorite:
            favorites.discard(selected_name)
        else:
            favorites.add(selected_name)
        save_favorites(favorites)
        st.rerun()

buff_error = None
market_error = None
buff_uses_aggregate = False
if not scanner_status.empty:
    buff_status_rows = scanner_status[scanner_status["source"] == "buff"]
    if not buff_status_rows.empty:
        buff_uses_aggregate = str(buff_status_rows.iloc[0]["state"]).startswith("агрегатор")

if buff_uses_aggregate:
    buff_data = {
        "levels": fallback_buff_ladder(selected_row),
        "items_loaded": 1,
        "total_count": 0,
        "partial": False,
        "partial_reason": "",
        "fetched_at": selected_row.get("buff_current_price_fetched_at", ""),
        "aggregate": True,
    }
else:
    try:
        buff_data = cached_buff_ladder(selected_row.get("goods_id", ""))
    except Exception as exc:
        buff_error = str(exc)
        buff_data = {
            "levels": fallback_buff_ladder(selected_row),
            "items_loaded": 0,
            "total_count": safe_int(selected_row.get("buff_sell_num")),
            "partial": False,
            "partial_reason": "",
            "fetched_at": "",
        }

try:
    market_data = cached_market_dashboard(selected_name)
except Exception as exc:
    market_error = str(exc)
    market_data = {
        "bids": fallback_market_bids(selected_row),
        "asks": fallback_market_asks(selected_row),
        "history": pd.DataFrame(),
        "fetched_at": "",
    }

if buff_error:
    st.warning(
        "Не удалось обновить лестницу BUFF. Расчёт ниже использует только один известный "
        f"минимальный лот, без предположений о цене остальных: {buff_error}"
    )
elif buff_data.get("partial"):
    st.warning(
        f"BUFF ограничил частоту запросов. Загружены первые {buff_data['items_loaded']} "
        "лотов; расчёт использует их и не предполагает цены незагруженных лотов."
    )
if market_error:
    st.warning(f"Не удалось обновить детали Маркета, используются сохранённые данные: {market_error}")

freshness = [
    f"BUFF{' (агрегатор)' if buff_data.get('aggregate') else ''}: "
    f"{buff_data.get('fetched_at') or selected_row.get('buff_current_price_fetched_at', 'нет даты')}",
    f"Маркет: {market_data.get('fetched_at') or selected_row.get('marketcsgo_orderbook_fetched_at', 'нет даты')}",
]
st.caption("Обновление данных · " + " · ".join(freshness))

period_options = {"24 часа": 24, "7 дней": 24 * 7, "30 дней": 24 * 30}
period = st.segmented_control(
    "Период графика реальных продаж Маркета",
    list(period_options),
    default="7 дней",
)
period = period or "7 дней"
history = market_data["history"]
history_24h = aggregate_sale_history(history, 24)
history_7d = aggregate_sale_history(history, 24 * 7)
history_30d = aggregate_sale_history(history, 24 * 30)
chart_data = {"24 часа": history_24h, "7 дней": history_7d, "30 дней": history_30d}[period]

sales_metrics = st.columns(4)
sales_metrics[0].metric("Продажи 24ч", int(history_24h["sales"].sum()) if not history_24h.empty else 0)
sales_metrics[1].metric("Продажи 7д", int(history_7d["sales"].sum()) if not history_7d.empty else 0)
sales_metrics[2].metric("Продажи 30д", int(history_30d["sales"].sum()) if not history_30d.empty else 0)
top_bid_usd = market_data["bids"][0][0] if market_data["bids"] else 0
sales_metrics[3].metric("Текущий buy order", f"${top_bid_usd:.3f}" if top_bid_usd else "—")

if chart_data.empty:
    st.info("История реальных продаж за выбранный период недоступна.")
else:
    base = alt.Chart(chart_data).encode(
        x=alt.X(
            "timestamp:T",
            title=None,
            axis=alt.Axis(format="%d.%m %H:%M", labelAngle=-35, labelOverlap=True),
        ),
        tooltip=[
            alt.Tooltip("timestamp:T", title="Время"),
            alt.Tooltip("weighted_price:Q", title="Цена продажи, $", format=".3f"),
            alt.Tooltip("sales:Q", title="Продажи", format=".0f"),
        ],
    )
    price_line = base.mark_line(color="#84cc16", strokeWidth=2).encode(
        y=alt.Y(
            "weighted_price:Q",
            title="Цена, $",
            scale=alt.Scale(zero=False),
        )
    )
    sales_bars = base.mark_bar(color="#38bdf8", opacity=0.3).encode(
        y=alt.Y("sales:Q", title="Продажи, шт.", axis=alt.Axis(orient="right"))
    )
    price_layers = [price_line]
    if top_bid_usd:
        price_layers.append(
            alt.Chart(pd.DataFrame({"buy_order": [top_bid_usd]}))
            .mark_rule(color="#f59e0b", strokeDash=[5, 4])
            .encode(
                y=alt.Y(
                    "buy_order:Q",
                    title="Цена, $",
                    scale=alt.Scale(zero=False),
                )
            )
        )
    price_chart = alt.layer(*price_layers).resolve_scale(y="shared")
    chart = alt.layer(sales_bars, price_chart).resolve_scale(y="independent")
    st.altair_chart(chart.properties(height=300), width="stretch")

buff_levels = buff_data["levels"]
site_buff, site_market, calculation = st.columns([1, 1, 1.15])

with site_buff:
    st.markdown("#### Сайт 1 — BUFF: лоты на продажу")
    if buff_error:
        st.caption(
            f"Всего лотов в сводной базе: {buff_data['total_count']}. "
            "До обновления авторизации показан только один минимальный лот."
        )
    else:
        st.caption(
            f"Загружено {buff_data['items_loaded']} из {buff_data['total_count']} лотов. "
            "Одинаковые цены объединены, разные цены учитываются отдельно."
        )
    show_ladder(levels_frame(buff_levels, "¥", cny_to_rub), "¥")

with site_market:
    st.markdown("#### Сайт 2 — Маркет: ордера и лоты")
    bid_tab, ask_tab = st.tabs(["Запросы на покупку", "Лоты на продажу"])
    with bid_tab:
        show_ladder(levels_frame(market_data["bids"], "$", usd_to_rub), "$", height=330)
    with ask_tab:
        show_ladder(levels_frame(market_data["asks"], "$", usd_to_rub), "$", height=330)

with calculation:
    st.markdown("#### Расчёт сделки")
    sale_mode = st.segmented_control(
        "Способ продажи",
        ["Моментально в buy order", "Выставить по мин. лоту"],
        default="Моментально в buy order",
    )
    sale_mode = sale_mode or "Моментально в buy order"
    if sale_mode == "Моментально в buy order":
        plan = match_instant_sale_ladders(
            buff_levels,
            market_data["bids"],
            cny_to_rub,
            usd_to_rub,
            MARKET_FEE,
        )
    else:
        min_listing_usd = (
            max(market_data["asks"][0][0] - MARKET_LISTING_TICK_USD, 0)
            if market_data["asks"]
            else 0
        )
        plan = build_listing_sale_plan(
            buff_levels,
            min_listing_usd,
            cny_to_rub,
            usd_to_rub,
            MARKET_FEE,
        )
        st.warning(
            f"Расчёт выставления использует цену на {MARKET_LISTING_TICK_USD:.3f} USD ниже текущего "
            "минимального лота. Продажа не гарантирована: цена и очередь продавцов могут измениться."
        )

    display_summary = summarize_plan_for_display(plan, MARKET_FEE)
    quantity_metric_label = (
        "Первый вариант" if display_summary["uses_blocked_preview"] else "Выгодно купить"
    )

    metric_grid_1 = st.columns(2)
    metric_grid_1[0].metric(quantity_metric_label, f"{display_summary['quantity']} шт.")
    metric_grid_1[1].metric("Чистая прибыль", f"{display_summary['total_profit_rub']:.2f} ₽")
    metric_grid_2 = st.columns(2)
    metric_grid_2[0].metric("ROI", f"{display_summary['roi_pct']:.2f}%")
    metric_grid_2[1].metric("Безубыток", f"{display_summary['break_even_buyer_rub']:.2f} ₽")
    metric_grid_3 = st.columns(2)
    metric_grid_3[0].metric("Средняя покупка", f"{display_summary['average_cost_rub']:.2f} ₽")
    metric_grid_3[1].metric("Средняя чистая продажа", f"{display_summary['average_net_sale_rub']:.2f} ₽")

    st.dataframe(
        plan_frame(plan),
        hide_index=True,
        width="stretch",
        height=225,
        column_config={
            "BUFF, ¥": st.column_config.NumberColumn("BUFF, ¥", format="%.2f"),
            "Маркет, $": st.column_config.NumberColumn("Маркет, $", format="%.3f"),
            "Прибыль/шт., ₽": st.column_config.NumberColumn("Прибыль/шт., ₽", format="%.2f"),
            "Прибыль, ₽": st.column_config.NumberColumn("Прибыль, ₽", format="%.2f"),
        },
    )
    if plan["next_unit_profit_rub"] is not None:
        st.caption(
            f"Следующий предмет дал бы {plan['next_unit_profit_rub']:.2f} ₽, поэтому он не включён."
        )

st.caption(
    f"Курсы из текущей сводной таблицы: 1 USD ≈ {usd_to_rub:.2f} ₽; 1 ¥ ≈ {cny_to_rub:.2f} ₽. "
    f"Найдено во всей базе после фильтров: {filtered_count}. Комиссия Маркета: {MARKET_FEE:.0%}. "
    f"Резервный CSV обновлён: {data_updated_at_text}. "
    "Верхняя таблица читает снимки из SQLite; автоматическое обновление страницы отключено. "
    "подробные данные выбранного скина кешируются на 30 секунд. "
    "Стратегия «Моментально» продаёт в buy order, стратегия «Выставить» ставит цену "
    f"на {MARKET_LISTING_TICK_USD:.3f} USD ниже минимального лота. Точное количество всегда "
    "подтверждается по лестнице в нижнем дашборде."
)
