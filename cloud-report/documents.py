from sales import *
from pathlib import Path
from openpyxl import Workbook,load_workbook
from openpyxl.styles import PatternFill,Font,Alignment
from openpyxl.utils import get_column_letter
from reportlab.pdfgen.canvas import Canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
import subprocess,re,sys

# Bound retry time for optional sections independently of the sales API.
def request(url,headers,body=None):
    data=json.dumps(body).encode() if body is not None else None
    for attempt in range(2):
        try:
            with urlopen(Request(url,data=data,headers=headers),timeout=14) as response:
                return json.load(response,parse_float=Decimal)
        except HTTPError as exc:
            if attempt or exc.code not in (429,500,502,503,504): raise
            sleep(3)
        except OSError:
            if attempt: raise
            sleep(1)

def check_destinations():
    for key in ['TELEGRAM_CHAT_ID','TELEGRAM_REPORT_GROUP_ID']:
        print('Checking',key)
        target=os.environ[key].strip()
        chat=request('https://api.telegram.org/bot'+os.environ['TELEGRAM_BOT_TOKEN'].strip()+'/getChat',{'Content-Type':'application/json'},{'chat_id':target})['result']
        check(str(chat['id'])==target)
        check(chat['type']=='private' if key=='TELEGRAM_CHAT_ID' else 'итоги' in chat['title'].casefold())
    print('Both destinations verified')
try:
    check_destinations()
except Exception as error:
    print('Destination check',type(error).__name__,getattr(error,'code',''))
    raise RuntimeError('Check Telegram destinations') from None

today=datetime.now(timezone(timedelta(hours=3))).date()
end=today-timedelta(days=1)
week=end-timedelta(days=6)
prev=week-timedelta(days=7)
period=f'{week:%d.%m.%Y} – {end:%d.%m.%Y}'
missing='Артикул не получен'
history=Path(__file__).parent/'dimension-history'
def read(p):
    return json.loads(p.read_text(encoding='utf-8-sig')) if p else {}
path=history/f'{today}.json'
state=read(path)
old=read(max((p for p in history.glob('*.json') if p.name<path.name),default=None))
idle=[]; daily=[]; detail=[]; trend=[]; risk=[]; lost=[]; cards=[]; variants=[]; falls=[]; dims=[]; prices=[]; quality=[]; gaps=[]; weekly=[]
metrics=['GrossRevenue','NetProfit','Adv','OrdersCount','LastStocksPresent','LostRevenue','CostForPurchase']
def safe(title,fn,default=None):
    try:
        return fn()
    except Exception as e:
        print('Unavailable',title,type(e).__name__,getattr(e,'code',''))
        gaps.append([label,title,'Нет данных'])
        return default

def total(rows,k):
    return sum_known([r.get(k) for r in rows])
def stats(v):
    rev,profit,adv=[v.get(k) for k in metrics[:3]]
    return [rev,profit,100*profit/rev if rev and profit!=None else None,abs(adv) if adv!=None else None,100*abs(adv)/rev if rev and adv!=None else None]
def aggregate(rows):
    return {k:total(rows,k) for k in metrics}
def econ(a,b):
    config=json.loads(os.environ['TORGSTAT_ACCOUNTS'])
    key='wb' if wb else 'oz'
    matches=[r for r in config if r['platform']==key and owner.lower() in r['label'].lower()]
    check(len(matches)==1)
    data=request(f'https://api.torgstat.ru/v1/{key}/goods-economy',
        {'Authorization':'Bearer '+os.environ['TORGSTAT_TOKEN'],'Content-Type':'application/json'},
        dict(connectionIds=[int(matches[0]['connection'])],dateFrom=str(a),dateTo=str(b),groupBy=group,metrics=metrics))
    rows=data['data']['goods']
    check(rows)
    return rows

def oz(method,body):
    return request('https://api-seller.ozon.ru/'+method,headers,body)
def catalog():
    for i in range(0,len(items),500):
        rows=oz('v3/product/info/list',{'product_id':[int(k) for k in list(items)[i:i+500]]})['items']
        for r in rows:
            info=items.get(str(r['id']))
            if not info: continue
            info['GroupKey']=(r.get('model_info') or {}).get('model_id')
            for source in [r]+(r.get('sources') or []):
                if source.get('sku'): sku_map[str(source['sku'])]=info.get('Sku')
