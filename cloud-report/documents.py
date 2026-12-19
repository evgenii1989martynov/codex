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
    from openpyxl.worksheet.properties import PageSetupProperties
    from openpyxl.formatting.rule import DataBarRule
    book=Workbook()
    book.remove(book.active)
    for idx,(title,header,rows,source) in enumerate(sheets,1):
        sh=book.create_sheet(title)
        fields=header.split('|')
        accent='AC402B' if title in ('Топ-10','Риски запасов','Упущенные продажи') else '126C65'
        sh.sheet_properties.tabColor=accent
        sh.sheet_view.showGridLines=False
        sh.sheet_view.zoomScale=90
        sh.sheet_properties.pageSetUpPr=PageSetupProperties(fitToPage=True)
        sh.page_setup.orientation='landscape'
        sh.page_setup.fitToWidth=1
        sh.page_setup.fitToHeight=0
        sh.print_title_rows='1:3'
        for i,s in enumerate([f'  {idx:02}    /    {title}', '  '+source],1):
            sh.merge_cells(start_row=i,end_row=i,start_column=1,end_column=len(fields))
            c=sh.cell(i,1,s)
            c.fill=PatternFill('solid',fgColor='12263E' if i==1 else 'E7EFF4')
            c.font=Font(name='Calibri',size=17 if i==1 else 11,bold=i==1,color='FFFFFF' if i==1 else '334D62')
            c.alignment=Alignment(vertical='center',wrap_text=True)
            sh.row_dimensions[i].height=37 if i==1 else 31
        sh.append(fields)
        for i,col in enumerate(fields,1):
            w=22 if i==1 else 18
            if 'Артикул' in col: w=34
            if 'Статус' in col or 'мм' in col: w=27
            if title=='Источники': w=[23,35,65][i-1]
            if len(fields)<=4: w=max(24,w)
            sh.column_dimensions[get_column_letter(i)].width=w
            c=sh.cell(3,i)
            c.font=Font(name='Calibri',size=11,bold=True,color='FFFFFF')
            c.fill=PatternFill('solid',fgColor=accent)
            c.alignment=Alignment(vertical='center',wrap_text=True,indent=1)
        sh.row_dimensions[3].height=36
        for ri,row in enumerate(rows or [['Нет строк']],4):
            h=25
            for i,v in enumerate(row,1):
                col=fields[i-1]
                numeric=isinstance(v,(int,float,Decimal))
                c=sh.cell(ri,i,float(v) if isinstance(v,Decimal) else v if v!=None else 'н/д')
                if c.data_type=='f': c.data_type='s'
                bg='F1F6FA' if ri%2 else 'FFFFFF'
                fg='19304A' if v!=None else '62778B'
                bold=False
                if i==1 and str(v).startswith(('WB','Ozon')):
                    fg,bg=('6435A5','F1EBFF') if str(v).startswith('WB') else ('1853AF','E6F1FF')
                    bold=True
                if numeric:
                    dec='0.00' if '%' in col or '₽' in col or 'Дней' in col else '0'
                    c.number_format='#,##'+dec+(' " %"' if '%' in col else '')
                    if (v<0 and col in ('Прибыль ₽','Разница ₽','Изменение %')) or (col=='Маржа %' and v<10) or (col=='Дней запаса' and v<7) or (col=='Оценка' and v<=3):
                        fg,bg,bold='A13320','FFEAE3',True
                    elif (col=='Маржа %' and v>=10) or (col=='Изменение %' and v>0):
                        fg,bg,bold='066555','DEF5EC',True
                elif v in ('Изменено','Без ответа'): fg,bg,bold='A13320','FFEAE3',True
                if not numeric:
                    width=sh.column_dimensions[get_column_letter(i)].width
                    h=max(h,18*(1+int(len(str(v))/(width*.8)))+6)
                c.font=Font(name='Calibri',size=11,bold=bold,color=fg)
                c.fill=PatternFill('solid',fgColor=bg)
                c.alignment=Alignment(horizontal='right' if numeric else 'left',vertical='center',indent=1,wrap_text=not numeric,shrink_to_fit=numeric)
            sh.row_dimensions[ri].height=h
        sh.freeze_panes='B4' if title in ('День','Неделя','Источники') else 'C4'
        sh.auto_filter.ref='A3:'+get_column_letter(len(fields))+str(sh.max_row)
        if title=='Топ-10' and rows:
            sh.conditional_formatting.add('E4:E'+str(sh.max_row),DataBarRule(start_type='num',start_value=0,end_type='max',color='FFBBA3'))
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


