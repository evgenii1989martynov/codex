from base64 import b64decode
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import os
from pathlib import Path
import sys
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MOSCOW = timezone(timedelta(hours=3))
ACCOUNTS = {'STARTSEVA': 'ИП Старцева', 'MARTYNOV': 'ИП Мартынов'}
STATE = Path('.ozon-coinvest-state.enc')
AAD = b'ozon-coinvest-watch-v1'
MISSING = 'Артикул не получен'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


CLIENT = build_opener(NoRedirect)


def request(url, headers, body):
    payload = json.dumps(body, ensure_ascii=False).encode()
    with CLIENT.open(Request(url, data=payload, headers=headers), timeout=30) as reply:
        return json.load(reply)


def rubles(value):
    if not isinstance(value, dict) or value.get('currency') != 'RUB':
        return None
    amount = Decimal(value['amount'])
    return amount if amount.is_finite() else None


def load_sales(oz, day, seen):
    result = {}
    visited = set()
    body = {'date': str(day), 'limit': 1000}
    for _ in range(50):
        page = oz('v1/finance/accrual/by-day', body)
        rows = page['accruals']
        for row in rows:
            key = str(row['accrual_id'])
            if key in visited:
                raise ValueError('Repeated accrual across pages')
            visited.add(key)
            if key in seen:
                continue
            sold = []
            for product in (row.get('posting') or {}).get('products') or []:
                commission = product.get('commission') or {}
                seller = rubles(commission.get('seller_price'))
                if seller is None or seller <= 0:
                    continue
                count = int(product['quantity'])
                if count <= 0 or not product.get('sku'):
                    continue
                coinvest = rubles(commission.get('coinvestment'))
                if coinvest is None:
                    # Incomplete sale records may be filled by the next poll.
                    sold = None
                    break
                sold.append((str(product['sku']), count, coinvest))
            if sold:
                result[key] = (str(day), sold)
        next_id = page.get('last_id')
        if not next_id:
            return result
        if not rows or next_id == body.get('last_id'):
            raise ValueError('Incomplete accrual pagination')
        body['last_id'] = next_id
    raise ValueError('Accrual pagination limit reached')


def map_articles(oz, skus):
    skus = list(skus)
    articles = defaultdict(set)
    for i in range(0, len(skus), 500):
        rows = oz('v3/product/info/list', {'sku': skus[i:i + 500]})['items']
        for row in rows:
            article = str(row.get('offer_id') or '').strip()
            if not article:
                continue
            for source in [row, *(row.get('sources') or [])]:
                sku = str(source.get('sku'))
                if sku in skus:
                    articles[sku].add(article)
    return {sku: next(iter(names)) for sku, names in articles.items() if len(names) == 1}


