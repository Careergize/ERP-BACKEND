"""Company inventory subledger: serialized writes, immutable movement evidence."""
import hashlib
import json
from uuid import UUID, uuid5, NAMESPACE_URL
from decimal import Decimal
from collections import defaultdict
from django.db import transaction, IntegrityError
from django.db.models import Sum, Q
from django.db.models.deletion import ProtectedError
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from .api import AccountingAPIView
from .models import Book, Party, Document, StockValue, ValueMovement
from .stock_models import StockMaster, StockProduct, StockEntry, StockLayer, StockConsumption, StockOrder, StockPrice
from .scope import scoped_key
from .services import require, text, day, dec, money, journal, ZERO
from .views import access


def reference(model, value, **filters):
    obj=model.objects.filter(pk=value,**filters).first()
    require(obj is not None,'Select an existing record in this company.')
    return obj


def stock_balance(product, godown=None):
    rows=StockLayer.objects.filter(product=product)
    if godown:rows=rows.filter(godown=godown)
    t=rows.aggregate(q=Sum('quantity'),v=Sum('value'))
    return t['q'] or ZERO,t['v'] or ZERO


def financial_stock(entry, quantity, value, user, contra):
    if not quantity and not value:return
    book=Book.objects.get()
    key=scoped_key(f'inventory:{entry.product_id}')
    stock,_=StockValue.objects.get_or_create(item=key,defaults={'unit':entry.product.unit.name,'last_date':entry.date})
    require(entry.date>=stock.last_date,'Inventory accounting has a later movement.')
    stock.quantity+=quantity;stock.value+=value;stock.last_date=entry.date
    require(stock.quantity>=0 and stock.value>=0,'Inventory accounting cannot become negative.')
    stock.save()
    doc=Document.objects.create(command=uuid5(NAMESPACE_URL,'stock:'+str(entry.command)),digest=entry.digest,source='stock-entry:'+str(entry.pk),kind='stock-receipt' if value>=0 else 'stock-issue',number='STK-'+entry.number,date=entry.date,currency=book.currency,fx=1,total=abs(value),actor=user,notes=entry.notes)
    if value:
        journal(doc,'1400',value);journal(doc,contra,-value)
    ValueMovement.objects.create(document=doc,stock=stock,quantity=quantity,value=value)
    entry.document=doc