def fontfile(bold):
    return subprocess.check_output(['fc-match','-f','%{file}','DejaVu Sans'+(':style=Bold' if bold else '')],text=True)
for face in ('Text','Bold'):
    pdfmetrics.registerFont(TTFont(face,fontfile(face=='Bold')))
W,H=520,780
pdf=Canvas('Сводка.pdf',pagesize=(W,H))
pdf.setTitle('Вкалывают роботы • '+end.strftime('%d.%m.%Y'))
navy='#14283F'
ink='#162C43'
muted='#53697D'
teal='#087568'
red='#B43B26'
ice='#F0F5F8'
white='#FFFFFF'
purple='#7539B6'
blue='#1B5DC5'
mint='#67ECD0'
def box(x,y,w,h,color,r=0):
    pdf.setFillColor(color)
    pdf.roundRect(x,H-y-h,w,h,r,fill=1,stroke=0)
def txt(x,y,s,size=11,color=ink,b=False,right=False,width=None):
    face='Bold' if b else 'Text'
    s=str(s).replace('\n',' ')
    if width:
        while size>8 and pdfmetrics.stringWidth(s,face,size)>width: size-=.25
        if pdfmetrics.stringWidth(s,face,size)>width:
            while s and pdfmetrics.stringWidth(s+'…',face,size)>width: s=s[:-1]
            s+='…'
    pdf.setFont(face,size)
    pdf.setFillColor(color)
    (pdf.drawRightString if right else pdf.drawString)(x,H-y,s)
def num(v,d=0):
    return 'н/д' if v is None else f'{v:,.{d}f}'.replace(',',' ').replace('.',',').replace('-','−')
def cash(v,d=0):
    return num(v,d)+(' ₽' if v!=None else '')
def pct(v):
    return num(v,1)+(' %' if v!=None else '')
def page(n,title,sub):
    box(0,0,W,H,white)
    box(0,0,W,108,navy)
    for i,h in enumerate([6,11,16]): box(26+i*6,33-h,4,h,mint,1)
    txt(53,32,'ВКАЛЫВАЮТ РОБОТЫ',10,mint,True)
    txt(494,32,today.strftime('%d.%m.%Y')+'    /    '+str(n).zfill(2)+'   из   05',10,white,False,True)
    txt(26,69,title,26,white,True,width=465)
    txt(27,92,sub,11,'#C9D8E5',width=465)
    box(26,742,468,1,'#D6E0E7')
    txt(26,762,'WB   /   OZON     •     УТРЕННИЙ ОТЧЁТ',9,muted,True)
    txt(494,762,'н/д — данные не получены',9,muted,right=True)
def head(y,s,tag=''):
    txt(26,y,s,15,ink,True,width=344)
    txt(494,y,tag,10,muted,False,True,width=117)
def note(y,s):
    txt(26,y,s,10,muted,width=468)
def brand(s): return purple if str(s).startswith('WB') else blue
def rowbase(i,y,h):
    if i%2==0: box(26,y,468,h,ice,4)
def listing(y,rows,i,unit='₽',count=10,step=25,color=teal,empty='Нет позиций для сравнения по доступным данным.'):
    rows=rows[:count]
    if not rows:
        txt(28,y+17,empty,10,muted,width=460)
        return
    scale=max([abs(r[i]) for r in rows if r[i]!=None]+[Decimal('0.00001')])
    for j,r in enumerate(rows):
        yy=y+j*step
        rowbase(j,yy,step)
        base=yy+step/2+4
        txt(33,base,f'{j+1:02}',9,muted,True)
        txt(57,base,r[0],10,brand(r[0]),True,width=103)
        txt(168,base,r[1],11,ink,width=158)
        v=r[i]
        if unit=='дн.':
            txt(385,base,num(r[2])+' шт.',10,muted,False,True,55)
        elif v!=None:
            box(333,base-7,54,5,'#DBE4EB',2)
            bar=54*float(abs(v))/float(scale)
            if bar>0: box(333,base-7,max(2,bar),5,color,1)
        txt(486,base,(num(v,1 if unit in ('%','дн.') else 0)+' '+unit) if v!=None else 'н/д',11,color,True,True,94)
