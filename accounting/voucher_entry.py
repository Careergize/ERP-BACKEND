"""One atomic voucher command owns numbering, accounts, tax and tracked stock."""
import hashlib
import json
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID, uuid5
from django.db import transaction, IntegrityError
from rest_framework.response import Response
from .api import AccountingAPIView
from .models import Book, Account, Party, Document, JournalLine, VoucherType, VoucherSequence, VoucherSubmission, CostCentre
from .stock_models import StockProduct, StockMaster, StockEntry, StockOrder, StockLayer
from .stock_api import move_stock, stock_balance, reference
from .scope import local_code
from .services import require, text, day, dec, money, ZERO, post, outstanding
from .reports import document_data
from .views import access

KINDS={'transfer':'Contra','payment':'Payment','receipt':'Receipt','journal':'Journal','invoice':'Sales','bill':'Purchase','credit-note':'Credit Note','debit-note':'Debit Note','stock-journal':'Stock Journal','physical':'Physical Stock','delivery':'Delivery Note','receipt-note':'Receipt Note','sale-order':'Sales Order','purchase-order':'Purchase Order'}
PREFIXES={'transfer':'CON','payment':'PAY','receipt':'REC','journal':'JV','invoice':'SAL','bill':'PUR','credit-note':'CN','debit-note':'DN','stock-journal':'SJ','physical':'PHY','delivery':'DEL','receipt-note':'GRN','sale-order':'SO','purchase-order':'PO'}


def allocate_number(kind,voucher_type,payload):
    auto=payload.get('autoNumber',True)
    require(type(auto) is bool,'Automatic numbering must be Yes or No.')
    if voucher_type and voucher_type.numbering=='manual':auto=False
    if not auto:return text(payload.get('number'),70)
    sequence=voucher_type or VoucherSequence.objects.get_or_create(kind=kind)[0]
    prefix=voucher_type.prefix if voucher_type else PREFIXES[kind]+'-'
    padding=voucher_type.padding if voucher_type else 6
    for _ in range(10000):
        number=prefix+str(sequence.next_number).zfill(padding);sequence.next_number+=1
        if not Document.objects.filter(number=number).exists() and not StockEntry.objects.filter(number=number).exists() and not StockOrder.objects.filter(number=number).exists():
            sequence.save(update_fields=['next_number']);return number
    require(False,'Numbering range is exhausted; configure the voucher sequence.')


def invoice_lines(payload,kind,mode):
    rows=payload.get('items');require(isinstance(rows,list) and 1<=len(rows)<=200,'Enter at least one invoice line.')
    prepared=[];physical=[]
    for index,row in enumerate(rows):
        require(isinstance(row,dict),'Enter valid invoice lines.')
        product=reference(StockProduct,row.get('product')) if mode=='item' else None
        qty=dec(row.get('quantity','1'),6,True);original=dec(row.get('rate'),6);discount=dec(row.get('discount','0'),4)
        require(discount<=100,'Discount cannot exceed 100%.')
        price=(original*(1-discount/100)).quantize(Decimal('.000001'),rounding=ROUND_HALF_UP);net=money(qty*price)
        rate=dec(row.get('taxRate','0'),4);require(rate<=100,'Tax rate cannot exceed 100%.')
        tax_mode=payload.get('taxMode','single');require(tax_mode in {'single','split','none'},'Choose single, split or no tax.')
        components=[]
        if tax_mode!='none' and rate:
            one=(rate/2).quantize(Decimal('.0001'),rounding=ROUND_HALF_UP) if tax_mode=='split' else rate
            ledger_one=payload.get('taxLedger') or ('2200' if kind=='invoice' else '1500')
            components.append({'account':ledger_one,'rate':str(one),'amount':str(money(net*one/100))})
            if tax_mode=='split':
                require(payload.get('taxLedger2'),'Select the second tax ledger for split tax.')
                components.append({'account':payload['taxLedger2'],'rate':str(rate-one),'amount':str(money(net*(rate-one)/100))})
        account=row.get('ledger') or payload.get('ledger') or ('4100' if kind=='invoice' else '2300' if product else '6100')
        if product and kind=='bill':require(local_code(account)=='2300','Item purchases use Goods received clearing; stock receipt and supplier bill must not expense inventory twice.')
        prepared.append({'description':product.name if product else text(row.get('description'),250),'item':f'inventory:{product.pk}' if product else '', 'unit':product.unit.name if product else '', 'quantity':str(qty),'price':str(price),'originalPrice':str(original),'discountRate':str(discount),'tax':str(sum((Decimal(c['amount']) for c in components),ZERO)),'taxComponents':components,'account':account})
        if product:physical.append((index,product,row,net))
    return prepared,physical


