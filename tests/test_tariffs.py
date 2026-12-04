import unittest

from tariffs import TARIFFS, upgrade_price


class UpgradePrices(unittest.TestCase):
    def test_all_six_transitions(self):
        expected = {(3, 5): 54, (3, 7): 108, (3, 10): 162,
                    (5, 7): 54, (5, 10): 108, (7, 10): 54}
        plans = {plan["devices"]: plan for plan in TARIFFS.values()}
        for (source, target), price in expected.items():
            with self.subTest(source=source, target=target):
                self.assertEqual(upgrade_price(plans[source], plans[target]), price)