def sums(rs,i):
    return sum_known([r[i] for r in rs])
page(1,'Продажи за '+end.strftime('%d.%m.%Y'),'Данные WB и Ozon за день  •  Продажи до вычета возвратов')
for x,p,c,bg in [(26,'WB',purple,'#F3EDFE'),(266,'Ozon',blue,'#EAF3FF')]:
    rows=[r for r in daily if r[0].startswith(p)]
    box(x,126,228,144,bg,10)
    txt(x+14,150,'Wildberries' if p=='WB' else p,13,c,True)
    txt(x+214,150,num(sums(rows,3))+' шт.',11,c,True,True)
    txt(x+14,183,cash(sums(rows,4),2),23,ink,True,width=201)
    for j,(label,value) in enumerate([('Заказы',cash(sums(rows,2),2)),('Заказано',num(sums(rows,1))+' шт.'),('Реклама',cash(sums(rows,5),2))]):
        txt(x+14,206+j*22,label,11,muted)
        txt(x+214,206+j*22,value,11,ink,True,True,122)
head(300,'По кабинетам','за день')
def grid(y,headers,rows,formats,warning=None,step=29):
    cols=[257,346,427,486]
    txt(34,y,'Кабинет',10,muted,True)
    for x,s in zip(cols,headers): txt(x,y,s,10,muted,True,True)
    for j,r in enumerate(rows):
        yy=y+9+j*step
        rowbase(j,yy,step)
        txt(34,yy+step/2+4,r[0],11,brand(r[0]),True,width=116)
        for k,(x,v,form,w) in enumerate(zip(cols,r[1:],formats,[100,85,77,55])):
            flag=warning and warning(k,v)
            txt(x,yy+step/2+4,form(v),11,red if flag else ink,k==1 or flag,True,w)
grid(324,['Заказы, ₽','Продажи, ₽','Реклама, ₽','ДРР'],[[r[0],r[2],r[4],r[5],r[6]] for r in daily],[num,num,num,pct])
head(479,'Топ-10 по продажам','за день')
listing(491,detail,3,step=22)
note(732,'Заказы включают отмены. Точные суммы по кабинетам приведены в Excel.')
pdf.showPage()
page(2,'Прибыль и реклама',period+'   •   Торгстарт   /   до внешних расходов')
head(142,'Экономика недели','за 7 дней')
grid(166,['Выручка, ₽','Прибыль, ₽','Маржа','ДРР'],[r[:4]+[r[5]] for r in weekly],[num,num,pct,pct],lambda k,v:v!=None and ((k==2 and v<10) or (k==1 and v<0)))
head(320,'Расходы и упущенная выручка')
for i,r in enumerate(weekly):
    y=334+i*24
    rowbase(i,y,24)
    txt(34,y+16,r[0],10,brand(r[0]),True)
    txt(300,y+16,'Реклама  '+cash(r[4]),10,ink,False,True,145)
    txt(485,y+16,'Упущено  '+cash(r[6]),10,ink,False,True,175)
head(463,'Снижение прибыли','по карточкам')
note(484,f'Сравнение с периодом {prev:%d.%m.%Y} – {week-timedelta(days=1):%d.%m.%Y}. Показана сумма снижения.')
listing(495,falls,4,step=21,color=red)
note(727,'В рейтинге только подтверждённые связки. Красным выделена маржа ниже 10%.')
pdf.showPage()
page(3,'Продажи и запасы',period+'   •   Сравнение с предыдущими 7 днями')
head(140,'Снижение продаж','изменение, ₽')
listing(154,[r for r in trend if r[4]!=None and r[4]<0],4,step=22,color=red)
head(407,'Запаса меньше чем на неделю','заказы  /  запас')
listing(421,risk,4,'дн.',step=22,color=red)
box(26,656,468,75,'#E5F6F1',7)
for i,s in enumerate(['Проверить наличие товаров с самым коротким запасом.','Разобрать падение прибыли по вариантам карточек.','Проверить рекламу карточек с маржой ниже 10%.']):
    txt(38,676+i*21,str(i+1).zfill(2),10,teal,True)
    txt(67,676+i*21,s,11,ink)
