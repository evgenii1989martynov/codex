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
        dict(connectionIds=[int(matches[0]['connection'])],dateFrom=str(a),dateTo=str(b),groupBy=group,metrics=metrics+(['Logistics','SalesCount'] if a in (week,prev) else [])))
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
                item=items.get(str(r['product_id']))
                if item and r['price'].get('min_price')!=None:
                    item['MinPrice']=float(r['price']['min_price'])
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

def supply_report():
    from math import ceil
    from sales import request as marketplace_request
    def stock_api(method,body):
        return marketplace_request('https://api-seller.ozon.ru/'+method,headers,body)
    from collections import Counter
    orders,stock,incoming=Counter(),Counter(),Counter()
    first=today-timedelta(days=28)
    if wb:
        h=dict(headers,**{'Content-Type':'application/json'})
        rows=marketplace_request('https://statistics-api.wildberries.ru/api/v1/supplier/orders?dateFrom='+str(first),h)
        check(0<len(rows)<80000)
        for r in rows:
            if str(first)<=r['date'][:10]<=str(end) and not r['isCancel'] and 'продав' not in r['warehouseType'].lower():
                orders[r['supplierArticle']]+=1
        rows=request('https://seller-analytics-api.wildberries.ru/api/analytics/v1/stocks-report/wb-warehouses',h,{'limit':250000,'offset':0})['data']['items']
        check(0<len(rows)<250000)
        for r in rows:
            art=items.get(str(r['nmId']),{}).get('Sku')
            if art: stock[art]+=r['quantity']
        known={x.get('Sku') for x in items.values()}
        url='https://supplies-api.wildberries.ru/api/v1/supplies'
        batches=request(url+'?limit=1000&offset=0',h,{'statusIDs':[3,4]})
        check(len(batches)<1000)
        for x in batches:
            if not x.get('supplyID') or (x.get('supplyDate') or x['createDate'])[:10]<str(first): continue
            goods=request(url+'/'+str(x['supplyID'])+'/goods?limit=1000&offset=0',h)
            check(len(goods)<1000)
            for r in goods: incoming[r['vendorCode']]+=max(0,r['quantity']-(r.get('readyForSaleQuantity') or 0))
    else:
        goods=stock_api('v3/product/list',{'filter':{'visibility':'ALL'},'limit':1000})['result']
        check(len(goods['items'])==goods['total'])
        skus=sorted(set(r['sku'] for r in goods['items'] if r.get('sku')))
        check(skus)
        known=set()
        for i in range(0,len(skus),100):
            if i: sleep(12)
            rows=stock_api('v1/analytics/stocks',{'skus':skus[i:i+100]})['items']
            for r in rows:
                a=r['offer_id']
                known.add(a)
                stock[a]+=r['available_stock_count']
                incoming[a]+=r['transit_stock_count']
        check(known)
        for method in ('v3/posting/fbo/list','v4/posting/fbs/list'):
            body={'sort_dir':'ASC','filter':{'since':str(first-timedelta(days=1))+'T21:00:00.000Z','to':str(end)+'T20:59:59.999Z'},'limit':100}
            for _ in range(400):
                page=marketplace_request('https://api-seller.ozon.ru/'+method,headers,body)
                for r in page['postings']:
                    if 'cancel' not in r['status'].lower():
                        for x in r['products']: orders[x['offer_id']]+=x['quantity']
                if not page['has_next']: break
                check(page['cursor'] and body.get('cursor')!=page['cursor'])
                body['cursor']=page['cursor']
                sleep(.55)
            else: raise ValueError('Posting pagination')
    check(orders and known)
    rows=[]
    for a,n in orders.items():
        if not a or a not in known or n<=0: continue
        days=28*stock[a]/n
        need=ceil(n*30/28-stock[a]-incoming[a])
        if days<7 and need>0: rows.append([label,a,stock[a],days,incoming[a],need])
    return rows

supply_rows=[]
supply_ok=set()
month_start=today-timedelta(days=30)
prior_start=today-timedelta(days=60)
month_cards=[]
month_articles=[]
month_ok=set()
details_qty={}
buyouts={}
minprices=[]
def collect_month(new,old):
    for key,rows in new.items():
        past_rows=old.get(key,[])
        if not key[0] or not past_rows: continue
        def compare(before,after):
            a=total(before,'NetProfit')
            b=total(after,'NetProfit')
            if a is None or b is None: return
            def change(metric):
                x,y=total(before,metric),total(after,metric)
                if x is None or y is None: return
                return abs(y)-abs(x) if metric=='Adv' else y-x
            return [a,b,a-b,(b-a)*100/abs(a) if a else None,change('GrossRevenue'),change('Adv'),change('OrdersCount')]
        summary=compare([v for _,v in past_rows],[v for _,v in rows])
        if not summary: continue
        main=rows[0][0]
        if summary[2]>0: month_cards.append([label,main,*summary])
        def by_art(data):
            result=defaultdict(list)
            for art,v in data:
                if art!=missing: result[art].append(v)
            return result
        prev_art=by_art(past_rows)
        for art,vs in by_art(rows).items():
            if art not in prev_art: continue
            delta=compare(prev_art[art],vs)
            if delta and delta[2]>0: month_articles.append([label,art,*delta,main])