def aggregate(entries, articles):
    data = {}
    for _, sold in entries.values():
        for sku, quantity, coinvest in sold:
            article = articles.get(sku)
            key = ('offer:' + article) if article else ('sku:' + sku)
            row = data.setdefault(key, {'article': article or MISSING, 'quantity': 0, 'amount': Decimal(0)})
            row['amount'] += coinvest
            row['quantity'] += quantity
    for row in data.values():
        row['rate'] = str((row.pop('amount') / row['quantity']).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
    return data


def format_amount(amount):
    return format(amount, '.2f').replace('.', ',')


def describe(old, new):
    before, after = Decimal(old['rate']), Decimal(new['rate'])
    delta = after - before
    mark, sign = ('📈', '+') if delta > 0 else ('📉', '−')
    article = ' '.join(new['article'].split())[:160]
    return (f"{mark} {article} · {format_amount(before)} → {format_amount(after)} ₽/шт. "
            f"({sign}{format_amount(abs(delta))} ₽) · {new['quantity']} шт.")


def messages(changes, title):
    lines = []
    size = len(title)
    for old, new in changes:
        line = describe(old, new)
        if lines and size + len(line) + 1 > 3400:
            yield title + '\n\n' + '\n'.join(lines)
            lines, size = [], len(title)
        lines.append(line)
        size += len(line) + 1
    if lines:
        yield title + '\n\n' + '\n'.join(lines)


def read_state(cipher):
    if not STATE.exists():
        return {}
    raw = STATE.read_bytes()
    return json.loads(cipher.decrypt(raw[:12], raw[12:], AAD))


def save_state(cipher, data):
    nonce = os.urandom(12)
    payload = json.dumps(data, ensure_ascii=False).encode()
    temporary = STATE.with_suffix('.tmp')
    temporary.write_bytes(nonce + cipher.encrypt(nonce, payload, AAD))
    temporary.replace(STATE)


def collect_account(oz, prior, today):
    seen = prior.setdefault('seen', {})
    new = {}
    for day in (today - timedelta(days=1), today):
        new.update(load_sales(oz, day, seen))
    articles = prior.setdefault('articles', {})
    missing = {sku for _, sold in new.values() for sku, _, _ in sold if sku not in articles}
    if missing:
        articles.update(map_articles(oz, missing))
    values = aggregate(new, articles)
    previous = prior.setdefault('values', {})
    changes = [(previous[key], row) for key, row in values.items()
               if key in previous and previous[key]['rate'] != row['rate']]
    changes.sort(key=lambda c: (-abs(Decimal(c[1]['rate'])-Decimal(c[0]['rate'])), c[1]['article']))
    # Keep only recent event IDs. No buyer or posting identifiers are sent to Telegram.
    cutoff = str(today - timedelta(days=7))
    updated_seen = {key: day for key, day in seen.items() if day >= cutoff}
    updated_seen.update({key: day for key, (day, _) in new.items()})
    return changes, {'seen': updated_seen, 'articles': articles, 'values': {**previous, **values}}


def main():
    cipher = AESGCM(b64decode(os.environ['DIMENSION_STATE_KEY'].strip(), validate=True))
    data = read_state(cipher)
    group = os.environ['TELEGRAM_REPORT_GROUP_ID'].strip()
    bot = os.environ['TELEGRAM_BOT_TOKEN'].strip()
    if not bot or not group.startswith('-') or not group[1:].isdigit():
        raise ValueError('Telegram configuration is incomplete')

    def telegram(method, **params):
        payload = request('https://api.telegram.org/bot' + bot + '/' + method,
                          {'Content-Type': 'application/json'}, {'chat_id': group, **params})
        if payload.get('ok') is not True:
            raise ValueError('Telegram did not confirm request')
        return payload['result']

    chat = telegram('getChat')
    if str(chat['id']) != group or chat['type'] not in ('group', 'supergroup') or 'итоги' not in chat.get('title', '').casefold():
        raise ValueError('Telegram group verification failed')

    today = datetime.now(MOSCOW).date()
    errors = 0
    delivered = 0
    for account, name in ACCOUNTS.items():
        try:
            headers = {'Client-Id': os.environ[f'OZON_{account}_CLIENT_ID'].strip(),
                       'Api-Key': os.environ[f'OZON_{account}_TOKEN'].strip(),
                       'Content-Type': 'application/json'}

            def oz(method, body):
                return request('https://api-seller.ozon.ru/' + method, headers, body)

            def deliver_pending(record):
                completed = 0
                pending = record.get('pending', [])
                while pending:
                    receipt = telegram('sendMessage', text=pending[0])
                    if not receipt.get('message_id') or str(receipt['chat']['id']) != group:
                        raise ValueError('Telegram delivery not confirmed')
                    pending.pop(0)
                    save_state(cipher, data)
                    completed += 1
                return completed

            previous = data.get(account, {})
            delivered += deliver_pending(previous)
            changes, updated = collect_account(oz, previous, today)
            title = f'🟦 Соинвест Ozon · {name}\n🛒 Новые начисления по продажам'
            updated['pending'] = list(messages(changes, title))
            data[account] = updated
            save_state(cipher, data)
            delivered += deliver_pending(updated)
            print(f'{account}: Ozon query completed')
        except Exception as exc:
            errors += 1
            print(f'{account}: check failed ({type(exc).__name__}, HTTP {getattr(exc, "code", "n/a")})')
    print(f'Confirmed Telegram reports: {delivered}')
    if errors:
        sys.exit(1)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        sys.exit(f'Ozon co-investment check failed ({type(exc).__name__}, HTTP {getattr(exc, "code", "n/a")})')
