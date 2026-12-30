import argparse
import base64
import collections
import datetime as dt
from decimal import Decimal
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


ROOT = Path(__file__).resolve().parents[1]
WORK = Path(__file__).resolve().parent
CLOUD = os.environ.get('GITHUB_ACTIONS') == 'true'
STATE = WORK / ('hourly-dimension-state.json' if CLOUD else 'state.json')
OUTPUT = Path(os.environ.get('RUNNER_TEMP', str(WORK))) / 'dimension-reports' if CLOUD else ROOT / 'output' / 'pdf' / 'Сторож габаритов'
MOSCOW = dt.timezone(dt.timedelta(hours=3))
ACCOUNTS = {
    'wb-startseva': 'WB · ИП Старцева',
    'wb-martynov': 'WB · ИП Мартынов',
    'oz-startseva': 'Ozon · ИП Старцева',
    'oz-martynov': 'Ozon · ИП Мартынов',
}
LABELS = {'high': '> 2 л', 'medium': '> 1 л', 'low': 'До 1 л', 'shape': 'Форма', 'data': 'Данные'}
GROUP_SCRIPT = ROOT / 'Сторож-цен' / 'send-report.ps1'


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write(path, value):
    scratch = path.with_suffix('.tmp')
    scratch.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    scratch.replace(path)


def initial_state():
    if STATE.exists():
        return read(STATE)
    accounts = {}
    for path in sorted((ROOT / 'dimension-history').glob('????-??-??.json'), reverse=True):
        stored = read(path)
        for key in ACCOUNTS:
            record = stored.get(key, {})
            if record.get('Date') and record.get('Cards') and key not in accounts:
                accounts[key] = record
        if len(accounts) == len(ACCOUNTS):
            break
    return {'accounts': accounts, 'pending': []}


def collect():
    if CLOUD:
        command = ['pwsh', '-File', str(WORK / 'dimensions.ps1'), '-CatalogOnly']
    else:
        command = [os.environ['DIMENSION_PWSH'], '-File', str(ROOT / 'send-dimension-report.ps1'), '-CatalogOnly']
    cmd = [command[0], '-NoProfile', '-NonInteractive', *command[1:]]
    result = subprocess.run(cmd, check=False, capture_output=True, timeout=360)
    if result.returncode:
        raise RuntimeError(f'Сбор каталога завершился с кодом {result.returncode}')
    return json.loads(result.stdout.decode('utf-8-sig'))


def sides(value):
    if not value:
        return None
    try:
        numbers = tuple(Decimal(x) for x in re.split(r'\s*[x×]\s*', value))
    except (ValueError, ArithmeticError):
        return None
    if len(numbers) != 3 or not all(n.is_finite() and n > 0 for n in numbers):
        return None
    return numbers


def volume(dims):
    if dims is None:
        return None
    return dims[0] * dims[1] * dims[2] / Decimal(1_000_000)


def assess(before, after):
    old, new = sides(before), sides(after)
    if old is None or new is None:
        return ('data', None) if old != new else (None, None)
    if sorted(old) == sorted(new):
        return None, None
    delta = volume(new) - volume(old)
    if abs(delta) > 2:
        return 'high', delta
    if abs(delta) > 1:
        return 'medium', delta
    return ('low' if delta else 'shape'), delta


def scan(state, current):
    updated = dict(state['accounts'])
    results = []
    for key, label in ACCOUNTS.items():
        previous = state['accounts'].get(key, {})
        reply = current.get(key, {})
        if not reply.get('Cards'):
            results.append({'label': label, 'error': reply.get('Error', 'Пустая выгрузка'), 'base': previous.get('Date')})
            continue
        old = {str(c['Id']): c for c in previous.get('Cards', [])}
        cards = []
        changes = []
        added = 0
        missing = 0
        for src in reply['Cards']:
            card = dict(src)
            article = str(card.get('Sku') or '').strip() or 'Артикул не получен'
            raw = card.get('Dimensions')
            valid = sides(raw) is not None
            missing += not valid
            prev = old.pop(str(card['Id']), None)
            if prev is None:
                added += 1
            else:
                last = prev.get('LastValid') or prev.get('Dimensions')
                last_date = prev.get('LastValidDate') or previous.get('Date')
                comparison = last if valid else prev.get('Dimensions')
                category, delta = assess(comparison, raw)
                recovered = valid and sides(prev.get('Dimensions')) is None
                if recovered and category is None:
                    category = 'data'
                if category:
                    info = ''
                    if recovered:
                        info = 'Габариты восстановлены'
                        if last:
                            info += f' · сравнение с {last_date}'
                    elif not valid:
                        info = 'Не все стороны доступны'
                    changes.append({'account': label, 'article': article, 'before': comparison, 'after': raw,
                                    'delta': delta, 'class': category, 'info': info})
                if not valid and last:
                    card.update(LastValid=last, LastValidDate=last_date)
            if valid:
                card.update(LastValid=raw, LastValidDate=reply.get('Date'))
            cards.append(card)
        updated[key] = {'Date': reply['Date'], 'Cards': cards}
        results.append({'label': label, 'base': previous.get('Date'), 'count': len(cards),
                        'added': added if previous else None, 'left': len(old) if previous else None,
                        'missing': missing, 'changes': changes})
    return updated, results


