from collections import defaultdict
from decimal import Decimal
import re
from django.db import transaction
from rest_framework.response import Response
from .api import AccountingAPIView
from .models import Book, Party, Document
from .stock_models import SupplierQuote, StockOrder, StockEntry, StockProduct
from .stock_api import reference
from .services import text, day, dec, require, ZERO, outstanding
from .views import access, master_group


class PurchaseWorkspace(AccountingAPIView):
    def get(self,request):
        access(request.user)
        start,end=day(request.query_params.get('start')),day(request.query_params.get('end'))
        require(start<=end,'Select a valid report period.')
        suppliers=list(Party.objects.filter(kind='supplier').values('id','name','gstin','tax_registration','contact','group_id'))
        quotes=[]
        for q in SupplierQuote.objects.select_related('supplier','product'):
            quotes.append({'id':q.pk,'number':q.number,'date':str(q.date),'validUntil':str(q.valid_until),'supplier':q.supplier.name,'item':q.product.name,'quantity':str(q.quantity),'price':str(q.price),'discount':str(q.discount),'currency':q.currency,'status':q.status,'order':q.order_id,'history':q.history})
        history=[];totals=defaultdict(lambda:[ZERO,ZERO,ZERO]);supplier_totals=defaultdict(lambda:[ZERO,ZERO]);supplier_refs=defaultdict(set);item_refs=defaultdict(set)
        docs=Document.objects.filter(kind__in=['bill','debit-note','reverse'],date__range=(start,end)).select_related('party','reversal_of').prefetch_related('items')
        for d in docs:
            original=d.reversal_of if d.kind=='reverse' else d
            if original.kind not in {'bill','debit-note'}:continue
            sign=(-1 if original.kind=='debit-note' else 1)*(-1 if d.kind=='reverse' else 1)
            for line in original.items.all():
                supplier=original.party
                row={'date':str(d.date),'document':d.number,'supplier':supplier.name if supplier else '', 'gstin':supplier.gstin if supplier else '', 'item':line.description,'itemId':line.item,'unit':line.unit,'quantity':str(line.quantity*sign),'unitPrice':str(line.price),'net':str(line.net*sign),'inputGST':str(line.tax*sign),'currency':d.currency,'baseNet':str(line.net*d.fx*sign),'baseInputGST':str(line.tax*d.fx*sign)}
                history.append(row)
                k=(row['itemId'],row['item'],line.unit,d.currency);v=totals[k];v[0]+=line.quantity*sign;v[1]+=line.net*sign;v[2]+=line.tax*sign;item_refs[k].add(d.pk)
                supplier_key=(supplier.pk if supplier else None,supplier.name if supplier else '',d.currency);v=supplier_totals[supplier_key];v[0]+=line.net*sign;v[1]+=line.tax*sign;supplier_refs[supplier_key].add(d.pk)
        supplier_out=[]
        for d in Document.objects.filter(kind='bill',date__lte=end).select_related('party','reversal'):
            if hasattr(d,'reversal') and d.reversal.date<=end:continue
            n=outstanding(d,end)
            if n:supplier_out.append({'bill':d.number,'supplier':d.party.name,'date':str(d.date),'due':str(d.due_date or d.date),'currency':d.currency,'outstanding':str(n)})
        orders=[]
        for o in StockOrder.objects.filter(kind='purchase',date__lte=end).select_related('product__unit','party'):
            received=sum((e.quantity for e in StockEntry.objects.filter(order=o,kind='receipt',date__lte=end)),ZERO)
            billed=sum((l.quantity for d in o.bills.filter(kind='bill',date__lte=end).select_related('reversal') if not hasattr(d,'reversal') or d.reversal.date>end for l in d.items.all()),ZERO)
            orders.append({'id':o.pk,'number':o.number,'supplier':o.party.name,'supplierId':o.party_id,'item':o.product.name,'productId':o.product_id,'unit':o.product.unit.name,'quantity':str(o.quantity),'received':str(received),'billed':str(billed),'pendingReceipt':str(o.quantity-received),'pendingBill':str(received-billed),'unitPrice':str(o.unit_price),'discount':str(o.discount),'currency':o.currency,'requiredDate':str(o.required_date),'cancelled':o.cancelled})
        return Response({'suppliers':suppliers,'quotes':quotes,'orders':orders,'history':history,'supplierReport':[{'supplierId':k[0],'supplier':k[1],'currency':k[2],'net':str(v[0]),'inputGST':str(v[1]),'voucherIds':sorted(supplier_refs[k])} for k,v in supplier_totals.items()], 'itemReport':[{'itemId':k[0],'item':k[1],'unit':k[2],'currency':k[3],'quantity':str(v[0]),'net':str(v[1]),'inputGST':str(v[2]),'averagePrice':str(v[1]/v[0]) if v[0] else '0','voucherIds':sorted(item_refs[k])} for k,v in totals.items()],'outstanding':supplier_out,'inputGST':history,'payments':[__import__('accounting.reports',fromlist=['document_data']).document_data(d) for d in Document.objects.filter(kind='payment',party__kind='supplier',date__range=(start,end))]})

    @transaction.atomic
    def post(self,request):
        access(request.user,write=True)
        Book.objects.select_for_update().get()
        p=request.data
        if p.get('action')=='bill':
            from .services import post, money
            from .reports import document_data
            order=reference(StockOrder,p.get('order'),kind='purchase',cancelled=False)
            quantity=dec(p.get('quantity'),6,True)
            command={'kind':'bill','commandId':p.get('commandId'),'number':p.get('number'),'date':p.get('date'),'currency':order.currency,'fx':p.get('fx','1'),'party':order.party_id,'inventoryOrder':order.pk,'dueDate':p.get('dueDate') or p.get('date'),'notes':p.get('notes',''),'items':[{'description':order.product.name,'item':f'inventory:{order.product_id}','unit':order.product.unit.name,'quantity':str(quantity),'price':str(order.unit_price*(Decimal('1')-order.discount/100)),'tax':p.get('inputGST','0'),'account':'2300'}]}
            return Response(document_data(post(command,request.user)),status=201)
        if p.get('action')=='supplier':
            gstin=str(p.get('gstin','')).strip().upper()
            require(not gstin or bool(re.fullmatch(r'[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]',gstin)),'Enter a 15-character GSTIN, or leave it blank.')
            values=dict(name=text(p.get('name'),200),gstin=gstin,tax_registration=str(p.get('taxRegistration',''))[:50],contact=str(p.get('contact',''))[:200],group=master_group(p,'liability'))
            if p.get('id'):
                obj=reference(Party,p['id'],kind='supplier')
                for key,value in values.items():setattr(obj,key,value)
                obj.save()
            else: obj=Party.objects.create(kind='supplier',**values)
            return Response({'id':obj.pk},status=201)
        if p.get('action')=='quote':
            date,valid=day(p.get('date')),day(p.get('validUntil'));require(date<=valid,'Quotation validity precedes its date.')
            rate=dec(p.get('discount','0'),4);require(rate<=100,'Discount cannot exceed 100%.')
            currency=text(p.get('currency'),3);require(currency.isalpha() and currency.isupper(),'Enter a three-letter currency.')
            obj=SupplierQuote.objects.create(number=text(p.get('number'),80),date=date,valid_until=valid,supplier=reference(Party,p.get('supplier'),kind='supplier'),product=reference(StockProduct,p.get('product')),quantity=dec(p.get('quantity'),6,True),price=dec(p.get('price'),6),discount=rate,currency=currency,history=[{'status':'draft','actor':request.user.pk}])
            return Response({'id':obj.pk},status=201)
        require(p.get('action')=='quote-transition','Select a purchase action.')
        obj=reference(SupplierQuote,p.get('id'));target=p.get('status')
        allowed={'draft':{'requested'},'requested':{'received','rejected'},'received':{'approved','rejected'},'approved':{'ordered','rejected'}}
        require(target in allowed.get(obj.status,set()),'This quotation transition is not allowed.')
        if target in {'approved','ordered'}:access(request.user,admin=True)
        if target=='ordered':
            when=day(p.get('date'));require(obj.date<=when<=obj.valid_until,'Order date is outside quotation validity.')
            required=day(p.get('requiredDate'));require(required>=when,'Required date precedes order date.')
            order=StockOrder.objects.create(kind='purchase',number=text(p.get('number'),80),date=when,required_date=required,party=obj.supplier,product=obj.product,quantity=obj.quantity,unit_price=obj.price,discount=obj.discount,currency=obj.currency)
            obj.order=order
        obj.status=target;obj.history=[*obj.history,{'status':target,'actor':request.user.pk,'date':p.get('date')}];obj.save()
        return Response({'id':obj.pk,'order':obj.order_id})
