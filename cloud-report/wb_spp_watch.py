from base64 import b64decode
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MOSCOW = timezone(timedelta(hours=3))
ACCOUNTS = {'STARTSEVA': 'ИП Старцева', 'MARTYNOV': 'ИП Мартынов'}
STATE = Path('.spp-state.enc')
AAD = b'wb-spp-watch-v1'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


CLIENT = build_opener(NoRedirect)


def request(url, headers, body=None):
    payload = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    with CLIENT.open(Request(url, data=payload, headers=headers), timeout=30) as reply:
        return json.load(reply)


def timestamp(value):
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=MOSCOW) if dt.tzinfo is None else dt.astimezone(MOSCOW)


def fetch_orders(token, start):
    query = urlencode({'dateFrom': start.isoformat(timespec='seconds'), 'flag': 0})
    rows = request('https://statistics-api.wildberries.ru/api/v1/supplier/orders?' + query,
                   {'Authorization': token})
    if not isinstance(rows, list) or len(rows) >= 80000:
        raise ValueError('Incomplete orders response')
    return rows


def latest_orders(rows, start):
    latest = {}
    for row in rows:
        spp = row.get('spp')
        if row.get('isCancel') is not False or spp is None:
            continue
        article = str(row.get('supplierArticle') or '').strip()
        if not article:
            continue
        ordered = timestamp(row['date'])
        rate = Decimal(str(spp))
        if ordered < start or not rate.is_finite() or not 0 <= rate <= 100:
            continue
        # Compare the same variant. Barcode and card ID stay inside the encrypted cache.
        size = str(row.get('techSize') or '')
        key = json.dumps([row.get('nmId'), article, size, row.get('barcode')], ensure_ascii=False)
        prior = latest.get(key)
        if prior is None or ordered > timestamp(prior['date']):
            latest[key] = {'article': article, 'size': size, 'rate': str(rate.normalize()),
                           'date': ordered.isoformat(), 'ambiguous': False}
        elif ordered == timestamp(prior['date']) and rate != Decimal(prior['rate']):
            prior['ambiguous'] = True
    return {key: event for key, event in latest.items() if not event.pop('ambiguous')}


def collect_changes(previous, latest):
    changes = []
    for key, current in sorted(latest.items(), key=lambda item: (item[1]['article'], item[1]['size'])):
        old = previous.get(key)
        if old is not None and timestamp(old['date']) >= timestamp(current['date']):
            continue
        if old is not None and Decimal(old['rate']) != Decimal(current['rate']):
            changes.append((key, old['rate'], current))
        else:
            previous[key] = current
    return changes


def decimal_text(value):
    return format(value, 'f').replace('.', ',')


def line(old, new):
    before, after = Decimal(old), Decimal(new['rate'])
    delta = after - before
    mark = '📈' if delta > 0 else '📉'
    sign = '+' if delta > 0 else '−'
    size = f" ({new['size']})" if new['size'] not in ('', '0') else ''
    article = ' '.join(new['article'].split())[:160]
    return (f"{mark} {article}{size} · {decimal_text(before)}% → {decimal_text(after)}% "
            f"({sign}{decimal_text(abs(delta))} п. п.)")


def chunks(changes, heading):
    batch, size = [], len(heading)
    for change in changes:
        _, old, new = change
        value = line(old, new)
        if batch and size + len(value) + 1 > 3400:
            yield batch
            batch, size = [], len(heading)
        batch.append((change, value))
        size += len(value) + 1
    if batch:
        yield batch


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


def main():
    cipher = AESGCM(b64decode(os.environ['DIMENSION_STATE_KEY'].strip(), validate=True))
    data = read_state(cipher)
    group = os.environ['TELEGRAM_WB_SPP_GROUP_ID'].strip()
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
    if str(chat['id']) != group or chat['type'] not in ('group', 'supergroup') or chat.get('title', '').strip().casefold() != 'спп wb':
        raise ValueError('Telegram group verification failed')

    start = datetime.now(MOSCOW) - timedelta(days=2)
    errors = 0
    delivered = 0
    for account, name in ACCOUNTS.items():
        try:
            token = os.environ[f'WB_{account}_TOKEN'].strip()
            if not token:
                raise ValueError('Missing WB credential')
            latest = latest_orders(fetch_orders(token, start), start)
            previous = data.setdefault(account, {})
            changes = collect_changes(previous, latest)
            save_state(cipher, data)
            heading = f'🚲 СПП Wildberries · {name}\n🛒 Изменения по новым заказам'
            for batch in chunks(changes, heading):
                message = heading + '\n\n' + '\n'.join(value for _, value in batch)
                receipt = telegram('sendMessage', text=message)
                if not receipt.get('message_id') or str(receipt['chat']['id']) != group:
                    raise ValueError('Telegram delivery not confirmed')
                for (key, _, event), _ in batch:
                    previous[key] = event
                save_state(cipher, data)
                delivered += 1
            print(f'{account}: WB query completed')
        except Exception as exc:
            errors += 1
            print(f'{account}: check failed ({type(exc).__name__}, HTTP {getattr(exc, "code", "n/a")})')
    print(f'Confirmed Telegram alerts: {delivered}')
    if errors:
        sys.exit(1)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # Never include exception text. Network exceptions can contain a signed URL.
        sys.exit(f'SPP check failed ({type(exc).__name__}, HTTP {getattr(exc, "code", "n/a")})')
