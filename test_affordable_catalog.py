import unittest
import pandas as pd
from affordable_catalog import build_affordable_catalog

class AffordableCatalogTests(unittest.TestCase):
    def test_union_budget_and_missing_metadata(self):
        names = [f'{n} (Field-Tested)' for n in ('Buff only','Market only','Expensive','Boundary')]
        meta = pd.DataFrame([{'market_hash_name': names[0], 'goods_id': '1', 'steam_price': 99999}])
        b = {names[0]: {'starting_at': {'price': 10}}, names[2]: {'starting_at': {'price': 30}}}
        m = {'items': [{'market_hash_name': names[1], 'price': 1}, {'market_hash_name': names[2], 'price': 26}, {'market_hash_name': names[3], 'price': 25}, {'market_hash_name': 'Sticker | Something', 'price': 1}]}
        result = build_affordable_catalog(meta,b,m,usd_to_rub=80,usd_to_cny=7,buff_fetched_at='b',market_fetched_at='m')
        self.assertEqual(set(result.merge_name), {names[0],names[1],names[3]})
        self.assertEqual(result.set_index('merge_name').loc[names[0],'steam_price'],99999)
        self.assertTrue(pd.isna(result.set_index('merge_name').loc[names[1],'goods_id']))
        self.assertTrue(pd.isna(result.set_index('merge_name').loc[names[1],'buff_sell_min_price_num']))

if __name__ == '__main__': unittest.main()
