import unittest

from tariffs import TARIFFS, matches_upgrade_order, upgrade_price


class UpgradePrices(unittest.TestCase):
    def test_all_six_transitions(self):
        expected = {(3, 5): 50, (3, 7): 100, (3, 10): 150,
                    (5, 7): 50, (5, 10): 100, (7, 10): 50}
        plans = {plan["devices"]: plan for plan in TARIFFS.values()}
        for (source, target), price in expected.items():
            with self.subTest(source=source, target=target):
                self.assertEqual(upgrade_price(plans[source], plans[target]), price)

    def test_legacy_order_requires_original_source_and_target(self):
        start, comfort, maximum = (TARIFFS[key] for key in ("tariff_3", "tariff_5", "tariff_7"))
        self.assertTrue(matches_upgrade_order(start, maximum, 108))
        self.assertFalse(matches_upgrade_order(comfort, maximum, 108))
        self.assertFalse(matches_upgrade_order(maximum, comfort, 54))