def number(value, signed=False, precision=6):
    if value is None:
        return 'н/д'
    rendered = f'{value:.{precision}f}'.rstrip('0').rstrip('.')
    if not rendered or rendered == '-0':
        rendered = '0'
    if signed and value > 0:
        rendered = '+' + rendered
    return rendered.replace('-', '−').replace('.', ',')


def dims(value):
    parsed = sides(value)
    return ' × '.join(number(x, precision=3) for x in parsed) if parsed else 'н/д'


def ranked(results):
    severity = {'high': 0, 'medium': 1, 'low': 2, 'shape': 3, 'data': 4}
    return sorted((c for r in results for c in r.get('changes', [])),
                  key=lambda c: (severity[c['class']], -abs(c['delta'] or 0), c['account'], c['article']))


def esc(s):
    return html.escape(str(s))


def tab(headers, rows, css=''):
    def wrap(tag, vals):
        return '<tr>' + ''.join(f'<{tag}>{v}</{tag}>' for v in vals) + '</tr>'
    return f'<table class="{css}"><thead>{wrap("th", headers)}</thead><tbody>' + ''.join(wrap('td', r) for r in rows) + '</tbody></table>'


CSS = '''
@page{size:A4;margin:0}*{box-sizing:border-box}
body{margin:0;color:#16333c;font:10.4pt "Segoe UI",Arial,sans-serif}
.page{width:210mm;height:296.8mm;padding:15mm 15mm 17mm;page-break-after:always;position:relative}
.page:last-child{page-break-after:auto}
.eyebrow{font-size:9pt;letter-spacing:1.6px;text-transform:uppercase;color:#136a60;font-weight:700}
h1{font-size:32pt;line-height:1.03;margin:7px 0 11px}h2{font-size:15pt;margin:18px 0 7px}
p{line-height:1.42;margin:8px 0}.subtitle,.note{color:#4b646d}.note{font-size:9pt}
.lead{font-size:16pt;font-weight:600;line-height:1.26}
.metrics{display:flex;gap:8px;margin:17px 0}.metrics div{flex:1;background:#e8f4ef;border-top:3px solid #19766a;padding:9px}
.metrics small{display:block;color:#365863}.metrics b{font-size:23pt}
.metrics .high{background:#fce5e4;border-color:#a12527}.metrics .medium{background:#fff1d7;border-color:#9c5310}
table{width:100%;border-collapse:collapse;font-size:9pt;margin:9px 0 12px;font-variant-numeric:tabular-nums}
th,td{padding:7px 5px;text-align:right;border-bottom:1px solid #dfe9e8;vertical-align:middle}
th:first-child,td:first-child{text-align:left}th{background:#e5efee;color:#153745}tr:nth-child(even) td{background:#f7faf9}
.detail td,.detail th{text-align:left;font-size:8.7pt}.detail td{overflow-wrap:anywhere}
.detail td:nth-child(3),.detail td:nth-child(4),.detail td:nth-child(5){white-space:nowrap}
.badge{padding:3px 4px;display:inline-block;font-size:8.5pt;font-weight:700;border-radius:3px;white-space:nowrap}
.high .badge,.badge.high{color:#861519;background:#fce5e4}.medium .badge,.badge.medium{color:#824909;background:#fff1d7}
.badge.low,.badge.shape,.badge.data{background:#e8f1f0;color:#365863}
footer{position:absolute;bottom:10mm;left:15mm;right:15mm;border-top:1px solid #d5e4e0;color:#55747b;padding-top:5px;font-size:8.5pt;display:flex;justify-content:space-between}
@media print{body{print-color-adjust:exact;-webkit-print-color-adjust:exact}}
'''


