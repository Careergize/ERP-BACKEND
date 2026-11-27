from .scope import ScopedManager, company_id, scoped_key
from django.conf import settings
from django.db import models
from django.core.validators import MaxValueValidator
from django.db.models.functions import Lower


class AppendOnlyQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValueError('Posted accounting rows are append-only; use a reversing command.')

    def delete(self):
        raise ValueError('Posted accounting rows cannot be deleted.')


class AppendOnlyRow(models.Model):
    objects = ScopedManager.from_queryset(AppendOnlyQuerySet)()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValueError('Accounting evidence is immutable.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('Accounting evidence cannot be deleted.')


class Book(models.Model):
    id = models.BigAutoField(primary_key=True)
    objects = ScopedManager()
    all_objects = models.Manager()
    company = models.CharField(max_length=200)
    currency = models.CharField(max_length=3)
    start_date = models.DateField()
    fiscal_month = models.PositiveSmallIntegerField(default=1)
    closed_through = models.DateField(null=True, blank=True)
    valuation = models.CharField(max_length=20, default='weighted-average')
    led_account = models.CharField(max_length=30, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)


class AccountGroup(models.Model):
    company = models.ForeignKey(Book, default=company_id, null=True, on_delete=models.PROTECT)
    objects = ScopedManager()
    all_objects = models.Manager()
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=12, choices=[(v, v) for v in ['asset', 'liability', 'equity', 'income', 'expense']])
    parent = models.ForeignKey('self', null=True, blank=True, related_name='children', on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(Lower('name'), 'company', name='accounting_group_name_unique')]


class CostCategory(models.Model):
    company = models.ForeignKey(Book, default=company_id, null=True, on_delete=models.PROTECT)
    objects = ScopedManager()
    all_objects = models.Manager()
    name = models.CharField(max_length=150)

    class Meta:
        constraints = [models.UniqueConstraint(Lower('name'), 'company', name='accounting_cost_category_unique')]


class Currency(models.Model):
    code = models.CharField(max_length=3, primary_key=True)
    name = models.CharField(max_length=100)
    symbol = models.CharField(max_length=12, blank=True)
    decimal_places = models.PositiveSmallIntegerField(default=2, validators=[MaxValueValidator(6)])
    show_in_millions = models.BooleanField(default=False)
    suffix_symbol = models.BooleanField(default=False)
    space_between = models.BooleanField(default=False)
    decimal_word = models.CharField(max_length=100, blank=True)
    words_decimal_places = models.PositiveSmallIntegerField(default=2, validators=[MaxValueValidator(6)])



class VoucherType(models.Model):
    company = models.ForeignKey(Book, default=company_id, null=True, on_delete=models.PROTECT)
    objects = ScopedManager()
    all_objects = models.Manager()
    name = models.CharField(max_length=100)
    base_kind = models.CharField(max_length=25)
    numbering = models.CharField(max_length=10,default='manual')
    prefix = models.CharField(max_length=20,blank=True)
    next_number = models.PositiveBigIntegerField(default=1)
    padding = models.PositiveSmallIntegerField(default=4)

    class Meta:
        constraints = [models.UniqueConstraint(Lower('name'), 'company', name='accounting_voucher_type_unique')]


class Account(models.Model):
    company = models.ForeignKey(Book, default=company_id, null=True, on_delete=models.PROTECT)
    objects = ScopedManager()
    all_objects = models.Manager()
    pnl_section = models.CharField(max_length=24, blank=True, default='', choices=[('', 'Unclassified'), ('sales','Sales'), ('cost_of_sales','Cost of goods sold'), ('direct_expense','Direct expenses'), ('indirect_expense','Indirect expenses'), ('other_income','Indirect income')])
    code = models.CharField(max_length=30, primary_key=True)
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=12, choices=[(v, v) for v in ['asset', 'liability', 'equity', 'income', 'expense']])
    cash = models.BooleanField(default=False)
    is_current = models.BooleanField(default=False)
    control = models.BooleanField(default=False)
    group = models.ForeignKey(AccountGroup, null=True, blank=True, on_delete=models.PROTECT, related_name='accounts')


    def save(self, *args, **kwargs):
        if self._state.adding:
            self.code = scoped_key(self.code)
        return super().save(*args, **kwargs)


class Party(models.Model):
    company = models.ForeignKey(Book, default=company_id, null=True, on_delete=models.PROTECT)
    objects = ScopedManager()
    all_objects = models.Manager()
    gstin = models.CharField(max_length=15,blank=True)
    tax_registration = models.CharField(max_length=50,blank=True)
    contact = models.CharField(max_length=200,blank=True)
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=10, choices=[('customer', 'Customer'), ('supplier', 'Supplier')])
    source = models.CharField(max_length=100, unique=True, null=True)
    group = models.ForeignKey(AccountGroup, null=True, blank=True, on_delete=models.PROTECT, related_name='parties')


    def save(self, *args, **kwargs):
        if self._state.adding:
            self.source = scoped_key(self.source)
        return super().save(*args, **kwargs)