def wb_order_issues(kind):
    from sales import request as marketplace_request

    endpoint='sales' if kind=='returns' else 'orders'
    rows=marketplace_request(
        f'https://statistics-api.wildberries.ru/api/v1/supplier/{endpoint}?dateFrom={prev}T00:00:00',
        headers,
    )
    check(isinstance(rows,list) and len(rows)<80000)
    periods=[defaultdict(lambda:[0,Decimal(0)]),defaultdict(lambda:[0,Decimal(0)])]
    seen=set()
    for row in rows:
        if kind=='returns':
            key=row['saleID']
            if not key.startswith('R'): continue
            stamp=row['date']
        else:
            if not row['isCancel']: continue
            key=row['srid']
            stamp=row['cancelDate']
        check(key and stamp)
        day=date.fromisoformat(stamp[:10])
        if key in seen or not prev<=day<=end: continue
        seen.add(key)
        article=(row.get('supplierArticle') or '').strip() or missing
        cell=periods[int(day>=week)][article]
        cell[0]+=1
        cell[1]+=abs(Decimal(row['priceWithDisc']))
    return periods

def oz_order_issues(a,b):
    # The analytics endpoint is rate limited across seller requests.
    from sales import request as marketplace_request

    by_sku={}
    offset=0
    for _ in range(50):
        page=marketplace_request('https://api-seller.ozon.ru/v1/analytics/data',headers,{
            'date_from':str(a),'date_to':str(b),'metrics':['returns','cancellations'],
            'dimension':['sku'],'limit':1000,'offset':offset,
        })['result']
        batch=page['data']
        for row in batch:
            sku=str(row['dimensions'][0]['id'])
            check(sku not in by_sku and len(row['metrics'])==2)
            by_sku[sku]=row['metrics']
        if len(batch)<1000: break
        offset+=len(batch)
    else:
        raise ValueError('Analytics pagination')
    unresolved=[sku for sku,v in by_sku.items() if any(v) and sku not in sku_map]
    for i in range(0,len(unresolved),500):
        rows=oz('v3/product/info/list',{'sku':unresolved[i:i+500]})['items']
        for row in rows:
            for source in [row]+(row.get('sources') or []):
                if source.get('sku') and row.get('offer_id'):
                    sku_map[str(source['sku'])]=row['offer_id']
    result=[defaultdict(lambda:[0,None]),defaultdict(lambda:[0,None])]
    for sku,counts in by_sku.items():
        article=sku_map.get(sku) or missing
        for index,count in enumerate(counts):
            check(count is not None and count>=0)
            result[index][article][0]+=count
    return result

def logistics_totals(rows):
    amounts=[v.get('Logistics') for _,v in rows]
    units=sum_known([v.get('SalesCount') for _,v in rows])
    expense=sum_known([-v for v in amounts]) if rows and all(v is not None for v in amounts) else None
    return [expense,expense/units if expense is not None and units and units>0 else None]

