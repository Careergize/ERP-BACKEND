from django.db import models
from django.conf import settings
from .models import Book, Party, Document, AppendOnlyQuerySet
from .scope import company_id, ScopedManager


class StockMaster(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    kind=models.CharField(max_length=12,choices=[('group','Group'),('category','Category'),('unit','Unit'),('godown','Godown')])
    name=models.CharField(max_length=150)
    parent=models.ForeignKey('self',null=True,blank=True,on_delete=models.PROTECT)
    job_worker=models.CharField(max_length=200,blank=True)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['company','kind','name'],name='accounting_stock_master_name')]


class StockProduct(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    name=models.CharField(max_length=200)
    sku=models.CharField(max_length=100)
    group=models.ForeignKey(StockMaster,null=True,blank=True,on_delete=models.PROTECT,related_name='+')
    category=models.ForeignKey(StockMaster,null=True,blank=True,on_delete=models.PROTECT,related_name='+')
    unit=models.ForeignKey(StockMaster,on_delete=models.PROTECT,related_name='+')
    valuation=models.CharField(max_length=10,default='average',choices=[('average','Average'),('fifo','FIFO')])
    reorder=models.DecimalField(max_digits=24,decimal_places=6,default=0)
    serialised=models.BooleanField(default=False)
    batch_required=models.BooleanField(default=False)
    source_reference=models.CharField(max_length=150,blank=True)
    last_date=models.DateField(null=True)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['company','sku'],name='accounting_stock_sku')]


class StockOrder(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    kind=models.CharField(max_length=8,choices=[('purchase','Purchase'),('sale','Sale')])
    number=models.CharField(max_length=80)
    date=models.DateField()
    required_date=models.DateField()
    party=models.ForeignKey(Party,on_delete=models.PROTECT)
    product=models.ForeignKey(StockProduct,on_delete=models.PROTECT)
    quantity=models.DecimalField(max_digits=24,decimal_places=6)
    unit_price=models.DecimalField(max_digits=24,decimal_places=6)
    discount=models.DecimalField(max_digits=7,decimal_places=4,default=0)
    currency=models.CharField(max_length=3)
    cancelled=models.BooleanField(default=False)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['company','number'],name='accounting_stock_order_number')]


class StockEntry(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager.from_queryset(AppendOnlyQuerySet)()
    command=models.UUIDField(unique=True)
    digest=models.CharField(max_length=64)
    snapshot=models.JSONField(default=list)
    kind=models.CharField(max_length=20)
    number=models.CharField(max_length=80)
    date=models.DateField()
    product=models.ForeignKey(StockProduct,on_delete=models.PROTECT)
    godown=models.ForeignKey(StockMaster,on_delete=models.PROTECT,related_name='+')
    destination=models.ForeignKey(StockMaster,null=True,on_delete=models.PROTECT,related_name='+')
    quantity=models.DecimalField(max_digits=24,decimal_places=6)
    value=models.DecimalField(max_digits=24,decimal_places=2)
    revenue=models.DecimalField(max_digits=24,decimal_places=2,default=0)
    batch=models.CharField(max_length=100,blank=True)
    serial=models.CharField(max_length=150,blank=True)
    expiry=models.DateField(null=True)
    order=models.ForeignKey(StockOrder,null=True,on_delete=models.PROTECT)
    reference=models.ForeignKey('self',null=True,on_delete=models.PROTECT)
    notes=models.TextField(blank=True)
    document=models.ForeignKey(Document,null=True,on_delete=models.PROTECT)
    voucher=models.ForeignKey(Document,null=True,on_delete=models.PROTECT,related_name='stock_entries')
    invoice_line=models.ForeignKey('accounting.DocumentLine',null=True,on_delete=models.PROTECT,related_name='stock_entries')
    actor=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['company','number'],name='accounting_stock_entry_number')]


class StockLayer(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    origin_receipt=models.ForeignKey(StockEntry,null=True,on_delete=models.PROTECT,related_name='+')
    receipt=models.ForeignKey(StockEntry,on_delete=models.PROTECT)
    product=models.ForeignKey(StockProduct,on_delete=models.PROTECT)
    godown=models.ForeignKey(StockMaster,on_delete=models.PROTECT)
    date=models.DateField()
    batch=models.CharField(max_length=100,blank=True)
    serial=models.CharField(max_length=150,blank=True)
    expiry=models.DateField(null=True)
    quantity=models.DecimalField(max_digits=24,decimal_places=6)
    value=models.DecimalField(max_digits=24,decimal_places=2)


class StockConsumption(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager.from_queryset(AppendOnlyQuerySet)()
    entry=models.ForeignKey(StockEntry,on_delete=models.PROTECT,related_name='consumptions')
    layer=models.ForeignKey(StockLayer,on_delete=models.PROTECT)
    quantity=models.DecimalField(max_digits=24,decimal_places=6)
    value=models.DecimalField(max_digits=24,decimal_places=2)
    revenue=models.DecimalField(max_digits=24,decimal_places=2,default=0)


class StockPrice(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    product=models.ForeignKey(StockProduct,on_delete=models.PROTECT)
    customer=models.ForeignKey(Party,null=True,blank=True,on_delete=models.PROTECT)
    start_date=models.DateField()
    end_date=models.DateField()
    currency=models.CharField(max_length=3)
    price=models.DecimalField(max_digits=24,decimal_places=6)
    discount=models.DecimalField(max_digits=7,decimal_places=4,default=0)


class SupplierQuote(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    number=models.CharField(max_length=80)
    date=models.DateField()
    valid_until=models.DateField()
    supplier=models.ForeignKey(Party,on_delete=models.PROTECT)
    product=models.ForeignKey(StockProduct,on_delete=models.PROTECT)
    quantity=models.DecimalField(max_digits=24,decimal_places=6)
    price=models.DecimalField(max_digits=24,decimal_places=6)
    discount=models.DecimalField(max_digits=7,decimal_places=4,default=0)
    currency=models.CharField(max_length=3)
    status=models.CharField(max_length=12,default='draft')
    order=models.OneToOneField(StockOrder,null=True,blank=True,on_delete=models.PROTECT)
    history=models.JSONField(default=list)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['company','number'],name='accounting_supplier_quote_number')]
