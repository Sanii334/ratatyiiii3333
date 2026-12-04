SUBSCRIPTION_DAYS = 30

TARIFFS = {
    "tariff_3":  {"devices": 3,  "amount": 81,  "name": "Старт"},
    "tariff_5":  {"devices": 5,  "amount": 135, "name": "Комфорт"},
    "tariff_7":  {"devices": 7,  "amount": 189, "name": "Максимум"},
    "tariff_10": {"devices": 10, "amount": 243, "name": "Семейный"},
}

def upgrade_price(current, target):
    difference = target["amount"] - current["amount"]
    if difference <= 0:
        raise ValueError("Upgrade requires a higher tariff")
    return difference