order_issues={}
logistics_accounts=[]
logistics_cards=[]
logistics_variants=[]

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
        ma,mb=p.get('MinPrice'),item.get('MinPrice')
        if ma and mb!=None and mb<ma: minprices.append([label,art,ma,mb,100*(mb-ma)/ma])
        a,b=p.get('Price'),price.get(k)
        prices.append([label,art,previous.get('Date'),a,b,100*(b-a)/a if a and b!=None else None])
        x,y=p.get('Dimensions'),item.get('Dimensions')
        dims.append([label,art,previous.get('Date'),x,y,'Нет замера' if not x or not y else 'Изменено' if x!=y else 'Без изменений'])
    for kind,title in [('feedbacks' if wb else 'reviews','Отзывы'),('questions','Вопросы')]:
        safe(title,lambda:feedback(kind))
        sleep(0.7)
    fetch=collect(platform,account,end)
    day=values(fetch(end,end,'all',[])[0])
    buyouts[label]=[day.get(x) for x in DELIVERED]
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
        details_qty[label,art]=(before.get(k,(None,{}))[1].get('SalesCount'),now.get(k,(None,{}))[1].get('SalesCount'))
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
    if wb:
        for index,kind,title in [(0,'returns','Возвраты'),(1,'cancellations','Отмены')]:
            periods=safe(title+' за 14 дней',lambda:wb_order_issues(kind))
            if periods is not None: order_issues[label,index]=periods
    else:
        previous_issues=safe('Возвраты и отмены за прошлые 7 дней',lambda:oz_order_issues(prev,week-timedelta(days=1)))
        current_issues=safe('Возвраты и отмены за последние 7 дней',lambda:oz_order_issues(week,end))
        for index in range(2):
            order_issues[label,index]=[p[index] if p is not None else None for p in (previous_issues,current_issues)]

    previous_logistics=logistics_totals([r for rows in before.values() for r in rows]) if before else [None,None]
    current_logistics=logistics_totals([r for rows in now.values() for r in rows]) if now else [None,None]
    logistics_accounts.append([label,previous_logistics,current_logistics])
    for key,rows in now.items():
        if not key[0] or key not in before: continue
        a=logistics_totals(before[key])[1]
        b=logistics_totals(rows)[1]
        if a is None or b is None or b<=a: continue
        margin=stats(aggregate([v for _,v in rows]))[2]
        article=next((art for art,_ in rows if art!=missing),missing)
        logistics_cards.append([label,article,a,b,b-a,margin])
        for variant in sorted({art for art,_ in rows if art!=missing}):
            x=logistics_totals([r for r in before[key] if r[0]==variant])[1]
            y=logistics_totals([r for r in rows if r[0]==variant])[1]
            if x is not None and y is not None and y>x:
                logistics_variants.append([label,variant,x,y,y-x,article])
    recent=safe('Прибыль за 30 дней',lambda:grouped(month_start,end),{})
    earlier=safe('Прибыль за предыдущие 30 дней',lambda:grouped(prior_start,month_start-timedelta(days=1)),{})
    if recent and earlier:
        collect_month(recent,earlier)
        if any(k[0] and k in earlier for k in recent): month_ok.add(label)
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
    supply=safe('Остатки и поставки',supply_report)
    if supply is not None:
        supply_ok.add(label)
        supply_rows.extend(supply)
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
report_count=14

def page(n,title,sub):
    pdf.bookmarkPage('page'+str(n))
    pdf.addOutlineEntry(title,'page'+str(n))
    box(0,0,W,H,white)
    box(0,0,W,108,navy)
    for i,h in enumerate([6,11,16]): box(26+i*6,33-h,4,h,mint,1)
    txt(53,32,'ВКАЛЫВАЮТ РОБОТЫ',10,mint,True)
    txt(494,32,today.strftime('%d.%m.%Y')+'    /    '+str(n).zfill(2)+'   из   '+str(report_count+6),10,white,False,True)
    txt(26,69,title,26,white,True,width=465)
    txt(27,92,sub,11,'#C9D8E5',width=465)
    box(26,742,468,1,'#D6E0E7')
    if n!=6:
        txt(26,762,'К содержанию   /   '+str(report_count)+' отчётов',10,teal,True)
        pdf.linkRect('', 'page6',(20,5,220,36),thickness=0)
    else: txt(26,762,'WB   /   OZON',10,muted,True)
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
titles=['Заказы и продажи','Топ-10 продаж','Снижение продаж','Реклама','Сторож рекламы','Сторож прибыли','Сторож остатков','Сторож цен','Габариты упаковки','Сторож качества','Утренняя планёрка','Потери прибыли за 30 дней','Возвраты и отмены','Изменение логистики']
daily_date=end.strftime('%d.%m.%Y')
month_period=f'{month_start:%d.%m}–{end:%d.%m.%Y} к {prior_start:%d.%m}–{month_start-timedelta(days=1):%d.%m.%Y}'
platforms=['WB','Ozon']
names=[r[0] for r in daily]
def subset(rows,name): return [r for r in rows if r[0]==name or r[0].startswith(name+' ')]
def ratio(a,b): return 100*a/b if a!=None and b else None
def start(n,subtitle):
    pdf.showPage()
    page(6+n,titles[n-1],f'Отчёт {n:02} / 14    •    '+subtitle)
def panel(y,a,b,c=''):
    box(26,y,468,75 if c else 56,'#E7F5F2',7)
    txt(39,y+22,a,13,teal,True,width=440)
    txt(39,y+43,b,11,ink,width=440)
    if c: txt(39,y+62,c,11,ink,width=440)
