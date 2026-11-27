"""Sales-tab order entry uses the AccountERP inventory order ledger."""
from django.db import transaction, IntegrityError
from django.db.models import Sum
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from erp.operational_policy import authorize
from .api import AccountingAPIView
from .scope import company_id
from .models import Book, Party
from .stock_models import StockProduct, StockOrder, StockMaster
from .stock_api import save_stock_order
from .services import require

class SalesOrders(AccountingAPIView):
    order_kind="sale"
    party_kind="customer"
    def check_access(self,request):
        authorize(request.user,'invoice')
        require(company_id()==1,'Dashboard Sales belongs to the original ERP company.')

    def get(self,request):
        book=Book.objects.first()
        require(book is not None,'Configure AccountERP before entering a sales order.')
        orders=[]
        for order in StockOrder.objects.filter(kind=self.order_kind).select_related('product__unit','party').order_by('-date','-pk'):
            completed=order.stockentry_set.aggregate(q=Sum('quantity'))['q'] or 0
            orders.append({'id':order.pk,'number':order.number,'date':str(order.date),'requiredDate':str(order.required_date),'customer':order.party.name,'item':order.product.name,'unit':order.product.unit.name,'quantity':str(order.quantity),'unitPrice':str(order.unit_price),'discount':str(order.discount),'currency':order.currency,'completed':str(completed),'cancelled':order.cancelled})
        from erp.models import FinishedStockItem
        products=[{'id':str(p.pk),'name':p.name,'unit':p.unit.name} for p in StockProduct.objects.select_related('unit').order_by('name')]
        linked=set(StockProduct.objects.exclude(source_reference='').values_list('source_reference',flat=True))
        products.extend({'id':'finished:'+p.pk,'name':p.name,'unit':p.unit} for p in FinishedStockItem.objects.order_by('name','pk') if 'finished:'+p.pk not in linked)
        return Response({'currency':book.currency,'products':products,'customers':list(Party.objects.filter(kind=self.party_kind).order_by('name').values('id','name')),'orders':orders})

    @transaction.atomic
    def post(self,request):
        require(Book.objects.select_for_update().first() is not None,'Configure AccountERP first.')
        require(not request.data.get('id'),'Edit existing orders in AccountERP inventory.')
        payload={**request.data,'kind':self.order_kind}
        source=str(payload.get('product',''))
        if source.startswith('finished:'):
            from erp.models import FinishedStockItem
            from hashlib import sha256
            item=FinishedStockItem.objects.filter(pk=source[len('finished:'):]).first()
            require(item is not None,'Select an existing finished-goods item.')
            matches=list(StockProduct.objects.filter(source_reference=source))
            require(len(matches)<=1,'Multiple AccountERP items link to this finished good. Correct their source references first.')
            if matches:
                product=matches[0]
                require(product.unit.name==item.unit,'The linked item unit differs from ERP inventory. Correct the item mapping first.')
            else:
                unit,_=StockMaster.objects.get_or_create(kind='unit',name=item.unit)
                sku='ERP-FG-'+sha256(source.encode()).hexdigest()[:32]
                require(not StockProduct.objects.filter(sku=sku).exists(),'An item SKU conflicts with this ERP mapping. Correct it in AccountERP.')
                product=StockProduct.objects.create(name=item.name,sku=sku,unit=unit,source_reference=source)
            payload['product']=product.pk
        try:order=save_stock_order(payload)
        except IntegrityError:raise ValidationError('This order number already exists. Refresh the order list before retrying.')
        return Response({'id':order.pk,'number':order.number},status=201)


class PurchaseOrders(SalesOrders):
    order_kind='purchase'
    party_kind='supplier'

    def check_access(self,request):
        from rest_framework.exceptions import PermissionDenied
        permission='erp.add_purchaseorder' if request.method=='POST' else 'erp.view_purchaseorder'
        if not request.user.is_authenticated or not request.user.is_active or not request.user.has_perm(permission):
            raise PermissionDenied('Your account cannot perform this purchase order action.')
        require(company_id()==1,'Dashboard purchases belong to the original ERP company.')
