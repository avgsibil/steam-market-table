import re

import requests


STEAM_CURRENCY_URL = "https://steam-currency.ru"


def load_steam_currency_rates():
    response = requests.get(
        STEAM_CURRENCY_URL,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    response.raise_for_status()
    text = response.text

    rates = {"USD": 1.0}
    for code in ["RUB", "KZT", "UAH", "CNY", "EUR"]:
        match = re.search(
            rf'data-pair="USD:{code}".*?rate-steam"\s+data-raw="([0-9]+(?:\.[0-9]+)?)"',
            text,
            re.S,
        )
        if not match:
            match = re.search(rf"USD:{code}\s+[^<\n]*?\s+([0-9]+(?:\.[0-9]+)?)", text)
        if match:
            rates[code] = float(match.group(1))

    missing = [code for code in ["RUB", "KZT"] if code not in rates]
    if missing:
        raise ValueError(f"Steam currency rates not found for: {', '.join(missing)}")

    return rates


def convert_between(amount, from_currency, to_currency, rates):
    if from_currency not in rates:
        raise ValueError(f"Unknown source currency: {from_currency}")
    if to_currency not in rates:
        raise ValueError(f"Unknown target currency: {to_currency}")
    return amount / rates[from_currency] * rates[to_currency]