class StockWorkspace(AccountingAPIView):
    def get(self,request):
        access(request.user)
        as_of=day(request.query_params.get('asOf')) if request.query_params.get('asOf') else __import__('datetime').date.today()
        masters=list(StockMaster.objects.values('id','kind','name','parent_id','job_worker'))
        products=[];summary=[];ageing=[];batches=defaultdict(lambda:[ZERO,ZERO]);moves=[]
        snapshots={}
        for p in StockProduct.objects.select_related('unit','group','category'):
            latest=StockEntry.objects.filter(product=p,date__lte=as_of).order_by('-date','-pk').first()
            snapshots[p.pk]=latest.snapshot if latest else []
            qty=sum((Decimal(r['quantity']) for r in snapshots[p.pk]),ZERO)
            value=sum((Decimal(r['value']) for r in snapshots[p.pk]),ZERO)
            products.append({'id':p.pk,'sku':p.sku,'name':p.name,'unitId':p.unit_id,'groupId':p.group_id,'categoryId':p.category_id,'sourceReference':p.source_reference,'unit':p.unit.name,'group':p.group.name if p.group else '', 'category':p.category.name if p.category else '', 'valuation':p.valuation,'reorder':str(p.reorder),'quantity':str(qty),'value':str(value),'reorderNeeded':qty<p.reorder,'serialised':p.serialised,'batchRequired':p.batch_required})
        for rows in snapshots.values():
            for r in rows:
                age=max(0,(as_of-day(r['received'])).days)
                row={**r,'ageDays':age,'ageBucket':'0–30' if age<=30 else '31–60' if age<=60 else '61–90' if age<=90 else '90+','expired':bool(r['expiry'] and day(r['expiry'])<as_of)}
                summary.append(row);ageing.append(row)
        for c in StockConsumption.objects.filter(entry__kind__in=['delivery','sales-return'],entry__date__lte=as_of).select_related('layer__product','entry'):
            k=(c.layer.product.name,c.layer.batch);batches[k][0]+=c.revenue;batches[k][1]+=c.value
        for e in StockEntry.objects.filter(date__lte=as_of).select_related('product__unit','godown','destination','actor').order_by('-date','-pk'):
            moves.append({'id':e.pk,'number':e.number,'date':str(e.date),'kind':e.kind,'item':e.product.name,'productId':e.product_id,'unit':e.product.unit.name,'godown':e.godown.name,'destination':e.destination.name if e.destination else '', 'quantity':str(e.quantity),'value':str(e.value),'revenue':str(e.revenue),'batch':e.batch,'serial':e.serial,'notes':e.notes,'actor':e.actor.get_username(),'accountingDocument':e.document_id,'orderId':e.order_id})
        godown_totals=defaultdict(lambda:[ZERO,ZERO]);batch_totals=defaultdict(lambda:[ZERO,ZERO])
        for r in summary:
            key=(r['item'],r['unit'],r['godown']);v=godown_totals[key];v[0]+=Decimal(r['quantity']);v[1]+=Decimal(r['value'])
            key=(r['item'],r['unit'],r['batch']);v=batch_totals[key];v[0]+=Decimal(r['quantity']);v[1]+=Decimal(r['value'])
        godown_summary=[{'item':k[0],'unit':k[1],'godown':k[2],'quantity':str(v[0]),'value':str(v[1])} for k,v in godown_totals.items()]
        batch_summary=[{'item':k[0],'unit':k[1],'batch':k[2],'quantity':str(v[0]),'value':str(v[1])} for k,v in batch_totals.items() if k[2]]
        orders=[]
        for o in StockOrder.objects.filter(date__lte=as_of).select_related('product','party'):
            done=StockEntry.objects.filter(order=o,date__lte=as_of).aggregate(q=Sum('quantity'))['q'] or ZERO
            orders.append({'id':o.pk,'kind':o.kind,'number':o.number,'date':str(o.date),'requiredDate':str(o.required_date),'partyId':o.party_id,'productId':o.product_id,'party':o.party.name,'item':o.product.name,'quantity':str(o.quantity),'completed':str(done),'remaining':str(o.quantity-done),'unitPrice':str(o.unit_price),'discount':str(o.discount),'currency':o.currency,'cancelled':o.cancelled})
        prices=list(StockPrice.objects.values('id','product_id','product__name','customer_id','customer__name','start_date','end_date','currency','price','discount'))
        return Response({'godownSummary':godown_summary,'batchSummary':batch_summary,'masters':masters,'products':products,'summary':summary,'ageing':ageing,'movements':moves,'orders':orders,'prices':prices,'negativeStock':[p for p in products if Decimal(p['quantity'])<0], 'batchProfit':[{'item':k[0],'batch':k[1],'revenue':str(v[0]),'cost':str(v[1]),'profit':str(v[0]-v[1])} for k,v in batches.items()], 'currency':Book.objects.get().currency,'asOf':str(as_of),'basis':'Layer balances and ageing at selected date. Delivery revenue uses the entered net selling value; invoice receipts and cash are posted through accounting vouchers.'})

    @transaction.atomic
    def post(self,request):
        access(request.user,write=True)
        book=Book.objects.select_for_update().first()
        require(book is not None,'Create a company first.')
        p=request.data;action=p.get('action')
        try:
            if action=='delete':
                model={'master':StockMaster,'product':StockProduct,'price':StockPrice,'order':StockOrder}.get(p.get('recordType'))
                require(model is not None,'Select an inventory master, item, price or order.')
                obj=reference(model,p.get('id'))
                try:obj.delete()
                except ProtectedError:raise ValidationError('This record is in use. Remove unused references first. Posted stock history must be retained.')
                return Response({'deleted':True})
            if action=='master':
                require(p.get('kind') in {'group','category','unit','godown'},'Select a stock master type.')
                parent=reference(StockMaster,p['parent'],kind=p['kind']) if p.get('parent') else None
                obj=reference(StockMaster,p['id'],kind=p['kind']) if p.get('id') else StockMaster(kind=p['kind'])
                ancestor=parent
                while ancestor:
                    require(ancestor.pk!=obj.pk,'A master cannot be its own ancestor.')
                    ancestor=ancestor.parent
                obj.name=text(p.get('name'),150);obj.parent=parent
                obj.job_worker=str(p.get('jobWorker',''))[:200] if p['kind']=='godown' else ''
                obj.save()
                return Response({'id':obj.pk},status=201)
            if action=='product':
                values=dict(name=text(p.get('name'),200),sku=text(p.get('sku'),90),unit=reference(StockMaster,p.get('unit'),kind='unit'),group=reference(StockMaster,p['group'],kind='group') if p.get('group') else None,category=reference(StockMaster,p['category'],kind='category') if p.get('category') else None,reorder=dec(p.get('reorder','0'),6),valuation=p.get('valuation','average'),serialised=p.get('serialised',False),batch_required=p.get('batchRequired',False),source_reference=str(p.get('sourceReference',''))[:150])
                require(values['valuation'] in {'average','fifo'},'Choose Average or FIFO.')
                require(type(values['serialised']) is bool and type(values['batch_required']) is bool,'Tracking flags must be true or false.')
                if p.get('id'):
                    obj=reference(StockProduct,p['id'])
                    if StockEntry.objects.filter(product=obj).exists():
                        require(all(getattr(obj,k)==values[k] for k in ('name','sku','unit','valuation','serialised','batch_required','source_reference')),'Posted items can change group, category and reorder level. Identity, unit, tracking and valuation must retain their history.')
                    for k,v in values.items():setattr(obj,k,v)
                    obj.save()
                else:obj=StockProduct.objects.create(**values)
                return Response({'id':obj.pk},status=201)
            if action=='reorder':
                obj=reference(StockProduct,p.get('product'));obj.reorder=dec(p.get('reorder'),6);obj.save(update_fields=['reorder']);return Response({'id':obj.pk})
            if action=='order-cancel':
                obj=reference(StockOrder,p.get('id'));obj.cancelled=True;obj.save();return Response({'id':obj.pk})
            if action=='order':
                obj=save_stock_order(p)
                return Response({'id':obj.pk},status=201)
            if action=='price':
                product=reference(StockProduct,p.get('product'));customer=reference(Party,p['customer'],kind='customer') if p.get('customer') else None
                start,end=day(p.get('start')),day(p.get('end'));require(start<=end,'Price validity dates are reversed.')
                currency=text(p.get('currency'),3);require(currency.isalpha() and currency.isupper(),'Enter a three-letter currency.')
                discount=dec(p.get('discount','0'),4);require(discount<=100,'Discount cannot exceed 100%.')
                require(not StockPrice.objects.filter(product=product,customer=customer,currency=currency,start_date__lte=end,end_date__gte=start).exclude(pk=p.get('id')).exists(),'A price already covers this customer and period.')
                obj=reference(StockPrice,p['id']) if p.get('id') else StockPrice()
                values=dict(product=product,customer=customer,start_date=start,end_date=end,currency=currency,price=dec(p.get('price'),6),discount=discount)
                for k,v in values.items():setattr(obj,k,v)
                obj.save()
                return Response({'id':obj.pk},status=201)
            require(action=='movement','Select a stock action.')
            result=move_stock(p,request.user,book)
            return Response({'id':result.pk,'number':result.number,'value':str(result.value),'document':result.document_id},status=201)
        except IntegrityError:raise ValidationError('This number, SKU or master already exists. Reload before retrying.')