def table(y,columns,rows,h=30,empty='Нет сопоставимых данных.'):
    box(26,y,468,26,navy,4)
    for x,w,label_col,right in columns:
        txt(x,y+17,label_col,9,white,True,right,w)
    if not rows: note(y+48,empty)
    for j,row in enumerate(rows):
        yy=y+27+j*h
        rowbase(j,yy,h)
        for k,((x,w,_,right),s) in enumerate(zip(columns,row)):
            c=brand(s) if k==0 and str(s).startswith(('WB','Ozon')) else red if str(s).startswith('−') else ink
            txt(x,yy+h/2+4,s,10.5,c,k==0 or k==len(row)-1,right,w)
def rowtext(y,j,a,b,tag='',height=47):
    yy=y+j*height
    rowbase(j,yy,height)
    txt(34,yy+17,a,11,ink,True,width=312 if tag else 450)
    if tag: txt(485,yy+17,tag,11,red if tag.startswith('−') else teal,True,True,130)
    txt(34,yy+34,b,10,muted,width=450)
def pair_name(r): return r[0]+'   /   '+str(r[1])
def delta(a,b):
    if a==None or b==None: return 'н/д'
    return num(a)+' → '+num(b)
def signed(v):
    return ('+' if v!=None and v>0 else '')+cash(v)
def counts(rs,name,kind):
    if any(g[0]==name and g[1]==kind for g in gaps): return None
    return len(rs)
def foot(s): note(727,s)
def top_for(rs,p): return next(iter(subset(rs,p)),None)
def ranked(rows):
    return sorted(rows,key=lambda r:(-r[4],r[0],str(r[1])))
pdf.showPage()
page(6,'Содержание','Выберите раздел для перехода к отчёту')
for j,t in enumerate(['Продажи за день','Прибыль и реклама','Продажи и запасы','Цены и качество','Раздел дня']+titles):
    page_num=j+1 if j<5 else j+2
    yy=123+j*30+(15 if j>=5 else 0)
    if j==5: box(26,yy-9,468,1,'#C6D9E5')
    rowbase(j,yy,29)
    txt(36,yy+21,'•' if j<5 else f'{j-4:02}',11,teal,True)
    txt(70,yy+21,t,12,ink,True)
    txt(482,yy+21,str(page_num)+'   →',11,teal,True,True)
    pdf.linkRect('', 'page'+str(page_num),(26,H-yy-29,494,H-yy),thickness=0)
start(1,daily_date+'   /   API WB и Ozon')
panel(128,'Продажи за день   '+cash(sums(daily,4),2)+'   /   '+num(sums(daily,3))+' шт.',
      'Заказы   '+cash(sums(daily,2),2)+'   /   '+num(sums(daily,1))+' шт.','Реклама   '+cash(sums(daily,5),2))
cols=[(34,115,'Кабинет',False),(201,48,'Заказы',True),(302,97,'Сумма, ₽',True),(368,61,'Продажи',True),(485,110,'Сумма, ₽',True)]
for j,p in enumerate(platforms):
    rs=subset(daily,p)
    y=238+j*218
    head(y,'Wildberries' if not j else 'Ozon','шт. и рубли')
    table(y+14,cols,[[r[0],num(r[1]),num(r[2],2),num(r[3]),num(r[4],2)] for r in rs]+[['Итого']+[num(sums(rs,i),2 if i%2==0 else 0) for i in range(1,5)]])
    best=top_for(detail,p)
    note(y+155,'Лидер   '+(pair_name(best)+'   •   '+cash(best[3],2) if best else 'н/д'))
    note(y+176,'Выкупы заказов того же дня   •   '+'   /   '.join(r[0].split()[-1]+' '+num(buyouts[r[0]][0]) for r in rs))
foot('Заказы включают отмены. Продажи указаны до вычета возвратов.')
start(2,daily_date+'   /   API WB и Ozon')
for j,p in enumerate(platforms):
    r=top_for(detail,p)
    panel(128+j*68,p+'   /   '+(str(r[1]) if r else 'н/д'),r[0]+'    •    '+cash(r[3],2)+'    /    '+num(r[2])+' шт.' if r else 'Нет подтверждённых продаж.')