def price_list():
    result={}
    cursor=''
    for i in range(100):
        if wb:
            batch=request(f'https://discounts-prices-api.wildberries.ru/api/v2/list/goods/filter?limit=1000&offset={1000*i}',headers)['data']['listGoods']
            for r in batch:
                amounts=[float(v['discountedPrice']) for v in r['sizes'] if v.get('discountedPrice') is not None]
                if amounts: result[str(r['nmID'])]=min(amounts)
            if len(batch)<1000: break
        else:
            page=oz('v5/product/info/prices',dict(cursor=cursor,filter=dict(visibility='ALL'),limit=1000))
            for r in page['items']:
                if r['price'].get('price'): result[str(r['product_id'])]=float(r['price']['price'])
            cursor=page.get('cursor')
            if not cursor or len(page['items'])<1000: break
    check(result)
    return result
def feedback(kind):
    start=datetime.combine(end,datetime.min.time(),tzinfo=timezone(timedelta(hours=3)))
    stop=start+timedelta(days=1)
    if wb:
        for mode in ('true','false'):
            sleep(0.7)
            q=f'isAnswered={mode}&take=5000&skip=0&dateFrom={int(start.timestamp())}&dateTo={int(stop.timestamp())-1}'
            for r in request('https://feedbacks-api.wildberries.ru/api/v1/'+kind+'?'+q,headers)['data'][kind] or []:
                quality.append([label,(r.get('productDetails') or {}).get('supplierArticle') or missing,title,r.get('productValuation'),'Обработан' if mode=='true' else 'Без ответа'])
    else:
        body={'limit':100,'sort_dir':'DESC','status':'ALL'} if kind=='reviews' else {'limit':100,'filter':{'date_from':start.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),'date_to':(stop-timedelta(seconds=1)).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}}
        for _ in range(30):
            page=oz('v1/'+kind[:-1]+'/list',body)
            for r in page[kind]:
                stamp=datetime.fromisoformat((r.get('published_at') or r['created_at']).replace('Z','+00:00'))
                if start<=stamp<stop: quality.append([label,sku_map.get(str(r['sku'])) or missing,title,r.get('rating'),None])
            if not page.get('has_next') or (page[kind] and stamp<start): break
            body['last_id']=page['last_id']