def document(results, timestamp):
    changes = ranked(results)
    counts = collections.Counter(c['class'] for c in changes)
    checked = [r for r in results if 'error' not in r]
    comparable = [r for r in checked if r.get('base')]
    account_rows = []
    for r in results:
        if 'error' in r:
            account_rows.append([esc(r['label']), esc(r.get('base') or 'н/д'), 'н/д', 'н/д', 'н/д', 'н/д', 'Не проверен'])
        else:
            account_rows.append([esc(r['label']), esc(r.get('base') or 'Первый снимок'), str(r['count']),
                                 str(len(r['changes'])) if r.get('base') else 'н/д',
                                 str(r['added']) if r['added'] is not None else 'н/д',
                                 str(r['left']) if r['left'] is not None else 'н/д', str(r['missing'])])
    cover = '<div class="eyebrow">Wildberries и Ozon</div><h1>Сторож габаритов</h1>'
    cover += f'<p class="subtitle">{timestamp:%d.%m.%Y %H:%M} МСК · габариты упаковки из карточек товаров</p>'
    if changes:
        cover += f'<p class="lead">Обнаружено изменений: {len(changes)}. Изменений объёма больше 2 л: {counts["high"]}.</p>'
    elif len(comparable) == len(ACCOUNTS):
        cover += '<p class="lead">Изменений габаритов по четырём кабинетам не обнаружено.</p>'
    else:
        cover += '<p class="lead">Завершено сравнение доступных снимков. Проверьте охват кабинетов ниже.</p>'
    cover += f'<div class="metrics"><div><small>Проверено кабинетов</small><b>{len(checked)} / 4</b></div><div><small>Карточек в выгрузке</small><b>{sum(r["count"] for r in checked)}</b></div>'
    metric = lambda k: str(counts[k]) if comparable else 'н/д'
    cover += f'<div class="high"><small>Более 2 л</small><b>{metric("high")}</b></div><div class="medium"><small>Более 1 л, до 2 л</small><b>{metric("medium")}</b></div></div>'
    cover += '<h2>Проверка по кабинетам</h2>' + tab(['Кабинет','База сравнения','Карточек','Изменено','Новые','Выбыли','Без сторон'], account_rows)
    for r in results:
        if 'error' in r:
            cover += f'<p class="note">{esc(r["label"])} · {esc(r["error"])}. Предыдущий снимок сохранён.</p>'
    gains = sum(1 for c in changes if c['delta'] is not None and c['delta'] > 0)
    losses = sum(1 for c in changes if c['delta'] is not None and c['delta'] < 0)
    if comparable:
        cover += f'<p>Увеличение объёма: {gains}. Уменьшение: {losses}. Изменение формы при том же объёме: {counts["shape"]}. Изменение доступности данных: {counts["data"]}.</p>'
    cover += ('<h2>Пороги оповещения</h2><p><span class="badge high">&gt; 2 л</span> красный уровень · '
              '<span class="badge medium">&gt; 1 л</span> янтарный уровень до 2 л включительно. Уровень определяется '
              'по модулю изменения; знак показывает направление.</p><p class="note">Объём вычисляется из трёх сторон упаковки. '
              'Перестановка одинаковых сторон не считается изменением. Новые и выбывшие карточки учитываются отдельно.</p>'
              '<p class="note"><a href="https://dev.wildberries.ru/knowledge-base/articles/01a29bc7-8a5f-7195-bc2e-a6c75b7723da">Документация WB по габаритам</a> · '
              '<a href="https://docs.ozon.ru/api/seller/en/">Ozon Seller API</a></p>')
    pages = [cover]
    for offset in range(0, len(changes), 20):
        batch = changes[offset:offset+20]
        rows = []
        for c in batch:
            before_volume, after_volume = volume(sides(c['before'])), volume(sides(c['after']))
            if c['class'] == 'data' and c['info'] == 'Габариты восстановлены':
                before_volume = None
            rows.append([
                esc(c['account']), esc(c['article']), esc(dims(c['before'])), esc(dims(c['after'])),
                esc(number(before_volume) + ' → ' + number(after_volume)),
                f'<span class="badge {c["class"]}">{esc(LABELS[c["class"]])}</span> {esc(number(c["delta"], signed=True))}',
                esc(c['info']),
            ])
        section = '<div class="eyebrow">Сравнение с предыдущим снимком</div><h1>Изменившиеся товары</h1>'
        section += '<p class="subtitle">Стороны в мм. Объём и изменение объёма в литрах.</p>'
        section += tab(['Кабинет','Артикул продавца','Было','Стало','Объём, л','Уровень / Δ','Комментарий'], rows, 'detail')
        pages.append(section)
    body = ''.join(f'<section class="page">{page}<footer><span>Габариты упаковки · {timestamp:%d.%m.%Y}</span><span>{i} / {len(pages)}</span></footer></section>' for i,page in enumerate(pages,1))
    return '<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>Сторож габаритов</title><style>'+CSS+'</style></head><body>'+body+'</body></html>'


