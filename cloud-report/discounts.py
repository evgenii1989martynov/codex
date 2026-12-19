from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from csv import DictReader
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
import os
from pathlib import Path
from statistics import mean
import subprocess
from time import sleep
from urllib.parse import urlparse
from urllib.request import urlopen

from reportlab.pdfgen.canvas import Canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.colors import HexColor

from sales import check, request

accounts=[('STARTSEVA','ИП Старцева'),('MARTYNOV','ИП Мартынов')]
today=datetime.now(timezone(timedelta(hours=3))).date()
end=today-timedelta(days=1)
week=end-timedelta(days=6)
prev=week-timedelta(days=7)
measures=('bank_coinvestment','pick_up_point_coinvestment','bonus')

def wb_sales(account):
    rows=request(
        f'https://statistics-api.wildberries.ru/api/v1/supplier/sales?dateFrom={prev}T00:00:00',
        {'Authorization':os.environ[f'WB_{account}_TOKEN']},
    )
    check(isinstance(rows,list) and len(rows)<80000)
    sales={}
    for row in rows:
        day=row['date'][:10]
        if row['saleID'].startswith('S') and str(prev)<=day<=str(end):
            sales[row['saleID']]=(day,row.get('supplierArticle') or 'Артикул не получен',row.get('spp'))
    return list(sales.values())

def oz_realization(account):
    headers={
        'Client-Id':os.environ[f'OZON_{account}_CLIENT_ID'],
        'Api-Key':os.environ[f'OZON_{account}_TOKEN'],
        'Content-Type':'application/json',
    }
    def oz(path,params):
        return request('https://api-seller.ozon.ru'+path,headers,params)

    def report_date(value):
        return date(*(int(part) for part in value.split('-')))

    reports={}
    for shift in (0,30):
        upper=today-timedelta(days=shift)
        lower=upper-timedelta(days=30)
        for report in oz('/v1/report/finance/realization/list',{'from':str(lower),'to':str(upper)})['reports']:
            reports[report['number']]=report
        if reports: break
    if not reports:
        raise ValueError('No realization reports')
    latest=max(reports.values(),key=lambda r:(report_date(r['to']),-report_date(r['from']).toordinal()))
    result=oz('/v1/report/finance/realization/number/posting/create',{'number':latest['number']})
    code=result.get('result',result)['code']
    for _ in range(30):
        info=oz('/v1/report/info',{'code':code})['result']
        url=info.get('file')
        if url: break
        if info.get('status') in ('failed','error'):
            raise ValueError('Realization export failed')
        sleep(5)
    else:
        raise TimeoutError('Realization export not ready')
    parts=urlparse(url)
    check(parts.scheme=='https' and parts.hostname and not parts.username)
    with urlopen(url,timeout=45) as response:
        payload=response.read(26000000)
    check(len(payload)<26000000)
    reader=DictReader(StringIO(payload.decode('utf-8-sig')))
    required=['item_offer_id','row_number']+[prefix+'_commission_'+m for m in measures for prefix in ('delivery','return')]
    check(set(required)<=set(reader.fieldnames or []))
    totals={m:[Decimal(0),Decimal(0)] for m in measures}
    articles=defaultdict(lambda:[Decimal(0),Decimal(0)])
    seen=set()
    for row in reader:
        key=row['row_number']
        check(key and key not in seen)
        seen.add(key)
        article=(row['item_offer_id'] or '').strip() or 'Артикул не получен'
        for metric in measures:
            incoming=Decimal(row['delivery_commission_'+metric])
            returned=Decimal(row['return_commission_'+metric])
            totals[metric][0]+=incoming
            totals[metric][1]+=returned
            if metric in ('bank_coinvestment','bonus'):
                articles[article][metric=='bonus']+=incoming-returned
    check(seen)
    return (report_date(latest['from']),report_date(latest['to'])),totals,articles

def collect(source,account):
    try:
        result=(wb_sales if source=='WB' else oz_realization)(account)
        print(source,account,'source verified',flush=True)
        return result
    except Exception as error:
        print(source,account,'unavailable',type(error).__name__,getattr(error,'code',''),flush=True)
        return None

with ThreadPoolExecutor(max_workers=4) as executor:
    jobs={(source,account):executor.submit(collect,source,account) for source in ('WB','Ozon') for account,_ in accounts}
    data={key:future.result() for key,future in jobs.items()}