for platform in ('wb','ozon'):
  wb=platform=='wb'
  group='nm' if wb else 'sku'
  for account,owner in [('STARTSEVA','Старцева'),('MARTYNOV','Мартынов')]:
    label=('WB ' if wb else 'Ozon ')+owner
    prefix=platform.upper()+'_'+account
    token=os.environ[prefix+'_TOKEN']
    headers={'Authorization':token} if wb else {'Client-Id':os.environ[prefix+'_CLIENT_ID'],'Api-Key':token,'Content-Type':'application/json'}
    key=prefix+'_TOKEN' if wb else 'oz-'+account.lower()
    current=state.get(key,{})
    items={r['Id']:r for r in current.get('Cards',[]) if current.get('Date')==str(today)}
    if not items: gaps.append([label,'Габариты и состав карточек',str(today)])
    previous=old.get(key,{})
    past={r['Id']:r for r in previous.get('Cards',[])}
    sku_map={}
    if not wb: safe('Связки вариантов',catalog)
    price=safe('Цены',price_list,{})
    for k,item in items.items():
        art=item.get('Sku') or missing
        p=past.get(k,{})
        item['Price']=price.get(k)
        a,b=p.get('Price'),price.get(k)
        prices.append([label,art,previous.get('Date'),a,b,100*(b-a)/a if a and b!=None else None])
        x,y=p.get('Dimensions'),item.get('Dimensions')
        dims.append([label,art,previous.get('Date'),x,y,'Нет замера' if not x or not y else 'Изменено' if x!=y else 'Без изменений'])
    for kind,title in [('feedbacks' if wb else 'reviews','Отзывы'),('questions','Вопросы')]:
        safe(title,lambda:feedback(kind))
        sleep(0.7)
    fetch=collect(platform,account,end)
    day=values(fetch(end,end,'all',[])[0])
    daily.append([label]+[day.get(k) for k in ORDERS+SALES+ADS])
    def by_article(a,b):
        return {r['dimensions']['SKU']:(r['dimensions'].get('OfferID') or missing,values(r)) for r in fetch(a,b,group,SALES)}
    for art,v in safe('Продажи за день',lambda:by_article(end,end),{}).values():
        detail.append([label,art,v['SalesCount'],v['SalesSum']])
    before=safe('Продажи за прошлую неделю',lambda:by_article(prev,week-timedelta(days=1)),{})
    now=safe('Продажи за неделю',lambda:by_article(week,end),{})
    for k in before.keys()|now.keys():
        art=(now.get(k) or before[k])[0]
        a=before.get(k,(None,{}))[1].get('SalesSum')
        b=now.get(k,(None,{}))[1].get('SalesSum')
        trend.append([label,art,a,b,b-a if a!=None and b!=None else None,100*(b-a)/a if a and b!=None else None])
    links={r['Sku']:r.get('GroupKey') for r in items.values() if r.get('Sku')}
    def grouped(a,b):
        groups=defaultdict(list)
        for r in econ(a,b):
            d=r['dimensions']
            art=d.get('OfferID') or missing
            parent=(d.get('ImtID') if wb else None) or links.get(art)
            groups[(bool(parent),str(parent or d.get('NmID') or d.get('SKU')))].append((art,values(r)))
        return groups
    now=safe('Экономика за неделю',lambda:grouped(week,end),{})
    before=safe('Экономика за прошлую неделю',lambda:grouped(prev,week-timedelta(days=1)),{})
    allrows=[v for rows in now.values() for _,v in rows]
    weekly.append([label,*stats(aggregate(allrows)),total(allrows,'LostRevenue')])
    for k,rows in now.items():
        art=rows[0][0]
        roll=aggregate([v for _,v in rows])
        cards.append([label,art,len(rows),'Подтверждена' if k[0] else 'Связка не получена',*stats(roll)])
        oldrows=before.get(k,[])
        a=total([v for _,v in oldrows],'NetProfit')
        b=roll['NetProfit']
        if k[0] and a!=None and b!=None and a>b:
            falls.append([label,art,a,b,a-b,100*(b-a)/abs(a) if a else None])
        for r,v in rows:
            variants.append([label,art,r,*stats(v),v.get('CostForPurchase')])
            count,stock=v.get('OrdersCount'),v.get('LastStocksPresent')
            if count==0 and stock and stock>0: idle.append([label,r,stock])
            if count and stock!=None and 7*stock/count<7: risk.append([label,r,count,stock,7*stock/count])
            if (v.get('LostRevenue') or 0)>0: lost.append([label,r,v['LostRevenue']])
    print(platform,account,'day',all(x!=None for x in daily[-1][1:5]),'weekly',bool(now),'groups',any(k[0] for k in now))
path.write_text(json.dumps(state,ensure_ascii=False),encoding='utf8')
if not any(r[4]!=None or r[2]!=None for r in daily): raise RuntimeError('No daily data')

def desc(rows,i):
    return sorted(rows,key=lambda r:r[i] if r[i]!=None else -1e30,reverse=True)
falls=desc(falls,4)
lost=desc(lost,2)
detail=desc(detail,3)
trend.sort(key=lambda r:r[4] if r[4]!=None else 1e30)
risk.sort(key=lambda r:r[-1])
def workbook(name,sheets):
    book=Workbook()
    book.remove(book.active)
    for title,header,rows,source in sheets:
        sh=book.create_sheet(title)
        fields=header.split('|')
        sh.append([title+'   /   '+source])
        sh.merge_cells(start_row=1,end_row=1,start_column=1,end_column=len(fields))
        sh.append(fields)
        for row in rows or [['Нет строк для отображения']]:
            sh.append([float(x) if isinstance(x,Decimal) else x if x!=None else 'н/д' for x in row])
        for i,col in enumerate(fields,1):
            sh.column_dimensions[get_column_letter(i)].width=max(21,len(col)+4,36 if 'Артикул' in col or 'Статус' in col else 0)
        for row in sh:
            for c in row:
                if c.data_type=='f': c.data_type='s'
                c.number_format='#,##0.00' if isinstance(c.value,float) else 'General'
                if c.row<=2:
                    c.fill=PatternFill('solid',fgColor='18334C' if c.row==1 else '116861')
                    c.font=Font(name='Calibri',bold=True,color='FFFFFF',size=12)
                elif c.row%2==0: c.fill=PatternFill('solid',fgColor='EAF4F6')
                c.alignment=Alignment(vertical='center',wrap_text=True)
            sh.row_dimensions[row[0].row].height=37
        sh.freeze_panes='B3'
        sh.auto_filter.ref='A2:'+get_column_letter(len(fields))+str(sh.max_row)
    book.save(name)
    check(len(load_workbook(name,read_only=True).sheetnames)==len(sheets))