pdf.showPage()
page(4,'Цены и качество','Проверка каталога на '+today.strftime('%d.%m.%Y')+'   •   Обратная связь за '+end.strftime('%d.%m.%Y'))
head(143,'Снижение цен','изменение, %')
listing(157,sorted([r for r in prices if r[-1]!=None and r[-1]<0],key=lambda r:r[-1]),-1,'%',step=22,color=red,empty='Нет сопоставимых цен.' if not any(r[-1]!=None for r in prices) else 'Снижений среди сопоставимых цен нет.')
head(409,'Изменения габаритов','мм')
def lines(y,rs,empty):
    if not rs: note(y+18,empty)
    for i,(name,article,value) in enumerate(rs):
        yy=y+i*22
        rowbase(i,yy,22)
        txt(33,yy+15,name,10,brand(name),True,width=106)
        txt(144,yy+15,article,10,ink,width=141)
        txt(486,yy+15,value,10,ink,False,True,192)
lines(421,[(r[0],r[1],f'{r[3]} → {r[4]}') for r in dims if r[-1]=='Изменено'][:5],'Изменений среди сопоставимых замеров не выявлено.' if any(r[-1]=='Без изменений' for r in dims) else 'Нет сопоставимых замеров.')
head(563,'Вопросы и низкие оценки')
lines(577,[(r[0],r[1],('Вопрос' if r[2]=='Вопросы' else 'Оценка '+str(r[3]))+'   '+(r[4] or '')) for r in quality if r[2]=='Вопросы' or (r[3] and r[3]<=3)][:6],'В доступных данных нет вопросов или низких оценок.')
note(731,'Доступность данных по кабинетам указана на листе «Источники» в книге «Аналитика».')
pdf.showPage()
mode=today.weekday()
page(5,['Финансы','Матрица ассортимента','Замороженные деньги','Точки роста','Потери прибыли','Конкуренты','Итоги недели'][mode],period+'   •   Раздел дня')
if mode in (0,6):
    head(143,'Итоги по кабинетам')
    grid(165,['Выручка, ₽','Прибыль, ₽','Маржа','ДРР'],[r[:4]+[r[5]] for r in weekly],[num,num,pct,pct])
elif mode==5:
    box(26,130,468,122,ice,9)
    txt(41,159,'Нет подтверждённых данных конкурентов',14,ink,True)
    txt(41,186,'Для сравнения нужны предложения с теми же размерами',11,ink)
    txt(41,205,'и комплектацией. Ниже приведены свои показатели.',11,ink)
    txt(41,232,'Источник  /  Торгстарт, до внешних расходов',10,muted)
else:
    title,rs,i,u={1:('Лидеры продаж',desc([r for r in trend if r[3]!=None],3),3,'₽'),2:('Остатки без заказов',desc(idle,2),2,'шт.'),3:('Рост продаж',desc([r for r in trend if r[4]!=None and r[4]>0],4),4,'₽'),4:('Снижение прибыли',falls,4,'₽')}[mode]
    head(141,title)
    listing(153,rs,i,u,6,22,red if mode==4 else teal)
head(318,'Упущенная выручка','оценка, ₽')
listing(331,lost,2,count=7,step=23)
head(530,'Маржа ниже 10%','по карточкам')
listing(544,sorted([r for r in cards if r[6]!=None and r[6]<10 and r[3]=='Подтверждена'],key=lambda r:r[6]),6,'%',7,23,red)
note(729,'Подробные суммы и состав карточек приведены в таблицах Excel.')
pdf.save()
check(Path('Сводка.pdf').read_bytes().rstrip().endswith(b'%%EOF'))
print('Validated two workbooks and one PDF')