if all(value is None for value in data.values()):
    raise RuntimeError('No discount or co-investment data for any account')

path=Path('СПП WB и соинвест Ozon.pdf')
for face,family in [('Regular','DejaVu Sans'),('Bold','DejaVu Sans:style=Bold')]:
    font=subprocess.check_output(['fc-match','-f','%{file}',family],text=True)
    pdfmetrics.registerFont(TTFont(face,font))
W,H=560,790
pdf=Canvas(str(path),pagesize=(W,H))
pdf.setTitle('СПП WB и соинвест Ozon')
navy='#14283F'
ink='#19324A'
muted='#465D73'
teal='#087568'
mint='#67ECD0'
purple='#6B39A2'
blue='#1B59B0'
red='#B43B26'
ice='#F0F5F8'

def box(x,y,w,h,color,r=0):
    pdf.setFillColor(HexColor(color))
    pdf.roundRect(x,H-y-h,w,h,r,fill=1,stroke=0)
def txt(x,y,s,size=11,color=ink,bold=False,right=False,max_width=None):
    s=str(s)
    face='Bold' if bold else 'Regular'
    if max_width:
        while pdfmetrics.stringWidth(s,face,size)>max_width and size>8: size-=0.5
        if pdfmetrics.stringWidth(s,face,size)>max_width:
            while s and pdfmetrics.stringWidth(s+'…',face,size)>max_width:s=s[:-1]
            s+='…'
    pdf.setFillColor(HexColor(color))
    pdf.setFont(face,size)
    (pdf.drawRightString if right else pdf.drawString)(x,H-y,s)
def head(i,title,subtitle,source):
    box(0,0,W,105,navy)
    txt(30,31,'ВКАЛЫВАЮТ РОБОТЫ  /  '+today.strftime('%d.%m.%Y'),10,mint,True)
    txt(530,31,str(i).zfill(2)+' / 02',10,'#FFFFFF',right=True)
    txt(30,69,title,26,'#FFFFFF',True)
    txt(30,91,subtitle,11,'#C9D8E5')
    box(30,744,500,1,'#C8D7E2')
    txt(30,766,source,9,muted)
def note(y,s):
    txt(30,y,s,10,muted,max_width=500)
def num(x,digits=1):
    return 'н/д' if x is None else f'{x:,.{digits}f}'.replace(',',' ').replace('.',',').replace('-','−')
def value(x,unit,digits=1):
    return num(x,digits)+((' '+unit) if x is not None else '')
def signed(x,unit,digits=1):
    return ('+' if x is not None and x>0 else '')+value(x,unit,digits)
def table(y,cols,rows,step=25):
    box(30,y,500,27,navy,4)
    for (x,w,title,right) in cols:
        txt(x,y+18,title,10,'#FFFFFF',True,right,w)
    for i,rs in enumerate(rows):
        yy=y+28+i*step
        if i%2==0: box(30,yy,500,step,ice,3)
        for j,((x,w,_,right),s) in enumerate(zip(cols,rs)):
            color=red if str(s).startswith('−') else teal if str(s).startswith('+') else ink
            txt(x,yy+step/2+4,s,11,color,j==0 or j==len(rs)-1,right,w)
def card(x,y,color,bg,name,large,small,small2):
    box(x,y,243,108,bg,8)
    txt(x+13,y+24,name,12,color,True)
    txt(x+13,y+54,large,23,ink,True,max_width=217)
    txt(x+13,y+78,small,11,ink,max_width=217)
    txt(x+13,y+96,small2,10,muted,max_width=217)
groups=[]
moves=[]
for account,name in accounts:
    rows=data['WB',account]
    periods=[[],[]]
    per_article=defaultdict(lambda:[[],[]])
    for day,article,spp in rows or []:
        if spp is None: continue
        index=int(day>=str(week))
        periods[index].append(spp)
        if article!='Артикул не получен':
            per_article[article][index].append(spp)
    a,b=[mean(p) if p else None for p in periods]
    groups.append((name,a,b,len(periods[0]) if rows is not None else None,len(periods[1]) if rows is not None else None))
    for article,(left,right) in per_article.items():
        if min(len(left),len(right))<10:continue
        x,y=mean(left),mean(right)
        if round(y-x,1):
            moves.append((name,article,x,y,y-x,len(right)))