def render(results, timestamp):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    path = OUTPUT / f'Габариты WB и Ozon — {timestamp:%Y-%m-%d %H-%M-%S}.pdf'
    if CLOUD:
        browser = shutil.which('google-chrome') or shutil.which('chromium')
        if not browser:
            raise RuntimeError('Chromium недоступен для генерации PDF')
    else:
        browser = str(Path(os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)')) / 'Microsoft/Edge/Application/msedge.exe')
    with tempfile.TemporaryDirectory(prefix='dimwatch-') as name:
        work = Path(name)
        markup = work / 'report.html'
        stage = work / 'report.pdf'
        markup.write_text(document(results, timestamp), encoding='utf-8')
        run = subprocess.run([browser, '--headless=new', '--disable-gpu', '--no-pdf-header-footer',
                              f'--user-data-dir={work / "browser"}', f'--print-to-pdf={stage}', markup.as_uri()],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=75,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if run.returncode or not stage.is_file():
            raise RuntimeError('Не удалось сформировать PDF')
        with stage.open('rb') as pdf:
            if pdf.read(5) != b'%PDF-':
                raise RuntimeError('Некорректный PDF')
        staging_copy = path.with_suffix('.tmp')
        shutil.copyfile(stage, staging_copy)
        staging_copy.replace(path)
    return path


def telegram_credentials():
    group = os.environ.get('TELEGRAM_REPORT_GROUP_ID', '').strip()
    if CLOUD:
        token = os.environ.get('TELEGRAM_BOT_TOKEN','').strip()
        if not token or not re.fullmatch(r'-\d+', group):
            raise RuntimeError('Группа Telegram «Итоги» не настроена')
        return token,group
    if not group:
        config = GROUP_SCRIPT.read_text(encoding='utf-8-sig')
        matches = re.findall(r"'(-\d+)'", config)
        if len(set(matches)) == 1:
            group = matches[0]
    if not re.fullmatch(r'-\d+', group):
        raise RuntimeError('Группа Telegram «Итоги» не настроена')
    script = """$directory=Join-Path $env:LOCALAPPDATA 'CodexMarketplace/keys'
$file=Join-Path $directory 'telegram-reports.dpapi'
if (!(Test-Path -LiteralPath $file)) {$file='./telegram-reports.dpapi'}
$secret=(Get-Content -Raw -LiteralPath $file).Trim() | ConvertTo-SecureString
[Console]::Write([Net.NetworkCredential]::new('', $secret).Password)
"""
    proc = subprocess.run([os.environ['DIMENSION_PWSH'],'-NoProfile','-NonInteractive','-Command',script],
                          cwd=ROOT, capture_output=True, check=False, timeout=20)
    if proc.returncode or not proc.stdout:
        raise RuntimeError('Нельзя прочитать настройки Telegram')
    return proc.stdout.decode('utf-8').strip(), group


def telegram_request(token, method, data, mime, timeout):
    url = f'https://api.telegram.org/bot{token}/{method}'
    request = urllib.request.Request(url, data=data, headers={'Content-Type': mime}, method='POST')
    attempts = 3 if method == 'getChat' else 1
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as err:
            detail = f'HTTP {err.code}'
            if err.code != 429 and err.code < 500:
                break
        except (urllib.error.URLError, TimeoutError, ValueError) as err:
            detail = type(getattr(err, 'reason', err)).__name__
        if attempt + 1 < attempts:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'Telegram {method}: нет подтверждения ({detail})') from None


def group_check(token, group):
    data = urllib.parse.urlencode({'chat_id':group}).encode()
    reply = telegram_request(token, 'getChat', data, 'application/x-www-form-urlencoded', 15)
    chat = reply.get('result', {})
    if (not reply.get('ok') or str(chat.get('id')) != group or chat.get('type') not in ('group','supergroup')
            or not re.search(r'\bитоги\b', chat.get('title', ''), re.IGNORECASE)):
        raise RuntimeError('Группа Telegram «Итоги» не подтверждена')


def caption(results, timestamp):
    changes = ranked(results)
    counts = collections.Counter(c['class'] for c in changes)
    lines = [f'Габариты · {timestamp:%d.%m.%Y} · {len(changes)} изменений',
             f'🔴 Более 2 л: {counts["high"]} | 🟠 Более 1 л и до 2 л: {counts["medium"]}']
    for c in changes[:5]:
        marker = {'high':'🔴','medium':'🟠'}.get(c['class'],'•')
        delta = (number(c['delta'],signed=True) + ' л') if c['delta'] is not None else c['info']
        lines.append(f'{marker} {c["account"]} · {c["article"]} · {delta}')
    if len(changes) > 5:
        lines.append(f'Ещё {len(changes)-5} — в приложенном PDF.')
    return '\n'.join(lines)[:1000]


def deliver(filename, pdf, title, token, group):
    marker = uuid.uuid4().hex
    start = f'--{marker}\r\n'
    fields = ['chat_id', 'caption']
    records = [f'{start}Content-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode('utf-8')
               for key,value in zip(fields, (group,title))]
    doc = f'{start}Content-Disposition: form-data; name="document"; filename="{filename}"\r\nContent-Type: application/pdf\r\n\r\n'
    data = b''.join(records) + doc.encode('utf-8') + pdf + f'\r\n--{marker}--\r\n'.encode()
    reply = telegram_request(token, 'sendDocument', data, f'multipart/form-data; boundary={marker}', 50)
    message = reply.get('result', {})
    if not reply.get('ok') or not message.get('message_id') or str(message.get('chat',{}).get('id')) != group:
        raise RuntimeError('Telegram не подтвердил доставку PDF')


def run(notify):
    preview_existing = CLOUD and not notify and STATE.exists()
    state = initial_state()
    timestamp = dt.datetime.now(MOSCOW)
    updated, results = scan(state, collect())
    changes = ranked(results)
    report = render(results, timestamp) if changes or not CLOUD or not notify else None
    state['accounts'] = updated
    if notify and changes:
        entry = {'file': str(report), 'caption': caption(results, timestamp)}
        if CLOUD:
            entry['pdf'] = base64.b64encode(report.read_bytes()).decode('ascii')
        state['pending'].append(entry)
    if not preview_existing:
        write(STATE,state)
    counts = collections.Counter(c['class'] for c in changes)
    if CLOUD:
        print(f'Hourly marketplace check: {sum("error" not in r for r in results)}/4 accounts checked, '
              f'report generated: {bool(report)}, mode: {"scheduled" if notify else "preview"}.', flush=True)
    else:
        print(json.dumps({'report': str(report), 'status': [{k:v for k,v in r.items() if k != 'changes'}
              for r in results], 'changed':len(changes), 'levels':dict(counts)},ensure_ascii=False), flush=True)
    if notify and state['pending']:
        token, group = telegram_credentials()
        group_check(token, group)
        while state['pending']:
            entry = state['pending'][0]
            path = Path(entry['file'])
            pdf = base64.b64decode(entry['pdf'], validate=True) if 'pdf' in entry else path.read_bytes()
            deliver(path.name,pdf,entry['caption'],token,group)
            state['pending'].pop(0)
            write(STATE,state)
    if any('error' in r for r in results):
        raise RuntimeError('Один или несколько кабинетов не проверены')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument('--notify',action='store_true')
    flags.add_argument('--verify-group',action='store_true')
    args = parser.parse_args()
    try:
        if args.verify_group:
            group_check(*telegram_credentials())
            print('Telegram: группа «Итоги» подтверждена, выполнена только проверка адресата.')
        else:
            run(args.notify)
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as err:
        # Network exceptions are replaced with a message that cannot contain the bot token.
        print(str(err),file=sys.stderr)
        raise SystemExit(1)