head(291,'Лидеры по сумме продаж','за день')
table(307,[(34,110,'Кабинет',False),(152,170,'Артикул',False),(363,38,'Шт.',True),(485,115,'Продажи, ₽',True)],[[r[0],r[1],num(r[2]),num(r[3],2)] for r in detail[:10]],35)
foot('Рейтинг по артикулам продавца. Все строки доступны на листе «Продажи».')
drops=[r for r in trend if r[4]!=None and r[4]<0]
start(3,f'{week:%d.%m}–{end:%d.%m.%Y} к {prev:%d.%m}–{week-timedelta(days=1):%d.%m.%Y}')
panel(128,'Падение продаж за 7 дней','Сравнение по артикулам с подтверждёнными продажами в обоих периодах.')
for j,r in enumerate(drops[:10]):
    a,b=details_qty.get((r[0],r[1]),(None,None))
    rowtext(200,j,pair_name(r),cash(r[2])+' → '+cash(r[3])+'     /     '+delta(a,b)+' шт.',cash(r[4])+'   '+pct(r[5]),50)
if not drops: note(225,'Нет подтверждённых снижений в сопоставимых строках.')
foot('Данные API WB и Ozon. Отсутствие строки за неделю не приравнено к нулю.')
start(4,daily_date+'   /   Расходы за день')
for j,p in enumerate(platforms):
    rs=subset(daily,p)
    y=128+258*j
    panel(y,p+'    /    '+cash(sums(rs,5),2)+'    •    ДРР '+pct(ratio(sums(rs,5),sums(rs,4))),
          'Продажи '+cash(sums(rs,4),2)+'    /    Заказы '+cash(sums(rs,2),2))
    for k,r in enumerate(rs):
        rowtext(y+72,k,r[0]+'    /    ДРР '+pct(r[6]),'Заказы '+num(r[1])+' шт. на '+cash(r[2],2)+'    •    Продажи '+num(r[3])+' шт. на '+cash(r[4],2),cash(r[5],2),60)
note(659,'WB учитывает списания. Ozon учитывает начисления за продвижение.')
note(682,'ДРР за день рассчитана от продаж до возвратов. Целевые лимиты не заданы.')
foot('Продажи вариантов не приписаны отдельным рекламным кампаниям.')
verified=[r for r in cards if r[3]=='Подтверждена']
bad=sorted([r for r in verified if r[5]!=None and r[5]<0],key=lambda r:r[5])
low=[r for r in verified if r[5]!=None and r[5]>=0 and r[6]!=None and r[6]<10]
adwatch=desc([r for r in bad+low if r[7]!=None and r[7]>0],7)
coverage='Подтверждено групп в отчёте   '+str(len(verified))+'   /   без подтверждённой связки   '+str(len(cards)-len(verified))
start(5,period+'   /   Торгстарт')
panel(128,'Реклама при убытке или марже ниже 10%','В сумме учтены варианты без рекламных списаний.',coverage)
if not adwatch: note(245,'Нет подтверждённых групп для рейтинга.')
for j,r in enumerate(adwatch[:9]):
    rowtext(218,j,pair_name(r)+'    •    '+str(r[2])+' вар.','ДРР '+pct(r[8])+'    /    прибыль '+cash(r[5])+'    /    маржа '+pct(r[6]),cash(r[7]),48)
note(674,'Сначала проверьте расходы и возвраты, затем запросы и конверсию.')
foot('Справа указаны расходы на рекламу. ДРР рассчитана от выручки группы.')
start(6,period+'   /   Торгстарт до внешних расходов')
for j,p in enumerate(platforms):
    rs=subset(weekly,p)
    rev,profit=sums(rs,1),sums(rs,2)
    panel(124+j*83,p+'   /   прибыль '+cash(profit)+'   •   маржа '+pct(ratio(profit,rev)),
          'Выручка '+cash(rev)+'    /    реклама '+cash(sums(rs,4)),
          '    •    '.join(r[0].split()[-1]+' '+cash(r[2]) for r in rs))
head(319,'Убыточные карточки')
note(343,coverage)
note(363,'С убытком   '+(str(len(bad)) if verified else 'н/д')+'    /    Без убытка с маржой ниже 10%   '+(str(len(low)) if verified else 'н/д'))
listing(378,bad,5,count=10,step=28,color=red)
note(687,'Сверьте возвраты, тарифы логистики и рекламу по вариантам карточки.')
foot('Маржа площадки рассчитана от общей выручки двух кабинетов.')

fallback_names=[n for n in names if n not in supply_ok]
fallback_rows=[[n,a,q,d,None,None] for n,a,c,q,d in risk if n in fallback_names]
supply_rows.sort(key=lambda r:-r[-1])
display_supply=supply_rows[:12]
if fallback_names:
    display_supply=supply_rows[:8]+fallback_rows[:4]
    if len(display_supply)<12: display_supply+=supply_rows[8:8+12-len(display_supply)]
