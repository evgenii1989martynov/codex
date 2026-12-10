import json
import os
from datetime import datetime, timedelta
from urllib.error import URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

SALES = ["SalesCount", "SalesSum"]
ORDERS = ["OrdersCount", "OrdersSum"]
DELIVERED = ["DeliveredOrdersCount", "DeliveredSum"]
ADS = ["Adv", "DRR"]


def economy(platform, connection, start, end, group, metrics):
    payload = dict(connectionIds=[connection], dateFrom=start.isoformat(),
                   dateTo=end.isoformat(), groupBy=group, metrics=metrics)
    request = Request(
        f"https://api.torgstat.ru/v1/{platform}/goods-economy",
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + os.environ["TORGSTAT_TOKEN"],
                 "Content-Type": "application/json"},
    )
    with urlopen(request, timeout=60) as response:
        return json.load(response)["data"]["goods"]


def values(row):
    return row.get("values", {}).get("current", {})


def number(value):
    return "н/д" if value is None else f"{value:,.2f}".rstrip("0").rstrip(".").replace(",", " ")


def pair(data, keys):
    return f"{number(data.get(keys[0]))} шт., {number(data.get(keys[1]))} ₽"


def sum_known(items):
    items = list(items)
    return sum(items) if items and all(item is not None for item in items) else None


def main():
    accounts = json.loads(os.environ["TORGSTAT_ACCOUNTS"])
    yesterday = datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)
    week_start = yesterday - timedelta(days=6)
    prior_end = week_start - timedelta(days=1)
    prior_start = prior_end - timedelta(days=6)
    weeks = f"{prior_start}–{prior_end} → {week_start}–{yesterday}"
    daily = [f"Продажи и заказы · {yesterday}", "Выкупы по заказам этого дня обновляются с задержкой."]
    top = [f"Топ продаж · {yesterday}"]
    drops = [f"Наибольшие потери продаж · {weeks}"]
    advertising = [f"Реклама · {yesterday}", "Оперативные данные. Заказы и продажи учитывают все источники.", weeks]
    best, losses, totals = [], [], {}
    incomplete = False

    for account in accounts:
        platform, connection, label = account["platform"], account["connection"], account["label"]
        group, id_key = {"wb": ("nm", "NmID"), "oz": ("sku", "SKU")}[platform]

        def fetch(start, end, grouping, metrics):
            return economy(platform, connection, start, end, grouping, metrics)

        def aggregate(start, end, metrics):
            rows = fetch(start, end, "all", metrics)
            if len(rows) != 1:
                raise ValueError("Unexpected aggregate")
            return values(rows[0])

        try:
            day = aggregate(yesterday, yesterday, ORDERS + DELIVERED + SALES + ADS)
            totals.setdefault(platform, []).append(day)
            daily.append(f"{label} | заказы {pair(day, ORDERS)} | выкупы {pair(day, DELIVERED)} | продажи {pair(day, SALES)}")
            adv = day.get("Adv")
            advertising.append(f"{label} | расход {number(abs(adv) if adv is not None else None)} ₽ | ДРР {number(day.get('DRR'))}% | заказы {pair(day, ORDERS)} | продажи {pair(day, SALES)}")
        except (URLError, ValueError, KeyError):
            incomplete = True
            totals.setdefault(platform, []).append({})
            daily.append(f"{label} | данные недоступны")
            advertising.append(f"{label} | данные за день недоступны")
        try:
            for row in fetch(yesterday, yesterday, group, SALES):
                sale = values(row)
                if (sale.get("SalesCount") or 0) > 0 and sale.get("SalesSum") is not None:
                    dims = row["dimensions"]
                    best.append((sale["SalesSum"], sale["SalesCount"], label, dims.get("OfferID") or dims[id_key], dims.get("Name") or ""))
        except (URLError, ValueError, KeyError):
            incomplete = True
            top.append(f"{label} | кабинет не вошёл в рейтинг")
        try:
            periods = [(prior_start, prior_end), (week_start, yesterday)]
            before, after = [
                {row["dimensions"][id_key]: row for row in fetch(start, end, group, SALES)}
                for start, end in periods
            ]
            for card_id, row in before.items():
                old = values(row)
                new = values(after[card_id]) if card_id in after else dict.fromkeys(SALES, 0)
                if old.get("SalesSum") is None or new.get("SalesSum") is None:
                    continue
                loss = old["SalesSum"] - new["SalesSum"]
                if loss > 0:
                    sku = row["dimensions"].get("OfferID") or card_id
                    losses.append((loss, label, sku, old, new))
        except (URLError, ValueError, KeyError):
            incomplete = True
            drops.append(f"{label} | кабинет не вошёл в рейтинг")
        try:
            before_ads = aggregate(prior_start, prior_end, ADS)
            after_ads = aggregate(week_start, yesterday, ADS)
            def ads_pair(data):
                spend = data.get("Adv")
                return f"{number(abs(spend) if spend is not None else None)} ₽, ДРР {number(data.get('DRR'))}%"
            advertising.append(f"{label} | недели: {ads_pair(before_ads)} → {ads_pair(after_ads)}")
        except (URLError, ValueError, KeyError):
            incomplete = True
            advertising.append(f"{label} | сравнение недель недоступно")

    for platform, rows in totals.items():
        label = {"wb": "WB", "oz": "Ozon"}[platform]
        summed = {key: sum_known(row.get(key) for row in rows) for key in ORDERS + DELIVERED + SALES}
        daily.append(f"Итого {label} | заказы {pair(summed, ORDERS)} | выкупы {pair(summed, DELIVERED)} | продажи {pair(summed, SALES)}")
        spend = sum_known(abs(row["Adv"]) if row.get("Adv") is not None else None for row in rows)
        advertising.append(f"Итого {label} | расход {number(spend)} ₽")
    for rank, (amount, count, label, sku, name) in enumerate(sorted(best, key=lambda row: row[:2], reverse=True)[:10], 1):
        top.append(f"{rank}. {sku} {name[:60]} · {label} | {number(count)} шт., {number(amount)} ₽")
    for rank, (loss, label, sku, old, new) in enumerate(sorted(losses, key=lambda row: row[0], reverse=True)[:10], 1):
        change = -loss / old["SalesSum"] * 100 if old["SalesSum"] else None
        drops.append(f"{rank}. {sku} · {label} | {pair(old, SALES)} → {pair(new, SALES)} | потеря {number(loss)} ₽ ({number(change)}%)")
    top.append(f"Позиций в рейтинге: {min(10, len(best))}.")
    drops.append(f"Позиций в рейтинге: {min(10, len(losses))}.")
    for index, lines in enumerate((daily, top, drops, advertising), 1):
        with open(f"report-{index}.txt", "w", encoding="utf-8") as output:
            output.write("\n".join(lines))
    if incomplete:
        print("Some report sections are incomplete. See the report for the affected accounts.")


if __name__ == "__main__":
    main()
