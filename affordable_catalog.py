"""Union of weapon skins affordable on at least one purchase marketplace."""
import re
from urllib.parse import quote
import pandas as pd

SKIN_SUFFIX = re.compile(r' \((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$')

def build_affordable_catalog(metadata, buff_prices, market_prices, *, usd_to_rub,
                             usd_to_cny, buff_fetched_at, market_fetched_at,
                             max_price_rub=2000, cny_to_rub=None):
    cny_to_rub = cny_to_rub if cny_to_rub is not None else usd_to_rub / usd_to_cny
    buff = {}
    for name, value in buff_prices.items():
        sell = float((value.get('starting_at') or {}).get('price') or 0)
        buy = float((value.get('highest_order') or {}).get('price') or 0)
        if sell > 0:
            buff[name] = (sell, buy)
    market = {}
    for value in market_prices.get('items', []):
        name = str(value.get('market_hash_name', '')).strip()
        price = float(value.get('price') or 0)
        if name and price > 0 and (name not in market or price < market[name][0]):
            market[name] = (price, int(float(value.get('volume') or 0)))
    info = metadata.drop_duplicates('market_hash_name', keep='last').set_index('market_hash_name')
    records = []
    for name in sorted(set(buff) | set(market)):
        if not SKIN_SUFFIX.search(name):
            continue
        sell, buy = buff.get(name, (None, None))
        ask, volume = market.get(name, (None, None))
        if not ((sell is not None and 0 < sell * usd_to_cny * cny_to_rub <= max_price_rub)
                or (ask is not None and 0 < ask * usd_to_rub <= max_price_rub)):
            continue
        row = info.loc[name].to_dict() if name in info.index else {}
        row.update({
            'market_hash_name': name, 'merge_name': name,
            'goods_id': row.get('goods_id'),
            'exterior': SKIN_SUFFIX.search(name).group(1),
            'steam_market_url': 'https://steamcommunity.com/market/listings/730/' + quote(name, safe=''),
            'buff_sell_min_price_num': sell * usd_to_cny if sell else None,
            'buff_buy_max_price_num': buy * usd_to_cny if buy else None,
            'buff_sell_min_price_rub': sell * usd_to_cny * cny_to_rub if sell else None,
            'buff_buy_max_price_rub': buy * usd_to_cny * cny_to_rub if buy else None,
            'usd_to_rub': usd_to_rub, 'cny_to_rub': cny_to_rub,
            'buff_sell_num': None, 'buff_buy_num': None,
            'marketcsgo_min_price_usd': ask,
            'marketcsgo_min_price_rub': ask * usd_to_rub if ask else None,
            'marketcsgo_volume': volume,
            'marketcsgo_sales_7d': None,
            'buff_current_price_fetched_at': buff_fetched_at if sell else None,
            'marketcsgo_prices_updated_at': market_fetched_at if ask else None,
            'marketcsgo_orderbook_fetched_at': market_fetched_at if ask else None,
            'catalog_source': f'BUFF OR Market <= {max_price_rub:g} RUB; weapon skins; no Steam price cap',
        })
        records.append(row)
    return pd.DataFrame(records)