def move_stock(p,user,book):
    try:command=UUID(str(p.get('commandId')));digest=hashlib.sha256(json.dumps(p,sort_keys=True,allow_nan=False).encode()).hexdigest()
    except (ValueError,TypeError):raise ValidationError('Supply a valid command UUID.')
    previous=StockEntry.objects.filter(command=command).first()
    if previous:
        require(previous.digest==digest and previous.actor_id==user.pk,'Command already used with different details.')
        return previous
    kind=p.get('kind');require(kind in {'receipt','delivery','transfer','journal-in','journal-out','physical','job-send','job-receive','additional-cost','sales-return','purchase-return'},'Select a movement type.')
    product=reference(StockProduct,p.get('product'));godown=reference(StockMaster,p.get('godown'),kind='godown')
    when=day(p.get('date'));require(when>=book.start_date and (not book.closed_through or when>book.closed_through),'Date is before cutover or in a closed period.')
    require(not product.last_date or when>=product.last_date,'Backdated stock movement would invalidate later valuation.')
    qty=dec(p.get('quantity','0'),6);require(qty>0 or kind in {'physical','additional-cost'},'Quantity must be positive.')
    batch=str(p.get('batch','')).strip();serial=str(p.get('serial','')).strip()
    require(len(batch)<=100 and len(serial)<=150,'Batch or serial number is too long.')
    require(not product.batch_required or batch,'Enter a batch number.')
    require(not product.serialised or (serial and qty==1) or kind=='additional-cost' or (kind=='physical' and serial and qty in {ZERO,Decimal('1')}),'Serialised products require one serial and quantity 1.')
    expiry=day(p['expiry']) if p.get('expiry') else None
    require(not expiry or expiry>=when,'Expiry precedes receipt date.')
    destination=reference(StockMaster,p['destination'],kind='godown') if kind in {'transfer','job-send','job-receive'} and p.get('destination') else None
    if kind in {'transfer','job-send','job-receive'}:
        require(destination and destination!=godown,'Choose a different destination godown.')
        if kind=='job-send':require(bool(destination.job_worker),'Choose a job-worker godown as destination.')
        if kind=='job-receive':require(bool(godown.job_worker) and not destination.job_worker,'Receive from a job-worker godown into company storage.')
    note=str(p.get('notes','')).strip();require(kind not in {'physical','journal-in','journal-out','additional-cost'} or bool(note),'Record the adjustment or additional cost reason.')
    order=reference(StockOrder,p['order']) if p.get('order') else None
    if order:
        require(not order.cancelled and order.product_id==product.pk and order.date<=when and ((kind=='receipt' and order.kind=='purchase') or (kind=='delivery' and order.kind=='sale')),'Select an active matching order.')
        completed=StockEntry.objects.filter(order=order).aggregate(q=Sum('quantity'))['q'] or ZERO
        require(completed+qty<=order.quantity,'Receipt/delivery exceeds remaining order quantity.')
    entry=StockEntry.objects.create(command=command,digest=digest,kind=kind,number=text(p.get('number'),70),date=when,product=product,godown=godown,destination=destination,quantity=qty,value=0,batch=batch,serial=serial,expiry=expiry,order=order,notes=note,actor=user)
    layers=StockLayer.objects.select_for_update().filter(product=product,godown=godown,quantity__gt=0)
    if batch:layers=layers.filter(batch=batch)
    if serial:layers=layers.filter(serial=serial)
    if kind=='physical':
        actual=qty;current=sum((l.quantity for l in layers),ZERO);qty=actual-current
        entry.quantity=qty
        kind='journal-in' if qty>=0 else 'journal-out';qty=abs(qty)
    if kind=='sales-return':
        original=reference(StockEntry,p.get('reference'),product=product,kind='delivery')
        require(original.date<=when,'Return date precedes the original delivery.')
        previous=StockEntry.objects.filter(reference=original,kind='sales-return')
        require(qty+sum((e.quantity for e in previous),ZERO)<=original.quantity,'Returned stock exceeds the original delivered quantity.')
        entry.reference=original;left=qty;cost=ZERO;revenue=dec(p.get('netRevenue','0'));remaining_revenue=revenue
        original_slices=list(original.consumptions.select_related('layer'))
        for consumed in original_slices:
            prior=StockConsumption.objects.filter(entry__reference=original,entry__kind='sales-return',layer=consumed.layer)
            prior_qty=-sum((c.quantity for c in prior),ZERO);prior_cost=-sum((c.value for c in prior),ZERO)
            available=consumed.quantity-prior_qty
            n=min(left,available)
            if n<=0:continue
            value=consumed.value-prior_cost if n==available else money(consumed.value*n/consumed.quantity)
            layer=consumed.layer
            require(not layer.serial or not StockLayer.objects.filter(product=product,serial=layer.serial,quantity__gt=0).exists(),'This serial is already in stock.')
            StockLayer.objects.create(receipt=entry,origin_receipt=layer.origin_receipt or layer.receipt,product=product,godown=godown,date=when,batch=layer.batch,serial=layer.serial,expiry=layer.expiry,quantity=n,value=value)
            portion=remaining_revenue if n==left else money(revenue*n/qty);remaining_revenue-=portion
            StockConsumption.objects.create(entry=entry,layer=layer,quantity=-n,value=-value,revenue=-portion)
            cost+=value;left-=n
            if not left:break
        require(left==0,'Original cost layers cannot cover this return.')
        entry.value=cost;entry.revenue=-revenue;financial_stock(entry,qty,cost,user,'5100')
    elif kind=='additional-cost':
        receipt=reference(StockEntry,p.get('reference'),product=product,kind__in=['receipt','journal-in'])
        receipt_layers=StockLayer.objects.filter(receipt=receipt)
        require(sum((l.quantity for l in receipt_layers),ZERO)==receipt.quantity,'Allocate landed costs before stock is consumed or transferred.')
        extra=dec(p.get('totalCost'),positive=True);left=extra
        values=list(receipt_layers)
        for i,l in enumerate(values):
            part=left if i==len(values)-1 else money(extra*l.quantity/receipt.quantity);l.value+=part;l.save();left-=part
        entry.quantity=ZERO;entry.value=extra;entry.reference=receipt
        financial_stock(entry,ZERO,extra,user,'2300')
    elif kind in {'receipt','journal-in'}:
        total=dec(p.get('totalCost'),positive=qty>0)
        require(not serial or not StockLayer.objects.filter(product=product,serial=serial).exists(),'Serial already exists; use the transfer/job-work workflow for existing serials.')
        StockLayer.objects.create(receipt=entry,origin_receipt=entry,product=product,godown=godown,date=when,batch=batch,serial=serial,expiry=expiry,quantity=qty,value=total)
        entry.value=total;financial_stock(entry,qty,total,user,'2300' if kind=='receipt' else '6100')
    else:
        if kind=='purchase-return':
            original=reference(StockEntry,p.get('reference'),product=product,kind='receipt')
            require(original.date<=when,'Return date precedes the original receipt.')
            entry.reference=original
            layers=layers.filter(Q(origin_receipt=original)|Q(receipt=original))
        rows=list(layers.order_by('date','pk'));available=sum((l.quantity for l in rows),ZERO)
        require(available>=qty,'Insufficient stock in this godown/batch/serial. Negative stock is blocked.')

        # Average cost applies to the selected stock pool; FIFO consumes oldest layers.
        pool_value=sum((l.value for l in rows),ZERO);remaining=qty;cost=ZERO
        slices=[]
        for layer in rows:
            if remaining<=0:break
            n=min(remaining,layer.quantity)
            value=layer.value if n==layer.quantity else money(layer.value*n/layer.quantity)
            slices.append((layer,n,value));cost+=value;remaining-=n
        if product.valuation=='average' and qty:
            desired=pool_value if qty==available else money(pool_value*qty/available)
            # Revalue remaining layers to the pooled moving average before consumption.
            left_value=pool_value
            for i,l in enumerate(rows):
                l.value=left_value if i==len(rows)-1 else money(pool_value*l.quantity/available);left_value-=l.value;l.save()
            cost=ZERO;slices=[];remaining=qty
            for l in rows:
                if remaining<=0:break
                n=min(remaining,l.quantity);v=l.value if n==l.quantity else money(l.value*n/l.quantity);slices.append((l,n,v));remaining-=n;cost+=v
            # Any cent difference stays in the last consumed slice.
            if slices:
                l,n,v=slices[-1];slices[-1]=(l,n,v+desired-cost);cost=desired
        require(kind!='delivery' or all(not l.expiry or l.expiry>=when for l,n,v in slices),'Expired stock cannot be dispatched.')
        revenue=ZERO
        if kind=='delivery':
            if p.get('netRevenue') not in (None,''):revenue=dec(p['netRevenue'])
            elif order:
                require(order.currency==book.currency,'Enter net selling value converted to the company currency for foreign orders.')
                revenue=money(qty*order.unit_price*(Decimal('1')-order.discount/100))
            else:
                customer=reference(Party,p['customer'],kind='customer') if p.get('customer') else None
                prices=StockPrice.objects.filter(product=product,currency=book.currency,start_date__lte=when,end_date__gte=when)
                price=prices.filter(customer=customer).first() if customer else None
                price=price or prices.filter(customer__isnull=True).first()
                require(price is not None,'Enter net selling value or configure a current price list.')
                revenue=money(qty*price.price*(Decimal('1')-price.discount/100))
        left_revenue=revenue
        for i,(layer,n,value) in enumerate(slices):
            portion=left_revenue if i==len(slices)-1 else money(revenue*n/qty);left_revenue-=portion
            layer.quantity-=n;layer.value-=value;layer.save()
            StockConsumption.objects.create(entry=entry,layer=layer,quantity=n,value=value,revenue=portion)
            if destination:StockLayer.objects.create(receipt=entry,origin_receipt=layer.origin_receipt or layer.receipt,product=product,godown=destination,date=layer.date,batch=layer.batch,serial=layer.serial,expiry=layer.expiry,quantity=n,value=value)
        entry.value=cost;entry.revenue=revenue
        if not destination:financial_stock(entry,-qty,-cost,user,'5100' if kind=='delivery' else '2300' if kind=='purchase-return' else '6100')
    entry.snapshot=[{'item':l.product.name,'unit':l.product.unit.name,'godown':l.godown.name,'jobWorker':l.godown.job_worker,'batch':l.batch,'serial':l.serial,'received':str(l.date),'expiry':str(l.expiry) if l.expiry else '', 'quantity':str(l.quantity),'value':str(l.value)} for l in StockLayer.objects.filter(product=product,quantity__gt=0).select_related('product__unit','godown')]
    product.last_date=when;product.save(update_fields=['last_date']);entry.save()
    return entry


def save_stock_order(p):
    require(p.get('kind') in {'purchase','sale'},'Choose purchase or sales order.')
    date,required=day(p.get('date')),day(p.get('requiredDate'))
    require(required>=date,'Required date precedes order date.')
    discount=dec(p.get('discount','0'),4);require(discount<=100,'Discount cannot exceed 100%.')
    currency=text(p.get('currency'),3);require(currency.isalpha() and currency.isupper(),'Enter a three-letter currency.')
    obj=reference(StockOrder,p['id'],kind=p['kind']) if p.get('id') else StockOrder()
    require(not obj.pk or not StockEntry.objects.filter(order=obj).exists(),'A fulfilled order must retain its history. Cancel the remaining order instead.')
    values=dict(kind=p['kind'],number=text(p.get('number'),80),date=date,required_date=required,party=reference(Party,p.get('party'),kind='supplier' if p['kind']=='purchase' else 'customer'),product=reference(StockProduct,p.get('product')),quantity=dec(p.get('quantity'),6,True),unit_price=dec(p.get('unitPrice'),6),discount=discount,currency=currency)
    for k,v in values.items():setattr(obj,k,v)
    obj.save()
    return obj