source=f'API WB и Ozon • {end:%d.%m.%Y}'
ts='Торгстарт • '+period+' • до внешних расходов'
pair='Кабинет|Артикул|'
money='Выручка ₽|Прибыль ₽|Маржа %|Реклама ₽|ДРР %'
card=('Карточки',pair+'Вариантов в отчёте|Статус связки|'+money,cards,ts)
var=('Варианты','Кабинет|Артикул группы|Артикул|'+money+'|Себестоимость ₽',variants,ts)
notes=('Источники','Кабинет|Показатель|Примечание',gaps+[['Все','н/д','Нет подтверждённых данных'],['Все','Продажи','До возвратов, заказы с отменами'],['Все','Сравнение',f'{prev} – {week-timedelta(days=1)}'],['Все','ДРР','Фактический, целевой лимит не задан'],['Все','Потери','В рейтинге только подтверждённые связки за оба периода'],['Все','Цены','WB от минимальной цены размера, Ozon по цене продавца']],period)
workbook('Аналитика.xlsx',[
('День','Кабинет|Заказы шт.|Заказы ₽|Продажи шт.|Продажи ₽|Реклама ₽|ДРР %',daily,source),
('Неделя','Кабинет|'+money+'|Упущенная выручка ₽',weekly,ts),card,var,
('Продажи',pair+'Штук|Сумма ₽',detail,source),
('Динамика',pair+'Прошлые 7 дней ₽|Последние 7 дней ₽|Разница ₽|Изменение %',trend,'API • '+period),
('Риски запасов',pair+'Заказы шт.|Остаток шт.|Дней запаса',risk,ts),
('Упущенные продажи',pair+'Упущенная выручка ₽',lost,ts),
('Цены',pair+'Дата сравнения|Было ₽|Стало ₽|Изменение %',prices,'API • '+str(today)),
('Габариты',pair+'Дата сравнения|Было мм|Стало мм|Статус',dims,'API • '+str(today)),
('Качество',pair+'Тип|Оценка|Статус',quality,source),notes])
workbook('Потери прибыли.xlsx',[
('Топ-10',pair+'Прошлые 7 дней ₽|Последние 7 дней ₽|Снижение ₽|Изменение %',falls[:10],ts),card,var,notes])

font=subprocess.check_output(['fc-match','-f','%{file}','DejaVu Sans'],text=True)
pdfmetrics.registerFont(TTFont('Body',font))
pdf=Canvas('Сводка.pdf',pagesize=(595,842))
def line(s,size=11,color='#193750'):
    global y
    s=str(s)
    while pdfmetrics.stringWidth(s,'Body',size)>512: s=s[:-4]+'…'
    pdf.setFillColor(color)
    pdf.setFont('Body',size)
    pdf.drawString(40,y,s)
    y-=size+10
def section(title):
    global y
    y=790
    line('ВКАЛЫВАЮТ РОБОТЫ     /     '+end.strftime('%d.%m.%Y'),11,'#167972')
    line(title,22)
def heading(s):
    global y
    y-=12
    line(s,14,'#167972')
def fmt(n):
    return f'{n:,.2f}'.replace(',',' ').replace('.',',') if n!=None else 'н/д'
def listing(rows,i,unit=' ₽'):
    if not rows: line('Нет строк для рейтинга. Проверьте лист «Источники».')
    for r in rows[:10]: line(f'{r[0]}    ·    {str(r[1])[:40]}    ·    {fmt(r[i])}{unit}')
