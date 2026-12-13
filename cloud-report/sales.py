import json
import os
from datetime import datetime, timedelta
from urllib.error import URLError
from urllib.request import Request, urlopen
from datetime import date, timezone

SALES = ["SalesCount", "SalesSum"]
ORDERS = ["OrdersCount", "OrdersSum"]
DELIVERED = ["DeliveredOrdersCount", "DeliveredSum"]
ADS = ["Adv", "DRR"]


from collections import defaultdict
from decimal import Decimal
from time import sleep
from urllib.error import HTTPError

AD_TYPES = {3, 4, 19, 23, 33, 41, 54, 87, 130}


def request(url, headers, body=None):
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(3):
        try:
            with urlopen(Request(url, data=data, headers=headers), timeout=25) as response:
                return json.load(response, parse_float=Decimal)
        except (OSError, ValueError) as error:
            if attempt == 2 or (isinstance(error, HTTPError) and error.code not in (429, 500, 502, 503, 504)):
                raise
            sleep(62 if getattr(error, "code", None) == 429 else 2 ** attempt)


def check(condition):
    if not condition:
        raise ValueError("Incomplete response")


def amount(value):
    check(value["currency"] == "RUB")
    return Decimal(value["amount"])


def collect(platform, account, end):
    start = end - timedelta(days=13)
    sales, ads, orders = {}, {}, {}
    token = os.environ.get(f"{platform.upper()}_{account}_TOKEN", "")
    articles = {}

    def attempt(metric, day, operation):
        try:
            check(token)
            return operation()
        except Exception as error:
            print(platform, account, day, metric, type(error).__name__, getattr(error, "code", ""))
            return None

    if platform == "wb":
        def wb(method):
            rows = request(f"https://statistics-api.wildberries.ru/api/v1/supplier/{method}?dateFrom={end if method == 'orders' else start}&flag={int(method == 'orders')}", {"Authorization": token})
            check(isinstance(rows, list) and 0 < len(rows) < 80000)
            return rows

        ordered_ids, sold_today = set(), []

        def wb_orders():
            rows = wb("orders")
            check(all(row["date"][:10] == str(end) for row in rows))
            ordered_ids.update(row.get("srid") for row in rows if row.get("srid"))
            total = sum(Decimal(row["priceWithDisc"]) for row in rows)
            check(total > 0)
            return dict(zip(ORDERS, (len(rows), total)))

        def wb_sales():
            result = {}
            for row in wb("sales"):
                day = date.fromisoformat(row["date"][:10])
                if start <= day <= end and row["saleID"].startswith("S"):
                    if day == end and row.get("srid") in ordered_ids:
                        sold_today.append(Decimal(row["priceWithDisc"]))
                    article = (row.get("supplierArticle") or "").strip()
                    key = article or ("nm", row["nmId"])
                    if article:
                        articles[key] = article
                    result.setdefault(day, []).append((key, 1, Decimal(row["priceWithDisc"])))
            return result

        def wb_ads():
            rows = request(f"https://advert-api.wildberries.ru/adv/v1/upd?from={start}&to={end}", {"Authorization": token})
            check(isinstance(rows, list))
            result = defaultdict(Decimal)
            for row in rows:
                result[date.fromisoformat(row["updTime"][:10])] += Decimal(row["updSum"])
            return dict(result)

        orders = attempt("orders", end, wb_orders) or {}
        sales = attempt("sales", start, wb_sales) or {}
        if sales.get(end) and sold_today and len(ordered_ids) == orders.get("OrdersCount"):
            orders.update(zip(DELIVERED, (len(sold_today), sum(sold_today))))
        ads = attempt("ads", start, wb_ads) or {}
    else:
        def oz(method, body, version="v1"):
            client = os.environ[f"OZON_{account}_CLIENT_ID"]
            return request(f"https://api-seller.ozon.ru/{version}/" + method,
                           {"Client-Id": client, "Api-Key": token, "Content-Type": "application/json"}, body)

        def oz_orders():
            rows = oz("analytics/data", dict(date_from=str(end), date_to=str(end),
                      metrics=["ordered_units", "revenue"], dimension=["day"], limit=100, offset=0))["result"]["data"]
            check(len(rows) == 1 and rows[0]["dimensions"][0]["id"][:10] == str(end))
            units, revenue = rows[0]["metrics"]
            check(units > 0 and revenue > 0)
            return dict(zip(ORDERS, (units, revenue)))

        def finance(day):
            body = dict(date=str(day), limit=1000)
            seen, sold, spend = set(), [], []
            while True:
                page = oz("finance/accrual/by-day", body)
                for row in page["accruals"]:
                    key = row["accrual_id"]
                    check(key not in seen)
                    seen.add(key)
                    for product in (row.get("posting") or {}).get("products", []):
                        commission = product["commission"]
                        if commission:
                            value = amount(commission["seller_price"])
                            if value > 0:
                                sold.append((str(product["sku"]), int(product["quantity"]), value))
                    fees = [row.get("non_item_fee")]
                    for item in (row.get("item_fees") or {}).get("fees", []):
                        fees.extend(item["fees"])
                    for fee in fees:
                        if fee and int(fee["type_id"]) in AD_TYPES:
                            spend.append(-amount(fee["accrued"]))
                cursor = page["last_id"]
                if not cursor:
                    break
                check(cursor != body.get("last_id") and page["accruals"])
                body["last_id"] = cursor
            return sold or None, sum(spend) if spend else None

        orders = attempt("orders", end, oz_orders) or {}
        for offset in range(14):
            day = end - timedelta(days=offset)
            sales[day], ads[day] = attempt("finance", day, lambda: finance(day)) or (None, None)
            sleep(0.25)

        # Resolve each account separately. Keep SKU as the internal comparison key.
        skus = sorted({sku for rows in sales.values() for sku, _, _ in rows or []})

        def lookup(batch):
            items = oz("product/info/list", {"sku": batch}, "v3")["items"]
            found = defaultdict(set)
            for item in items:
                article = (item.get("offer_id") or "").strip()
                if article:
                    for source in [item, *(item.get("sources") or [])]:
                        key = str(source.get("sku"))
                        if key in batch:
                            found[key].add(article)
            return {k: next(iter(v)) for k, v in found.items() if len(v) == 1}

        for i in range(0, len(skus), 500):
            batch = skus[i:i+500]
            articles.update(attempt("articles", end, lambda: lookup(batch)) or {})
        if len(articles) != len(skus):
            print(platform, account, "Unresolved articles:", len(skus) - len(articles))

    def fetch(first, last, grouping, metrics):
        days = [first + timedelta(days=n) for n in range((last-first).days + 1)]
        grouped = defaultdict(lambda: [0, Decimal(0)])
        if all(sales.get(day) for day in days):
            for day in days:
                for sku, qty, price in sales[day]:
                    grouped[sku][0] += qty
                    grouped[sku][1] += price
        if grouping != "all":
            check(grouped)
            return [{"dimensions": {"SKU": sku, "NmID": sku, "OfferID": articles.get(sku)},
                     "values": {"current": dict(zip(SALES, pair))}} for sku, pair in grouped.items()]
        data = orders.copy() if first == last == end else {}
        if grouped:
            data.update(zip(SALES, map(sum, zip(*grouped.values()))))
        spend = sum_known(ads.get(day) for day in days)
        if spend is not None and spend > 0:
            data["Adv"] = spend
            if data.get("SalesSum"):
                data["DRR"] = 100 * spend / data["SalesSum"]
        return [{"values": {"current": data}}]
    return fetch