class Document(models.Model):
    company = models.ForeignKey(Book, default=company_id, on_delete=models.PROTECT)
    all_objects = models.Manager()
    class PurchaseMethod(models.TextChoices):
        CASH = 'cash', 'Cash'
        BANK_TRANSFER = 'bank-transfer', 'Bank transfer'
        CHEQUE = 'cheque', 'Cheque'
        MOBILE_MONEY = 'mobile-money', 'Mobile money'
        OTHER = 'other', 'Other'

    class ReceiptMode(models.TextChoices):
        ADVANCE = 'advance', 'Advance'
        AGAINST_REF = 'against-ref', 'Against Ref'
        NEW_REF = 'new-ref', 'New Ref'
        ON_ACCOUNT = 'on-account', 'On Account'

    objects = ScopedManager.from_queryset(AppendOnlyQuerySet)()
    command = models.UUIDField(unique=True)
    digest = models.CharField(max_length=64)
    source = models.CharField(max_length=180, null=True)
    kind = models.CharField(max_length=25)
    number = models.CharField(max_length=80)
    date = models.DateField()
    party = models.ForeignKey(Party, null=True, on_delete=models.PROTECT)
    currency = models.CharField(max_length=3)
    fx = models.DecimalField(max_digits=24, decimal_places=8, default=1)
    purchase_order = models.ForeignKey('StockOrder',null=True,blank=True,on_delete=models.PROTECT,related_name='bills')
    entry_mode = models.CharField(max_length=12,blank=True)
    external_number = models.CharField(max_length=80,blank=True)
    external_date = models.DateField(null=True,blank=True)
    salesperson = models.CharField(max_length=200,blank=True)
    due_date = models.DateField(null=True, blank=True)
    annual_interest_rate = models.DecimalField(max_digits=9, decimal_places=4, default=0)
    adjustment_of = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='adjustments')
    cost_centre = models.ForeignKey('CostCentre', null=True, blank=True, on_delete=models.PROTECT)
    total = models.DecimalField(max_digits=24, decimal_places=2)
    notes = models.TextField(blank=True)
    cash_class = models.CharField(max_length=15, default='operating')
    trade_payment = models.CharField(max_length=6, choices=[('cash', 'Cash'), ('credit', 'Credit')], blank=True, default='')
    receipt_mode = models.CharField(max_length=11, choices=ReceiptMode.choices, blank=True, default='')
    purchase_method = models.CharField(max_length=14, choices=PurchaseMethod.choices, blank=True, default='')
    voucher_type = models.ForeignKey(VoucherType, null=True, blank=True, on_delete=models.PROTECT)
    cost_category = models.ForeignKey(CostCategory, null=True, blank=True, on_delete=models.PROTECT)
    reversal_of = models.OneToOneField('self', null=True, on_delete=models.PROTECT, related_name='reversal')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['date', 'id']
        constraints = [models.UniqueConstraint(fields=['company','number'],name='accounting_company_number'), models.UniqueConstraint(fields=['company','source'],name='accounting_company_source')]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exclude(total=0).exists():
            raise ValueError('Posted documents are immutable; use a reversal.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('Posted documents cannot be deleted.')


class DocumentLine(models.Model):
    objects = ScopedManager()
    tax_components = models.JSONField(default=list)
    original_line = models.ForeignKey('self',null=True,blank=True,on_delete=models.PROTECT,related_name='return_lines')
    document = models.ForeignKey(Document, related_name='items', on_delete=models.PROTECT)
    item = models.CharField(max_length=120, blank=True)
    description = models.CharField(max_length=250)
    quantity = models.DecimalField(max_digits=24, decimal_places=6)
    unit = models.CharField(max_length=30, blank=True)
    original_price = models.DecimalField(max_digits=24,decimal_places=6,default=0)
    discount_rate = models.DecimalField(max_digits=7,decimal_places=4,default=0)
    price = models.DecimalField(max_digits=24, decimal_places=6)
    net = models.DecimalField(max_digits=24, decimal_places=2)
    tax = models.DecimalField(max_digits=24, decimal_places=2, default=0)
    category = models.ForeignKey(Account, null=True, on_delete=models.PROTECT)


class JournalLine(AppendOnlyRow):
    document = models.ForeignKey(Document, related_name='journal', on_delete=models.PROTECT)
    account = models.ForeignKey(Account, on_delete=models.PROTECT)
    party = models.ForeignKey(Party, null=True, on_delete=models.PROTECT)
    debit = models.DecimalField(max_digits=24, decimal_places=2, default=0)
    credit = models.DecimalField(max_digits=24, decimal_places=2, default=0)
    foreign_amount = models.DecimalField(max_digits=24, decimal_places=2, default=0)

    class Meta:
        constraints = [models.CheckConstraint(condition=(models.Q(debit__gt=0, credit=0) | models.Q(credit__gt=0, debit=0)), name='accounting_one_side_positive')]


class Allocation(AppendOnlyRow):
    payment = models.ForeignKey(Document, related_name='allocations', on_delete=models.PROTECT)
    bill = models.ForeignKey(Document, related_name='settlements', on_delete=models.PROTECT)
    item_line = models.ForeignKey(DocumentLine, null=True, on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=24, decimal_places=2)
    date = models.DateField(null=True)
    recorded_document = models.ForeignKey(Document, null=True, on_delete=models.PROTECT, related_name='allocation_commands')

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name='accounting_allocation_positive')]