start(7,f'Спрос за 28 дней   /   {today-timedelta(days=28):%d.%m}–{end:%d.%m.%Y}')
panel(128,'Запас менее 7 дней   /   ориентир на 30 дней',
      '    •    '.join(n+' '+(str(len(subset(supply_rows,n))) if n in supply_ok else 'н/д') for n in names[:2]),
      '    •    '.join(n+' '+(str(len(subset(supply_rows,n))) if n in supply_ok else 'н/д') for n in names[2:]))
table(220,[(34,100,'Кабинет',False),(141,120,'Артикул',False),(311,46,'Запас',True),(363,47,'Дней',True),(421,54,'В пути',True),(486,60,'Нужно',True)],
      [[n,a,num(q),num(d,1),num(t),num(v)] for n,a,q,d,t,v in display_supply],29,'Нет доступных позиций для расчёта пополнения.')
if fallback_names:
    note(608,'Только риск по темпу за 7 дней из Торгстарта   /   '+', '.join(fallback_names))
    note(628,'Для этих кабинетов нет полного расчёта за 28 дней. В пути и нужно пополнить — н/д.')
else:
    note(626,'Количество в штуках. Ориентир учитывает остаток и подтверждённые поступления.')
note(650,'Спрос без отмен. WB учитывает склады площадки, Ozon включает FBO и FBS.')
note(674,'Планы поставок и наличие на своём складе проверьте до заказа.')
foot('Дневной спрос рассчитан за 28 дней. В кратком обзоре использован темп за 7 дней.')
start(8,today.strftime('%d.%m.%Y')+'    /    Цены продавца')
discounts=sorted([r for r in prices if r[-1]!=None and r[-1]<0],key=lambda r:r[-1])
def pstat(n):
    rows=subset(prices,n)
    comp=[r for r in rows if r[-1]!=None]
    return n+'   '+(str(len(subset(discounts,n)))+' из '+str(len(comp)) if comp else 'н/д')
panel(128,'Снижения среди сопоставимых цен',pstat(names[0])+'     /     '+pstat(names[1]),pstat(names[2])+'     /     '+pstat(names[3]))
refdates=sorted({str(r[2]) for r in prices if r[2] and r[3]!=None})
note(225,'База сравнения   '+(', '.join(refdates) if refdates else 'нет предыдущих цен'))
table(239,[(34,103,'Кабинет',False),(143,126,'Артикул',False),(333,60,'Было, ₽',True),(405,68,'Стало, ₽',True),(485,75,'Разница',True)],[[r[0],r[1],num(r[3],2),num(r[4],2),pct(r[5])] for r in discounts[:10]],27,'Сопоставимых снижений нет.')
head(568,'Минимальные цены Ozon')
lines(583,[(r[0],r[1],cash(r[2],2)+' → '+cash(r[3],2)) for r in minprices[:5]],'Подтверждённых снижений минимальной цены нет или отсутствует база.')
foot('WB сравнивается по минимальной цене размера. Остальные строки в Excel на листе «Цены».')
changes=[r for r in dims if r[-1]=='Изменено']
start(9,today.strftime('%d.%m.%Y')+'    /    Длина, ширина и высота в мм')
for j,n in enumerate(names):
    rs=subset(dims,n)
    comp=[r for r in rs if r[-1]!='Нет замера']
    dates=sorted({str(r[2]) for r in rs if r[2]})
    rowtext(128,j,n+'    /    '+(', '.join(dates) or 'без базы сравнения'),
            'Карточек '+(str(len(rs)) if rs else 'н/д')+'    •    сопоставлено '+(str(len(comp)) if rs else 'н/д')+'    •    без пары замеров '+(str(len(rs)-len(comp)) if rs else 'н/д'),
            (str(len(subset(changes,n)))+' изм.' if comp else 'н/д'),49)
head(359,'Изменения размеров','было → стало')
for j,r in enumerate(changes[:6]):
    rowtext(377,j,pair_name(r),str(r[3])+'    →    '+str(r[4])+' мм',height=48)
if not changes: note(400,'Среди сопоставимых замеров изменений не выявлено.' if any(r[-1]=='Без изменений' for r in dims) else 'Нет сопоставимых замеров.')
foot('Сверьте замер с упаковкой перед оценкой влияния на тариф логистики.')
start(10,daily_date+'    /    Отзывы и вопросы')
qrows=[]
for n in names:
    rs=subset(quality,n)
    reviews=[r for r in rs if r[2]=='Отзывы']
    scores=[r[3] for r in reviews if r[3]!=None]
    qs=[r for r in rs if r[2]=='Вопросы']
    c=counts(reviews,n,'Отзывы')
    qrows.append([n,num(c),num(sum(scores)/len(scores) if scores else None,2),num(sum(v<=3 for v in scores) if c!=None and len(scores)==c else None),num(counts(qs,n,'Вопросы'))])