section('Заказы и продажи')
line(source+'   •   суммы в рублях')
for p in ['WB','Ozon']:
    rows=[r for r in daily if r[0].startswith(p)]
    heading(p)
    for name,q,o,c,s,a,d in rows:
        line(f'{name}    /    заказы {q or "н/д"} шт. на {fmt(o)} ₽    /    продажи {fmt(c)} шт. на {fmt(s)} ₽',10)
        line(f'Реклама {fmt(a)} ₽    •    ДРР {fmt(d)} %',10)
    line('Итого заказы '+fmt(sum_known([r[2] for r in rows]))+' ₽     •     продажи '+fmt(sum_known([r[4] for r in rows]))+' ₽')
heading('Топ продаж за день')
listing(detail,3)
line('Продажи до возвратов. Заказы включают отмены. н/д — данные не получены.',9)
pdf.showPage()
section('Прибыль и реклама')
line(ts,10)
for name,rev,profit,margin,adv,drr,loss in weekly:
    heading(name)
    line(f'Выручка {fmt(rev)} ₽   •   прибыль {fmt(profit)} ₽   •   маржа {fmt(margin)} %')
    line(f'Реклама {fmt(adv)} ₽   •   ДРР {fmt(drr)} %   •   упущено {fmt(loss)} ₽')
heading('Снижение прибыли за 7 дней к предыдущим 7')
listing(falls,4)
pdf.showPage()
section('Планёрка за неделю')
line(period)
heading('Снижение продаж, рубли')
listing([r for r in trend if r[4]!=None and r[4]<0],4)
heading('Остатки меньше чем на неделю')
listing(risk,4,' дн.')
heading('Приоритеты')
line('1. Проверить доступность товаров с наименьшим запасом.')
line('2. Разобрать падение прибыли по вариантам карточек.')
line('3. Проверить расходы на рекламу при марже ниже 10%.')
pdf.showPage()
section('Контроль каталога')
heading('Снижение цен к предыдущему снимку')
if not any(r[-1]!=None for r in prices): line('Нет сопоставимых цен. Нужны два снимка.')
else: listing([r for r in prices if r[-1]!=None and r[-1]<0],-1,' %')
heading('Изменения габаритов')
changes=[r for r in dims if r[-1]=='Изменено']
for r in changes[:5]: line(f'{r[0]}   {r[1]}   {r[3]} → {r[4]} мм',10)
if not changes: line('Изменений не выявлено среди сопоставимых замеров.')
heading('Низкие оценки и вопросы')
for r in [r for r in quality if r[2]=='Вопросы' or (r[3] and r[3]<=3)][:6]:
    line(f'{r[0]}   {r[1]}   {r[2]}   {r[3] or ""}   {r[4] or ""}')
line('Подробности и пропуски данных — в книге «Аналитика».',10)
pdf.showPage()
section(['Финансы','Матрица ассортимента','Замороженные деньги','Точки роста','Потери прибыли','Конкуренты','Итоги недели'][today.weekday()])
line(period)
mode=today.weekday()
if mode==0:
    heading('Прибыль кабинетов за неделю до внешних расходов')
    for r in weekly: line(f'{r[0]}    •    {fmt(r[2])} ₽    •    маржа {fmt(r[3])} %')
elif mode==1:
    heading('Лидеры продаж по выручке за неделю')
    listing(desc([r for r in trend if r[3]!=None],3)[:6],3)
elif mode==2:
    heading('Остатки без заказов за неделю, шт.')
    listing(desc(idle,2)[:6],2,' шт.')
elif mode==3:
    heading('Рост продаж к прошлой неделе')
    listing(desc([r for r in trend if r[4]!=None and r[4]>0],4)[:6],4)
elif mode==4:
    heading('Снижение прибыли по карточкам')
    listing(falls[:6],4)
elif mode==5: line('Данные конкурентов недоступны. Ниже собственные показатели.')
else:
    heading('Итоги недели по кабинетам')
    for r in weekly: line(f'{r[0]}    •    выручка {fmt(r[1])} ₽    •    прибыль {fmt(r[2])} ₽')
heading('Упущенная выручка по данным Торгстарта')
listing(lost[:7],2)
heading('Карточки с маржой ниже 10%')
listing(sorted([r for r in cards if r[6]!=None and r[6]<10 and r[3]=='Подтверждена'],key=lambda r:r[6])[:7],6,' %')
pdf.save()
check(Path('Сводка.pdf').read_bytes().rstrip().endswith(b'%%EOF'))
print('Validated two workbooks and one PDF')