class VoucherEntry(AccountingAPIView):
    def get(self,request):
        access(request.user)
        book=Book.objects.get();as_of=day(request.query_params.get('date')) if request.query_params.get('date') else __import__('datetime').date.today()
        balances={};parties={}
        for line in JournalLine.objects.filter(document__date__lte=as_of):
            balances[line.account_id]=balances.get(line.account_id,ZERO)+line.debit-line.credit
            if line.party_id and local_code(line.account_id) in {'1300','2100'}:parties[line.party_id]=parties.get(line.party_id,ZERO)+line.debit-line.credit
        return_kind='invoice' if request.query_params.get('kind')=='credit-note' else 'bill'
        originals=Document.objects.filter(kind=return_kind,date__lte=as_of,reversal__isnull=True).select_related('party') if request.query_params.get('kind') in {'credit-note','debit-note'} else []
        return Response({'company':book.company,'currency':book.currency,'startDate':str(book.start_date),'kinds':KINDS,
            'accounts':[{'code':a.pk,'name':a.name,'kind':a.kind,'cash':a.cash,'control':a.control,'balance':str(balances.get(a.pk,ZERO))} for a in Account.objects.order_by('name')],
            'parties':[{'id':p.pk,'name':p.name,'kind':p.kind,'balance':str(parties.get(p.pk,ZERO))} for p in Party.objects.order_by('name')],
            'types':list(VoucherType.objects.values('id','name','base_kind','numbering','prefix','next_number','padding')),
            'products':[{'id':p.pk,'name':p.name,'unit':p.unit.name,'quantity':str(stock_balance(p)[0]),'serialised':p.serialised,'batchRequired':p.batch_required} for p in StockProduct.objects.select_related('unit').order_by('name')],
            'godowns':list(StockMaster.objects.filter(kind='godown').values('id','name')),
            'centres':list(CostCentre.objects.values('id','name')),
            'openInvoices':[{'id':d.pk,'number':d.number,'party':d.party_id,'currency':d.currency,'outstanding':str(outstanding(d,as_of))} for d in Document.objects.filter(kind='invoice',date__lte=as_of,reversal__isnull=True).select_related('party') if outstanding(d,as_of)>0],
            'openBills':[{'id':d.pk,'number':d.number,'party':d.party_id,'currency':d.currency,'outstanding':str(outstanding(d,as_of))} for d in Document.objects.filter(kind='bill',date__lte=as_of,reversal__isnull=True).select_related('party') if outstanding(d,as_of)>0],
            'originals':[document_data(d) for d in originals],
            'stockReferences':[{'id':e.pk,'number':e.number,'kind':e.kind,'product':e.product_id,'quantity':str(e.quantity),'godown':e.godown_id,'batch':e.batch,'serial':e.serial} for e in StockEntry.objects.filter(kind__in=['receipt','delivery'],voucher__isnull=True,date__lte=as_of)],
        })

    @transaction.atomic
    def post(self,request):
        access(request.user,write=True);book=Book.objects.select_for_update().get();p=request.data
        if p.get('action')=='create-type':
            access(request.user,admin=True)
            require(p.get('baseKind') in KINDS,'Select a parent voucher type.')
            numbering=p.get('numbering','automatic');require(numbering in {'manual','automatic'},'Choose manual or automatic numbering.')
            padding=p.get('padding',6);require(type(padding) is int and 1<=padding<=12,'Number width must be 1–12.')
            next_number=p.get('nextNumber',1);require(type(next_number) is int and 1<=next_number<=10**12,'Enter a valid starting number.')
            name=text(p.get('name'),100);require(not VoucherType.objects.filter(name__iexact=name).exists(),'A voucher type with this name exists.')
            obj=VoucherType.objects.create(name=name,base_kind=p['baseKind'],numbering=numbering,prefix=str(p.get('prefix',''))[:20],padding=padding,next_number=next_number)
            return Response({'id':obj.pk},status=201)
        require(isinstance(p,dict),'Supply a voucher object.')
        try:
            command=UUID(str(p.get('commandId')));digest=hashlib.sha256(json.dumps(p,sort_keys=True,allow_nan=False).encode()).hexdigest()
        except (ValueError,TypeError):require(False,'Supply a valid command UUID and finite fields.')
        existing=VoucherSubmission.objects.filter(command=command).first()
        if existing:
            require(existing.actor_id==request.user.pk and existing.digest==digest,'This voucher command was already used with different details.')
            return Response(existing.result,status=201)
        kind=p.get('kind');require(kind in KINDS,'Choose a voucher type.')
        voucher_type=reference(VoucherType,p['voucherType'],base_kind=kind) if p.get('voucherType') else None
        when=day(p.get('date'));require(when>=book.start_date and (not book.closed_through or when>book.closed_through),'Voucher date is before cutover or in a closed period.')
        number=allocate_number(kind,voucher_type,p);mode=p.get('mode','item' if kind in {'invoice','bill'} else 'accounting')
        require(mode in {'item','accounting'},'Choose Item Invoice or Accounting Invoice.')
        common={**p,'number':number,'commandId':str(command),'currency':p.get('currency') or book.currency,'fx':p.get('fx') or '1','entryMode':mode,'annualInterestRate':p.get('annualInterestRate') or '0','notes':p.get('narration',''),'voucherType':voucher_type.pk if voucher_type else None}
        import re
        require(isinstance(common['currency'],str) and re.fullmatch('[A-Z]{3}',common['currency']),'Enter a three-letter currency.')
        if common['currency']!=book.currency:require(p.get('fx') not in (None,''),'Enter the transaction exchange rate explicitly.')
        if kind in {'stock-journal','physical','delivery','receipt-note'}:require(common['currency']==book.currency,'Stock-note rates use the company reporting currency.')
        result={'number':number,'kind':kind};doc=None;entries=[]
        try:
            if kind in {'invoice','bill'}:
                items,physical=invoice_lines(p,kind,mode)
                common['items']=items
                doc=post(common,request.user)
                saved_lines=list(doc.items.order_by('pk'))
                for index,product,row,net in physical:
                    if row.get('stockReference'):
                        entry=reference(StockEntry,row['stockReference'],product=product,kind='delivery' if kind=='invoice' else 'receipt',voucher__isnull=True)
                        require(entry.quantity==Decimal(items[index]['quantity']) and entry.date<=when,'The linked stock note must match quantity and precede the invoice.')
                    else:
                        entry=move_stock({'action':'movement','commandId':str(uuid5(command,f'stock:{index}')),'number':number+'-L'+str(index+1),'date':str(when),'product':product.pk,'godown':row.get('godown'),'kind':'delivery' if kind=='invoice' else 'receipt','quantity':items[index]['quantity'],'totalCost':str(money(net*doc.fx)),'netRevenue':str(money(net*doc.fx)),'batch':row.get('batch',''),'serial':row.get('serial',''),'expiry':row.get('expiry') or None,'notes':doc.notes},request.user,book)
                    entry.voucher=doc;entry.invoice_line=saved_lines[index];entry.save(update_fields=['voucher','invoice_line']);entries.append(entry.pk)
            elif kind in {'credit-note','debit-note'}:
                doc=post(common,request.user)
                for index,line in enumerate(doc.items.select_related('original_line')):
                    original_entry=StockEntry.objects.filter(invoice_line=line.original_line,voucher_id=doc.adjustment_of_id,kind='delivery' if kind=='credit-note' else 'receipt').first()
                    if not original_entry:continue
                    entry=move_stock({'commandId':str(uuid5(command,f'return:{index}')),'number':number+'-L'+str(index+1),'date':str(when),'product':original_entry.product_id,'godown':p.get('godown') or original_entry.godown_id,'kind':'sales-return' if kind=='credit-note' else 'purchase-return','reference':original_entry.pk,'quantity':str(line.quantity),'netRevenue':str(money(line.net*doc.fx)),'batch':original_entry.batch,'serial':original_entry.serial,'notes':doc.notes},request.user,book)
                    entry.voucher=doc;entry.invoice_line=line;entry.save(update_fields=['voucher','invoice_line']);entries.append(entry.pk)
            elif kind in {'transfer','payment','receipt','journal'}:
                doc=post(common,request.user)
            elif kind in {'sale-order','purchase-order'}:
                require(common['currency']==book.currency or p.get('currency'),'Select the order currency.')
                party=reference(Party,p.get('party'),kind='customer' if kind=='sale-order' else 'supplier');required=day(p.get('requiredDate'));require(required>=when,'Required date precedes the order date.')
                rows=p.get('items');require(isinstance(rows,list) and rows,'Enter order items.')
                ids=[]
                for index,row in enumerate(rows):
                    discount=dec(row.get('discount','0'),4);require(discount<=100,'Discount cannot exceed 100%.')
                    obj=StockOrder.objects.create(kind='sale' if kind=='sale-order' else 'purchase',number=number if len(rows)==1 else number+'-L'+str(index+1),date=when,required_date=required,party=party,product=reference(StockProduct,row.get('product')),quantity=dec(row.get('quantity'),6,True),unit_price=dec(row.get('rate'),6),discount=discount,currency=common['currency'])
                    ids.append(obj.pk)
                result['orders']=ids
            else:
                rows=p.get('items');require(isinstance(rows,list) and rows,'Enter stock items.')
                for index,row in enumerate(rows):
                    movement_kind='physical' if kind=='physical' else 'delivery' if kind=='delivery' else 'receipt' if kind=='receipt-note' else 'transfer' if row.get('destination') or p.get('destination') else row.get('movementKind','journal-in')
                    qty=dec(row.get('quantity'),6,kind!='physical');rate=dec(row.get('rate') or '0',6)
                    cost_qty=qty
                    if kind=='physical':
                        pool=StockLayer.objects.filter(product_id=row.get('product'),godown_id=row.get('godown') or p.get('godown'))
                        if row.get('batch'):pool=pool.filter(batch=row['batch'])
                        if row.get('serial'):pool=pool.filter(serial=row['serial'])
                        cost_qty=max(ZERO,qty-sum((l.quantity for l in pool),ZERO))
                    entry=move_stock({'commandId':str(uuid5(command,f'stock:{index}')),'number':number if len(rows)==1 else number+'-L'+str(index+1),'date':str(when),'product':row.get('product'),'godown':row.get('godown') or p.get('godown'),'destination':row.get('destination') or p.get('destination'),'kind':movement_kind,'quantity':str(qty),'totalCost':str(money(cost_qty*rate)),'netRevenue':str(money(qty*rate)),'batch':row.get('batch',''),'serial':row.get('serial',''),'expiry':row.get('expiry') or None,'notes':common['notes']},request.user,book)
                    entries.append(entry.pk)
            if doc:result.update(document=doc.pk,total=str(doc.total),currency=doc.currency)
            result['stockEntries']=entries
            VoucherSubmission.objects.create(command=command,digest=digest,result=result,actor=request.user)
        except IntegrityError:
            from rest_framework.exceptions import ValidationError
            raise ValidationError('This voucher number or stock reference already exists. Reload before retrying.')
        return Response(result,status=201)