table(126,[(34,114,'Кабинет',False),(226,76,'Отзывы',True),(319,87,'Средняя',True),(398,73,'1–3 балла',True),(485,80,'Вопросы',True)],qrows,32)
head(313,'Распределение оценок','от 5 до 1')
for j,p in enumerate(platforms):
    scores=[r[3] for r in subset(quality,p) if r[2]=='Отзывы' and r[3]!=None]
    note(337+21*j,p+'    /    '+('      '.join(str(i)+' бал.   '+str(scores.count(i)) for i in range(5,0,-1)) if scores else 'Нет оценок для распределения'))
weak=sorted([r for r in quality if r[2]=='Отзывы' and r[3]!=None and r[3]<=3],key=lambda r:r[3])
questions=[r for r in quality if r[2]=='Вопросы']
head(393,'Низкие оценки и вопросы')
lines(408,[(r[0],r[1],('Вопрос' if r[2]=='Вопросы' else 'Оценка '+str(r[3]))+'   '+(r[4] or '')) for r in weak[:6]+questions[:5]],'В доступных данных нет обращений для проверки.')
note(687,'Низкая оценка сама по себе не подтверждает брак.')
foot('Для пропущенных данных нужны права на отзывы и вопросы или выгрузка из кабинета.')
start(11,today.strftime('%d.%m.%Y')+'   /   План на сегодня')
panel(128,'Продажи за '+daily_date+'    •    '+cash(sums(daily,4)),
      'WB   '+cash(sums(subset(daily,'WB'),4))+'    /    Ozon   '+cash(sums(subset(daily,'Ozon'),4)))
head(219,'Три приоритета')
priorities=[]
if drops:
    r=drops[0]
    priorities.append(('Проверить снижение продаж',pair_name(r)+'    •    '+cash(r[4])+' за неделю. Сверить наличие и трафик.'))
if supply_rows:
    r=supply_rows[0]
    priorities.append(('Сверить поставки',pair_name(r)+'    •    запас '+num(r[2])+' шт., в пути '+num(r[4])+' шт.'))
if weak:
    r=weak[0]
    priorities.append(('Разобрать отзывы',pair_name(r)+'    •    оценка '+num(r[3])+' из 5. Проверить обращение.'))
if adwatch:
    r=adwatch[0]
    priorities.append(('Проверить расходы на рекламу',pair_name(r)+'    •    расходы '+cash(r[7])+', прибыль '+cash(r[5])+'.'))
priorities.extend([('Проверить цены','Сопоставить цены продавца и скидки с предыдущим замером.'),('Проверить упаковку','Сверить изменившиеся размеры с фактическими замерами.'),('Проверить доступ к данным','Сверить пропуски на листе «Источники».')])
for j,(a,b) in enumerate(priorities[:3]): rowtext(234,j,f'0{j+1}    /    '+a,b,height=55)
head(440,'Упущенная выручка','оценка за 7 дней')
listing(454,lost,2,count=4,step=25)
head(589,'Доступность данных')
for i,n in enumerate(names):
    issues=[r[1] for r in gaps if r[0]==n]
    if buyouts[n][0]==None: issues.append('выкупы за день')
    if n not in month_ok: issues.append('связки за 30 дней')
    note(610+i*22,n+'    /    '+('Нет данных • '+', '.join(issues) if issues else 'Данные получены'))
foot('Оценка упущенной выручки по данным Торгстарта. Цены, карточки и бюджеты не менялись.')
start(12,month_period+'    /    Торгстарт')
mc=ranked(month_cards)
ma=ranked(month_articles)[:10]
def loss_sum(p):
    rows=subset(ma,p)
    return cash(sums(rows,4)) if rows else 'нет строк'
panel(125,'Снижение по выбранным артикулам   '+(cash(sums(ma,4)) if ma else 'н/д'),
      'WB   '+loss_sum('WB')+'    /    Ozon   '+loss_sum('Ozon'),
      'Сопоставимые группы получены по '+str(len(month_ok))+' из 4 кабинетов. Прибыль до внешних расходов.')
