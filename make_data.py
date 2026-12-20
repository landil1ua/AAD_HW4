"""Генерує синтетичні продажі та аномалії в data/broker_sales.csv."""
import csv
import random
from pathlib import Path

QUARTERS = ["2025-Q1", "2025-Q2", "2025-Q3", "2025-Q4", "2026-Q1", "2026-Q2", "2026-Q3"]
REGIONS = {"Київ": 1.8, "Львів": 1.0, "Харків": 0.9, "Одеса": 0.8, "Дніпро": 1.0}
CHANNELS = {"mobile": 1.4, "web": 1.0, "advisor": 0.5}
TICKERS = {  # активні клієнти, конверсія в угоду, ордерів на трейдера, середній ордер (USD), комісія, скасування
    "AAPL": (1000, 0.40, 3.0, 1800, 0.0040, 0.03),
    "MSFT": (800, 0.35, 2.5, 2400, 0.0040, 0.03),
    "TSLA": (900, 0.45, 4.0, 2100, 0.0045, 0.05),
}


def main():
    rnd = random.Random(42)
    rows = []
    for qi, quarter in enumerate(QUARTERS):
        growth = 1 + 0.02 * qi                         # повільне органічне зростання бази клієнтів
        for region, r_mult in REGIONS.items():
            for channel, c_mult in CHANNELS.items():
                for ticker, (clients0, conv0, opt0, ticket0, fee, cancel0) in TICKERS.items():
                    noise = lambda: rnd.uniform(0.95, 1.05)
                    active = round(clients0 * r_mult * c_mult * growth * noise())
                    conversion = conv0 * noise()
                    revenue_mult, cancel = 1.0, cancel0 * noise()
                    if quarter == "2026-Q3":
                        if region == "Київ":
                            revenue_mult = 1.6
                        if channel == "web":
                            conversion *= 0.6
                        if channel == "mobile" and ticker == "TSLA":
                            cancel *= 2.6
                    traders = round(active * conversion)
                    orders = round(traders * opt0 * noise())
                    volume = round(orders * ticket0 * noise())
                    rows.append({
                        "period": quarter, "region": region, "channel": channel, "ticker": ticker,
                        "active_clients": active, "traders": traders, "orders": orders,
                        "volume_usd": volume, "revenue_usd": round(volume * fee * revenue_mult),
                        "cancelled_orders": round(orders * cancel),
                    })
    out = Path(__file__).parent / "data" / "broker_sales.csv"
    out.parent.mkdir(exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} рядків -> {out}")


if __name__ == "__main__":
    main()