class CostAssignment(AppendOnlyRow):
    """Evidence for a balanced customer expense reclassification."""
    document = models.OneToOneField(Document, related_name='cost_assignment', on_delete=models.PROTECT)
    source_line = models.ForeignKey(JournalLine, related_name='cost_assignments', on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=24, decimal_places=2)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name='accounting_assignment_positive')]


class StockValue(models.Model):
    company = models.ForeignKey(Book, default=company_id, on_delete=models.PROTECT)
    objects = ScopedManager()
    all_objects = models.Manager()
    # Valuation identity includes physical namespace and exact unit.
    item = models.CharField(max_length=120, primary_key=True)
    unit = models.CharField(max_length=30)
    quantity = models.DecimalField(max_digits=24, decimal_places=6, default=0)
    value = models.DecimalField(max_digits=24, decimal_places=2, default=0)
    last_date = models.DateField()


    def save(self, *args, **kwargs):
        if self._state.adding:
            self.item = scoped_key(self.item)
        return super().save(*args, **kwargs)


class ValueMovement(AppendOnlyRow):
    document = models.ForeignKey(Document, related_name='valuations', on_delete=models.PROTECT)
    stock = models.ForeignKey(StockValue, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=24, decimal_places=6)
    value = models.DecimalField(max_digits=24, decimal_places=2)


class PostingEvent(models.Model):
    company = models.ForeignKey(Book, default=company_id, on_delete=models.PROTECT)
    objects = ScopedManager()
    all_objects = models.Manager()
    source = models.CharField(max_length=180, primary_key=True)
    payload = models.JSONField()
    document = models.OneToOneField(Document, null=True, on_delete=models.PROTECT)
    error = models.TextField(blank=True)
    cancelled = models.BooleanField(default=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if self._state.adding:
            self.source = scoped_key(self.source)
        return super().save(*args, **kwargs)



class CompanyMember(models.Model):
    company = models.ForeignKey(Book, on_delete=models.CASCADE, related_name='members')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    can_write = models.BooleanField(default=False)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['company','user'], name='accounting_company_member')]


class CostCentre(models.Model):
    company = models.ForeignKey(Book, default=company_id, on_delete=models.PROTECT)
    objects = ScopedManager()
    name = models.CharField(max_length=150)
    category = models.ForeignKey(CostCategory, on_delete=models.PROTECT)
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['company','name'], name='accounting_centre_name')]


class Budget(models.Model):
    company = models.ForeignKey(Book, default=company_id, on_delete=models.PROTECT)
    objects = ScopedManager()
    name = models.CharField(max_length=150)
    start_date = models.DateField()
    end_date = models.DateField()
    account = models.ForeignKey(Account, on_delete=models.PROTECT)
    cost_centre = models.ForeignKey(CostCentre, null=True, blank=True, on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=24, decimal_places=2)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

from .stock_models import StockMaster, StockProduct, StockOrder, StockEntry, StockLayer, StockConsumption, StockPrice, SupplierQuote

from .bank_models import BankProfile, BankStatement, BankTransaction, BankReconciliation, BankReconcileLink, ChequeBook, BankCheque, BankDeposit, BankDepositLine, BankPaymentInstruction


class VoucherSequence(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    kind=models.CharField(max_length=25)
    next_number=models.PositiveBigIntegerField(default=1)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['company','kind'],name='accounting_voucher_sequence_kind')]


class VoucherSubmission(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    command=models.UUIDField(unique=True)
    digest=models.CharField(max_length=64)
    result=models.JSONField(default=dict)
    actor=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    created_at=models.DateTimeField(auto_now_add=True)
