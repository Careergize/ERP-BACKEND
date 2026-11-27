from django.conf import settings
from django.db import models
from .models import Book, Account, Document, JournalLine
from .scope import company_id, ScopedManager


class BankProfile(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    ledger=models.OneToOneField(Account,on_delete=models.PROTECT)
    kind=models.CharField(max_length=8,default='bank')
    bank_name=models.CharField(max_length=150,blank=True)
    country=models.CharField(max_length=60,blank=True)
    account_number=models.CharField(max_length=60,blank=True)
    branch=models.CharField(max_length=150,blank=True)
    routing_code=models.CharField(max_length=40,blank=True)
    provider=models.CharField(max_length=12,default='manual')
    cheque_layout=models.JSONField(default=dict)


class BankStatement(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    bank=models.ForeignKey(BankProfile,on_delete=models.PROTECT)
    name=models.CharField(max_length=150)
    digest=models.CharField(max_length=64)
    start=models.DateField()
    end=models.DateField()
    opening=models.DecimalField(max_digits=24,decimal_places=2)
    closing=models.DecimalField(max_digits=24,decimal_places=2)
    rows=models.JSONField(default=list)
    imported_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['bank','digest'],name='accounting_bank_statement_digest')]


class BankTransaction(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    bank=models.ForeignKey(BankProfile,on_delete=models.PROTECT)
    statement=models.ForeignKey(BankStatement,on_delete=models.PROTECT)
    fingerprint=models.CharField(max_length=64)
    date=models.DateField()
    description=models.CharField(max_length=500,blank=True)
    reference=models.CharField(max_length=150,blank=True)
    amount=models.DecimalField(max_digits=24,decimal_places=2)
    generated_document=models.OneToOneField(Document,null=True,on_delete=models.PROTECT)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['bank','fingerprint'],name='accounting_bank_transaction_fingerprint')]


class BankReconciliation(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    bank=models.ForeignKey(BankProfile,on_delete=models.PROTECT)
    bank_date=models.DateField()
    actor=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    notes=models.TextField(blank=True)
    active=models.BooleanField(default=True)
    cancelled_by=models.ForeignKey(settings.AUTH_USER_MODEL,null=True,on_delete=models.PROTECT,related_name='+')
    cancel_reason=models.TextField(blank=True)
    created_at=models.DateTimeField(auto_now_add=True)


class BankReconcileLink(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    reconciliation=models.ForeignKey(BankReconciliation,on_delete=models.PROTECT,related_name='links')
    transaction=models.ForeignKey(BankTransaction,null=True,on_delete=models.PROTECT)
    journal=models.ForeignKey(JournalLine,null=True,on_delete=models.PROTECT)
    active=models.BooleanField(default=True)
    class Meta:
        constraints=[
            models.CheckConstraint(condition=(models.Q(transaction__isnull=False,journal__isnull=True)|models.Q(transaction__isnull=True,journal__isnull=False)),name='accounting_bank_link_one_side'),
            models.UniqueConstraint(fields=['transaction'],condition=models.Q(active=True,transaction__isnull=False),name='accounting_bank_row_reconciled_once'),
            models.UniqueConstraint(fields=['journal'],condition=models.Q(active=True,journal__isnull=False),name='accounting_bank_journal_reconciled_once'),
        ]


class ChequeBook(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    bank=models.ForeignKey(BankProfile,on_delete=models.PROTECT)
    prefix=models.CharField(max_length=12,blank=True)
    first=models.PositiveBigIntegerField()
    last=models.PositiveBigIntegerField()
    next_number=models.PositiveBigIntegerField()


class BankCheque(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    bank=models.ForeignKey(BankProfile,on_delete=models.PROTECT)
    book=models.ForeignKey(ChequeBook,null=True,on_delete=models.PROTECT)
    journal=models.OneToOneField(JournalLine,on_delete=models.PROTECT)
    number=models.CharField(max_length=40)
    direction=models.CharField(max_length=8,default='outgoing')
    date=models.DateField()
    payee=models.CharField(max_length=200)
    amount=models.DecimalField(max_digits=24,decimal_places=2)
    status=models.CharField(max_length=15,default='issued')
    confirmation=models.CharField(max_length=200,blank=True)
    print_count=models.PositiveIntegerField(default=0)
    actor=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['bank','number','direction'],name='accounting_bank_cheque_number')]


class BankDeposit(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    bank=models.ForeignKey(BankProfile,on_delete=models.PROTECT)
    number=models.CharField(max_length=60)
    date=models.DateField()
    notes=models.TextField(blank=True)
    amount=models.DecimalField(max_digits=24,decimal_places=2)
    actor=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    cancelled=models.BooleanField(default=False)
    class Meta:
        constraints=[models.UniqueConstraint(fields=['company','number'],name='accounting_bank_deposit_number')]


class BankDepositLine(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    deposit=models.ForeignKey(BankDeposit,on_delete=models.PROTECT,related_name='lines')
    journal=models.ForeignKey(JournalLine,on_delete=models.PROTECT)


class BankPaymentInstruction(models.Model):
    company=models.ForeignKey(Book,default=company_id,on_delete=models.PROTECT)
    objects=ScopedManager()
    bank=models.ForeignKey(BankProfile,on_delete=models.PROTECT)
    journal=models.OneToOneField(JournalLine,on_delete=models.PROTECT)
    payee=models.CharField(max_length=200)
    beneficiary_account=models.CharField(max_length=60)
    beneficiary_bank=models.CharField(max_length=150,blank=True)
    routing_code=models.CharField(max_length=40,blank=True)
    reference=models.CharField(max_length=100)
    amount=models.DecimalField(max_digits=24,decimal_places=2)
    status=models.CharField(max_length=12,default='prepared')
    confirmation=models.CharField(max_length=200,blank=True)
    history=models.JSONField(default=list)
    actor=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
