SUBSCRIPTION_DAYS = 30

TARIFFS = {
    "tariff_3":  {"devices": 3,  "amount": 149, "name": "Старт"},
    "tariff_5":  {"devices": 5,  "amount": 199, "name": "Комфорт"},
    "tariff_7":  {"devices": 7,  "amount": 249, "name": "Премиум"},
    "tariff_10": {"devices": 10, "amount": 299, "name": "Максимум"},
}

LEGACY_AMOUNTS = {3: 81, 5: 135, 7: 189, 10: 243}
LEGACY_NAMES = {7: "Максимум", 10: "Семейный"}


def paid_tariff(name, devices):
    for plan in TARIFFS.values():
        if plan["devices"] == devices and name and (name == plan["name"] or name == LEGACY_NAMES.get(devices)):
            return plan
    return None

def upgrade_price(current, target):
    difference = target["amount"] - current["amount"]
    if difference <= 0:
        raise ValueError("Upgrade requires a higher tariff")
    return difference


def matches_upgrade_order(current, target, recorded_amount):
    if current["devices"] >= target["devices"]:
        return False
    # Open orders recorded the price and target before the price change.
    legacy_price = LEGACY_AMOUNTS[target["devices"]] - LEGACY_AMOUNTS[current["devices"]]
    return recorded_amount in (upgrade_price(current, target), legacy_price)