def values(row):
    return row.get("values", {}).get("current", {})


def number(value):
    return "Данные не получены" if value is None else f"{value:,.2f}".rstrip("0").rstrip(".").replace(",", "\u00a0").replace(".", ",")


def pair(data, keys):
    if any(data.get(k) is None for k in keys):
        return "Данные не получены"
    return f"{number(data.get(keys[0]))} шт. · {number(data.get(keys[1]))} ₽"


def sum_known(items):
    items = list(items)
    return sum(items) if items and all(item is not None for item in items) else None


def main():
    accounts = [dict(platform=p, connection=c, label=f"{name} {surname}")
                for p, name in (("wb", "WB"), ("ozon", "Ozon"))
                for c, surname in (("STARTSEVA", "Старцева"), ("MARTYNOV", "Мартынов"))]
    yesterday = datetime.now(timezone(timedelta(hours=3))).date() - timedelta(days=1)
    week_start = yesterday - timedelta(days=6)
    prior_end = week_start - timedelta(days=1)
    prior_start = prior_end - timedelta(days=6)
    stamp = yesterday.strftime("%d.%m.%Y")
    previous = f"{prior_start:%d.%m}–{prior_end:%d.%m}"
    current = f"{week_start:%d.%m}–{yesterday:%d.%m}"
    daily = [f"📊 Заказы и продажи · 1/4\n{stamp}"]
    top = [f"🏆 Топ продаж по сумме · 2/4\n{stamp}"]
    drops = [f"📉 Снижение продаж · 3/4\n{previous} → {current} · на {stamp}"]
    advertising = [f"📣 Реклама · 4/4\n{stamp}"]
    details = defaultdict(list)
    campaigns = defaultdict(list)

    def sales_block(title, data):
        return (f"{title}\nЗаказы   {pair(data, ORDERS)}\n"
                f"Продажи   {pair(data, SALES)}\nВыкупы   {pair(data, DELIVERED)}")

    def money(value):
        return "Данные не получены" if value is None else f"{number(abs(value))} ₽"

    def ads_pair(data):
        drr = data.get("DRR")
        if data.get("Adv") is None:
            return "Данные не получены"
        ratio = "нет данных" if drr is None else f"{number(drr)}%"
        return f"{money(data['Adv'])} · ДРР {ratio}"

    best, losses, totals = [], [], {}
    incomplete = False

    for account in accounts:
        platform, connection, label = account["platform"], account["connection"], account["label"]
        group, id_key = {"wb": ("nm", "NmID"), "ozon": ("sku", "SKU")}[platform]

        fetch = collect(platform, connection, yesterday)

        def aggregate(start, end, metrics):
            rows = fetch(start, end, "all", metrics)
            if len(rows) != 1:
                raise ValueError("Unexpected aggregate")
            return values(rows[0])

        try:
            day = aggregate(yesterday, yesterday, ORDERS + DELIVERED + SALES + ADS)
            incomplete |= any(day.get(k) is None for k in ORDERS + SALES + ADS)
            totals.setdefault(platform, []).append(day)
        except (URLError, ValueError, KeyError):
            incomplete = True
            day = {}
            totals.setdefault(platform, []).append(day)
        owner = "ИП " + label.split(" ", 1)[1]
        details[platform].append(sales_block(owner, day))
        campaigns[platform].append(
            f"{owner}\nРасход   {ads_pair(day)}\nЗаказы   {pair(day, ORDERS)}\nПродажи   {pair(day, SALES)}")
        try:
            for row in fetch(yesterday, yesterday, group, SALES):
                sale = values(row)
                if (sale.get("SalesCount") or 0) > 0 and sale.get("SalesSum") is not None:
                    dims = row["dimensions"]
                    best.append((sale["SalesSum"], sale["SalesCount"], label, dims.get("OfferID") or "⚠️ Артикул не получен", dims.get("Name") or ""))
        except (URLError, ValueError, KeyError):
            incomplete = True
            top.append(f"⚠️ {label} · продажи — Данные не получены")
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
                    sku = row["dimensions"].get("OfferID") or "⚠️ Артикул не получен"
                    losses.append((loss, label, sku, old, new))
        except (URLError, ValueError, KeyError):
            incomplete = True
            drops.append(f"⚠️ {label} · продажи — Данные не получены")
        try:
            before_ads = aggregate(prior_start, prior_end, ADS)
            after_ads = aggregate(week_start, yesterday, ADS)
            campaigns[platform][-1] += (f"\n{previous}   {ads_pair(before_ads)}"
                                        f"\n{current}   {ads_pair(after_ads)}")
        except (URLError, ValueError, KeyError):
            incomplete = True
            campaigns[platform][-1] += "\n⚠️ Сравнение недель недоступно"

    for platform, rows in totals.items():
        summed = {key: sum_known(row.get(key) for row in rows) for key in ORDERS + DELIVERED + SALES}
        title = "🟣 Wildberries" if platform == "wb" else "🔵 Ozon"
        header = "──────────────\n" + title
        daily.extend([sales_block(header + " · итого", summed), *details[platform]])
        spend = sum_known(abs(row["Adv"]) if row.get("Adv") is not None else None for row in rows)
        advertising.extend([f"{header} · расход {money(spend)}", *campaigns[platform]])
    daily.append("ℹ️ Заказы включают отмены. Продажи указаны до вычета возвратов. Выкупы учитываются только в день заказа.\nИсточник — API WB и Ozon.")
    advertising.append("ℹ️ WB — списания, Ozon — начисления за продвижение. ДРР рассчитана от продаж.")
    for rank, (amount, count, label, sku, name) in enumerate(sorted(best, key=lambda row: row[:2], reverse=True)[:10], 1):
        badge = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"{rank}.")
        item = " ".join(str(sku).split())[:100]
        top.append(f"{badge} {item} {name[:60]}".rstrip() + f" · {label}\n{number(amount)} ₽ · {number(count)} шт.")
    for rank, (loss, label, sku, old, new) in enumerate(sorted(losses, key=lambda row: row[0], reverse=True)[:10], 1):
        change = -loss / old["SalesSum"] * 100 if old["SalesSum"] else None
        item = " ".join(str(sku).split())[:100]
        percent = f" ({number(change)}%)" if change is not None else ""
        drops.append(f"{rank}. {item} · {label}\n−{number(loss)} ₽{percent}\n"
                     f"Было   {pair(old, SALES)}\nСтало   {pair(new, SALES)}")
    if not best:
        top.append("Нет позиций для рейтинга.")
    if not losses:
        drops.append("По доступным данным нет позиций для рейтинга.")
    for index, lines in enumerate((daily, top, drops, advertising), 1):
        with open(f"report-{index}.txt", "w", encoding="utf-8") as output:
            output.write("\n\n".join(lines))
    if incomplete:
        print("Some report sections are incomplete. See the report for the affected accounts.")


if __name__ == "__main__":
    main()