head(1,'СПП Wildberries',f'Продажи за {week:%d.%m}–{end:%d.%m.%Y} к {prev:%d.%m}–{week-timedelta(days=1):%d.%m.%Y}','Источник  /  API статистики WB, поле spp')
for i,(name,a,b,n1,n2) in enumerate(groups):
    card(30+i*257,126,purple,'#F3EDFE',name,value(b,'%'),
         f'Было {value(a,"%")}   /   {signed(b-a if a is not None and b is not None else None,"п. п.")}',f'Продажи в расчёте   {num(n1,0)} → {num(n2,0)} шт.')
cols=[(38,95,'Кабинет',False),(137,125,'Артикул',False),(321,54,'Было, %',True),(387,57,'Стало, %',True),(461,64,'Разница',True),(522,57,'Шт. за 7 дн.',True)]
for title,y,rank in [('Где СПП выросла',269,sorted([r for r in moves if r[4]>0],key=lambda r:-r[4])),('Где СПП снизилась',480,sorted([r for r in moves if r[4]<0],key=lambda r:r[4]))]:
    txt(30,y,title,16,ink,True)
    table(y+15,cols,[[n,a,num(x),num(z),signed(d,'п. п.'),num(c,0)] for n,a,x,z,d,c in rank[:5]])
    if not rank:note(y+65,'Нет сопоставимых изменений по этому направлению.')
note(679,'СПП усреднена по проданным штукам. Возвраты исключены.')
note(699,'В рейтинге артикулы с 10 и более продажами в каждом из двух периодов.')
note(719,'Изменения рассчитаны до округления. «п. п.» означает процентные пункты.')
pdf.showPage()
oz_titles=('Соинвест банка, ₽','Соинвест ПВЗ, ₽','Баллы за скидки')
oz=[(name,data['Ozon',account]) for account,name in accounts]
def net(totals,key):
    credited,returned=totals[key]
    return credited-returned
def dated(period):
    return f'{period[0]:%d.%m}–{period[1]:%d.%m.%Y}'

head(2,'Соинвест Ozon','Последний доступный позаказный отчёт каждого кабинета','Источник  /  Seller API Ozon, позаказный отчёт о реализации')
for i,(name,record) in enumerate(oz):
    period,totals,_=record if record is not None else (None,None,None)
    bank=value(net(totals,'bank_coinvestment'),'₽',2) if totals is not None else 'н/д'
    points=num(net(totals,'bonus'),2) if totals is not None else 'н/д'
    card(30+i*257,126,blue,'#EAF3FF',name,bank,
         'Соинвест банка после возвратов' if record else 'Позаказный отчёт недоступен',
         dated(period)+'   /   '+points+' бал.' if period else 'Проверьте отчёты о реализации в кабинете')
txt(30,266,'Начисления и возвраты по кабинетам',16,ink,True)
entries=[]
items=[]
for name,record in oz:
    if record is not None:
        _,totals,articles=record
        items.extend((name,a,*vals) for a,vals in articles.items() if a!='Артикул не получен')
    else:
        totals={}
    for metric,label in zip(measures,oz_titles):
        credited,returned=totals.get(metric,(None,None))
        entries.append([name,label,num(credited,2),num(returned,2),num(credited-returned if credited is not None else None,2)])
table(282,[(38,93,'Кабинет',False),(135,134,'Показатель',False),(351,83,'По продажам',True),(433,75,'Возвраты',True),(522,81,'После возвратов',True)],entries,24)
txt(30,484,'Лидеры по соинвесту банка в каждом кабинете',16,ink,True)
leaders=[]
for name,_ in oz:
    leaders.extend(sorted([r for r in items if r[0]==name and r[2]>0],key=lambda r:-r[2])[:3])
table(500,[(38,108,'Кабинет',False),(158,139,'Артикул',False),(407,108,'Соинвест, ₽',True),(522,106,'Баллы за скидки',True)],
      [[n,a,num(b,2),num(p,2)] for n,a,b,p in leaders],23)
if not leaders: note(560,'Нет доступных строк с положительным соинвестом банка.')
note(686,'Соинвест банка и ПВЗ показан в рублях. Баллы за скидки идут отдельной строкой.')
note(706,'«После возвратов» = сумма по продажам минус сумма из блока возвратов.')
note(726,'Периоды Ozon обновляются после появления отчётов в кабинете.')
pdf.save()
payload=path.read_bytes()
check(payload.startswith(b'%PDF-') and payload.rstrip().endswith(b'%%EOF'))
print('Validated two-page discount and co-investment PDF')