head(229,'Сначала по карточкам','снижение, ₽')
listing(241,mc,4,count=3,step=22,color=red)
head(336,'По артикулам','изменение')
for j,r in enumerate(ma):
    rowtext(347,j,pair_name(r),'Δ заказов, шт.   '+('+' if r[8]!=None and r[8]>0 else '')+num(r[8])+'    /    Δ рекламы   '+signed(r[7])+'    /    Δ выручки   '+signed(r[6]),cash(-r[4])+'   '+pct(r[5]),36)
if not ma: note(371,'Нет сопоставимых артикулов с подтверждённым снижением.')
foot('Показаны изменения за два периода по 30 дней. Потери групп и вариантов не складываются.')

compare_period=f'{period} к {prev:%d.%m}–{week-timedelta(days=1):%d.%m.%Y}'
start(13,compare_period+'  /  API WB и Ozon')

def event_totals(data):
    if data is None: return None,None
    return sum(v[0] for v in data.values()),sum(v[1] for v in data.values() if v[1] is not None)

def change_text(a,b):
    if a is None or b is None or a==0: return 'н/д'
    value=(b-a)*100/a
    return ('+' if value>0 else '')+pct(value)

for index,title in enumerate(['Возвраты','Отмены']):
    y=128+267*index
    head(y,title,'шт. по датам событий')
    account_rows=[]
    articles_by_platform={'WB':[],'Ozon':[]}
    for name in names:
        old_events,new_events=order_issues.get((name,index),(None,None))
        a,_=event_totals(old_events)
        b,money_amount=event_totals(new_events)
        account_rows.append([name,num(a),num(b),change_text(a,b),cash(money_amount) if name.startswith('WB ') else 'н/д'])
        if new_events is None: continue
        for article,(quantity,_) in new_events.items():
            prior_qty=old_events.get(article,[0])[0] if old_events is not None else None
            if quantity and article!=missing:
                p=name.split()[0]
                articles_by_platform[p].append((quantity,name,article,prior_qty))
    table(y+14,[(34,102,'Кабинет',False),(214,72,'Прошлые 7',True),(285,65,'Последние 7',True),
        (370,72,'Изменение',True),(486,102,'Сумма за 7 дн.',True)],account_rows,27)
    for i,(p,articles) in enumerate(articles_by_platform.items()):
        top=sorted(articles,reverse=True)[:2]
        for rank,(qty,name,article,prior_qty) in enumerate(top):
            note(y+169+i*38+rank*18,f'{p} {rank+1}   /   {article}   •   {name}   •   {num(prior_qty)} → {num(qty)} шт.')
        if not top: note(y+169+i*38,f'Лидеры {p}   /   н/д')
note(653,'WB учитывает цену со скидкой продавца. Ozon передаёт количество событий.')
note(673,'Эти API не возвращают причины отмен и возвратов в используемой выгрузке.')
foot('Доля возвратов от заказов не рассчитывается: даты событий и заказов различаются.')

start(14,compare_period+'  /  Торгстарт')
head(128,'Расходы по кабинетам','₽ и ₽ за проданную шт.')
table(142,[(34,102,'Кабинет',False),(220,82,'Расход был',True),(313,87,'Расход стал',True),
    (399,83,'₽/шт. было',True),(486,83,'₽/шт. стало',True)],
    [[name,num(a[0]),num(b[0]),num(a[1],1),num(b[1],1)] for name,a,b in logistics_accounts],28)
head(309,'Рост затрат по карточкам','₽/шт.')
for index,p in enumerate(platforms):
    rs=sorted(subset(logistics_cards,p),key=lambda r:(r[5] is None or r[5]>=10,-r[4]))
    y=323+132*index
    if not rs: note(y+18,p+'   /   Нет подтверждённых сравнений с ростом затрат.')
    for j,r in enumerate(rs[:3]):
        margin='маржа '+pct(r[5])
        if r[5] is not None and r[5]<10: margin+='  •  ниже 10%'
        rowtext(y,j,pair_name(r),cash(r[2],1)+' → '+cash(r[3],1)+' за шт.   /   '+margin,'+'+cash(r[4],1),40)
head(597,'Варианты с наибольшим ростом')
for index,p in enumerate(platforms):
    rs=subset(logistics_variants,p)
    if rs:
        r=max(rs,key=lambda r:r[4])
        note(619+index*21,pair_name(r)+'   /   +'+cash(r[4],1)+' за шт.')
    else: note(619+index*21,p+'   /   н/д')
note(684,'Расходы площадки делятся на проданные штуки. По карточке суммируются все варианты.')
foot('Изменение расходов на штуку учитывает и структуру продаж. Источник — Торгстарт.')

pdf.save()
check(Path('Сводка.pdf').read_bytes().rstrip().endswith(b'%%EOF'))
print('Validated two workbooks and one PDF')



