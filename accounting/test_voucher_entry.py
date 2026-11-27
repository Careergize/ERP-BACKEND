from uuid import uuid4
from decimal import Decimal
from rest_framework.test import APITestCase
from . import tests as baseline
from . import test_complete as workflow
from .models import Document, JournalLine, StockValue, VoucherSubmission, VoucherSequence, VoucherType
from .stock_models import StockEntry, StockOrder
from .services import outstanding


class VoucherEntryTests(APITestCase):
    setUp=baseline.AccountingTests.setUp
    master=baseline.AccountingTests.master
    command=baseline.AccountingTests.command
    stock=workflow.CompleteAccountingTests.stock
    stock_setup=workflow.CompleteAccountingTests.stock_setup

    def voucher(self,kind,**values):
        payload={'kind':kind,'commandId':str(uuid4()),'date':'2026-02-01','autoNumber':True,'mode':'accounting','currency':'UGX','fx':'1','narration':'Verified voucher entry',**values}
        return self.client.post('/api/accounting/voucher-entry/',payload,format='json')

    def item(self,product,godown,quantity='1',rate='100',**values):
        return {'product':product,'godown':godown,'quantity':quantity,'rate':rate,'discount':'0','taxRate':'18',**values}

    def purchase(self,product,godown):
        response=self.voucher('bill',mode='item',party=self.supplier,ledger='2300',items=[self.item(product,godown,'10','100')])
        self.assertEqual(response.status_code,201,response.data)
        return response

    def test_item_sale_updates_every_applicable_record_and_retry_is_idempotent(self):
        product,godown=self.stock_setup();purchase=self.purchase(product,godown)
        self.assertEqual(outstanding(Document.objects.get(pk=purchase.data['document'])),Decimal('1180'))
        command=str(uuid4())
        values={'mode':'item','party':self.customer,'ledger':'4100','items':[self.item(product,godown,'2','200')],'commandId':command}
        sale=self.voucher('invoice',**values);self.assertEqual(sale.status_code,201,sale.data)
        doc=Document.objects.get(pk=sale.data['document'])
        self.assertEqual(doc.total,Decimal('472'));self.assertEqual(outstanding(doc),Decimal('472'))
        stock=StockValue.objects.get();self.assertEqual(stock.quantity,Decimal('8'));self.assertEqual(stock.value,Decimal('800'))
        self.assertEqual(doc.journal.get(account_id='1300').debit,Decimal('472'))
        self.assertEqual(doc.journal.get(account_id='4100').credit,Decimal('400'))
        self.assertEqual(doc.journal.get(account_id='2200').credit,Decimal('72'))
        count=Document.objects.count();again=self.voucher('invoice',**values)
        self.assertEqual(again.status_code,201,again.data);self.assertEqual(again.data['document'],doc.pk)
        self.assertEqual(Document.objects.count(),count);stock.refresh_from_db();self.assertEqual(stock.quantity,Decimal('8'))
        reports=self.client.get('/api/accounting/mis/',{'start':'2026-02-01','end':'2026-02-28'}).data['reports']
        self.assertEqual(reports['Gross profit'][0]['grossProfit'],'200.00')
        self.assertEqual(reports['Net profit'][0]['netProfit'],'200.00')
        self.assertEqual(reports['Sales Register'][0]['document'],doc.pk)
        cash=self.voucher('receipt',party=self.customer,cashAccount='1100',amount='300',receiptMode='against-ref',allocations=[{'bill':doc.pk,'amount':'300'}])
        self.assertEqual(cash.status_code,201,cash.data);self.assertEqual(outstanding(doc),Decimal('172'))
        stock.refresh_from_db();self.assertEqual(stock.quantity,Decimal('8'))

    def test_stock_failure_rolls_back_invoice_tax_numbering_and_all_movements(self):
        product,godown=self.stock_setup();self.purchase(product,godown)
        before=Document.objects.count();entries=StockEntry.objects.count()
        response=self.voucher('invoice',mode='item',party=self.customer,items=[self.item(product,godown,'2','200'),self.item(product,godown,'20','200')])
        self.assertEqual(response.status_code,400,response.data)
        self.assertEqual(Document.objects.count(),before);self.assertEqual(StockEntry.objects.count(),entries)
        self.assertEqual(StockValue.objects.get().quantity,Decimal('10'))
        self.assertFalse(VoucherSequence.objects.filter(kind='invoice').exists())

    def test_cash_sale_and_credit_note_refund_restore_original_stock_cost(self):
        product,godown=self.stock_setup();self.purchase(product,godown)
        sale=self.voucher('invoice',mode='item',salePayment='cash',cashAccount='1100',items=[self.item(product,godown,'2','200')])
        self.assertEqual(sale.status_code,201,sale.data);doc=Document.objects.get(pk=sale.data['document'])
        self.assertEqual(outstanding(doc),0);self.assertIsNone(doc.party_id)
        self.assertEqual(doc.journal.get(account_id='1100').debit,Decimal('472'))
        note=self.voucher('credit-note',document=doc.pk,items=[{'originalLine':doc.items.get().pk,'quantity':'1'}])
        self.assertEqual(note.status_code,201,note.data)
        credit=Document.objects.get(pk=note.data['document'])
        self.assertEqual(credit.journal.get(account_id='1100').credit,Decimal('236'))
        self.assertEqual(StockValue.objects.get().quantity,Decimal('9'))
        self.assertEqual(StockValue.objects.get().value,Decimal('900'))
        self.assertEqual(credit.total,Decimal('236'))

    def test_purchase_debit_note_reduces_stock_input_tax_and_supplier_outstanding(self):
        product,godown=self.stock_setup();purchase=self.purchase(product,godown)
        doc=Document.objects.get(pk=purchase.data['document'])
        result=self.voucher('debit-note',document=doc.pk,items=[{'originalLine':doc.items.get().pk,'quantity':'3'}])
        self.assertEqual(result.status_code,201,result.data)
        self.assertEqual(StockValue.objects.get().quantity,Decimal('7'))
        self.assertEqual(StockValue.objects.get().value,Decimal('700'))
        self.assertEqual(outstanding(doc),Decimal('826'))
        note=Document.objects.get(pk=result.data['document']);self.assertEqual(note.journal.get(account_id='1500').credit,Decimal('54'))

    def test_accounting_invoice_does_not_move_stock_and_payment_posts_balanced_expense(self):
        product,godown=self.stock_setup();self.purchase(product,godown);before=StockEntry.objects.count()
        response=self.voucher('invoice',party=self.customer,ledger='4100',taxMode='none',items=[{'description':'Repair service','quantity':'1','rate':'500'}])
        self.assertEqual(response.status_code,201,response.data);self.assertEqual(StockEntry.objects.count(),before)
        response=self.voucher('payment',ledgerAccount='6100',cashAccount='1100',amount='5000',narration='Office rent payment')
        self.assertEqual(response.status_code,201,response.data)
        doc=Document.objects.get(pk=response.data['document'])
        self.assertEqual(doc.journal.get(account_id='6100').debit,Decimal('5000'))
        self.assertEqual(doc.journal.get(account_id='1100').credit,Decimal('5000'))
        self.assertEqual(StockEntry.objects.count(),before)

    def test_split_tax_and_discount_post_to_selected_ledgers(self):
        for code,name in [('2211','CGST'),('2212','SGST')]:
            result=self.client.post('/api/accounting/masters/accounts/',{'code':code,'name':name,'kind':'liability'},format='json');self.assertEqual(result.status_code,200,result.data)
        result=self.voucher('invoice',party=self.customer,ledger='4100',taxMode='split',taxLedger='2211',taxLedger2='2212',items=[{'description':'Samsung mobile','quantity':'1','rate':'25000','discount':'20','taxRate':'18'}])
        self.assertEqual(result.status_code,201,result.data);doc=Document.objects.get(pk=result.data['document'])
        self.assertEqual(doc.total,Decimal('23600'));self.assertEqual(doc.journal.get(account_id='2211').credit,Decimal('1800'));self.assertEqual(doc.journal.get(account_id='2212').credit,Decimal('1800'))
        self.assertEqual(doc.items.get().original_price,Decimal('25000'));self.assertEqual(doc.items.get().discount_rate,Decimal('20'))

    def test_supplier_payment_against_bill_updates_outstanding_without_stock_change(self):
        product,godown=self.stock_setup();bill=self.purchase(product,godown)
        result=self.voucher('payment',party=self.supplier,cashAccount='1100',amount='1000',allocations=[{'bill':bill.data['document'],'amount':'1000'}])
        self.assertEqual(result.status_code,201,result.data)
        self.assertEqual(outstanding(Document.objects.get(pk=bill.data['document'])),Decimal('180'))
        self.assertEqual(StockValue.objects.get().quantity,Decimal('10'))

    def test_custom_sales_ledger_is_in_gross_profit_and_notes_use_same_ledger(self):
        created=self.client.post('/api/accounting/masters/accounts/',{'code':'4311','name':'Service Sales','kind':'income'},format='json')
        self.assertEqual(created.status_code,200,created.data)
        sale=self.voucher('invoice',party=self.customer,ledger='4311',items=[{'description':'Service','quantity':'1','rate':'100'}]);self.assertEqual(sale.status_code,201,sale.data)
        report=self.client.get('/api/accounting/mis/',{'start':'2026-02-01','end':'2026-02-28'}).data
        self.assertEqual(report['reports']['Gross profit'][0]['grossProfit'],'100.00')
        doc=Document.objects.get(pk=sale.data['document'])
        note=self.voucher('credit-note',document=doc.pk,items=[{'originalLine':doc.items.get().pk,'quantity':'1'}]);self.assertEqual(note.status_code,201,note.data)
        self.assertEqual(Document.objects.get(pk=note.data['document']).journal.get(account_id='4311').debit,Decimal('100'))

    def test_linked_delivery_receipt_notes_do_not_move_stock_twice(self):
        product,godown=self.stock_setup()
        receipt=self.voucher('receipt-note',items=[self.item(product,godown,'10','100')]);self.assertEqual(receipt.status_code,201,receipt.data)
        purchased=self.voucher('bill',mode='item',party=self.supplier,items=[self.item(product,godown,'10','100',stockReference=receipt.data['stockEntries'][0])]);self.assertEqual(purchased.status_code,201,purchased.data)
        self.assertEqual(StockValue.objects.get().quantity,Decimal('10'))
        delivery=self.voucher('delivery',items=[self.item(product,godown,'2','200')]);self.assertEqual(delivery.status_code,201,delivery.data)
        invoiced=self.voucher('invoice',mode='item',party=self.customer,items=[self.item(product,godown,'2','200',stockReference=delivery.data['stockEntries'][0])]);self.assertEqual(invoiced.status_code,201,invoiced.data)
        self.assertEqual(StockValue.objects.get().quantity,Decimal('8'))
        self.assertEqual(StockEntry.objects.count(),2)

    def test_orders_have_no_accounting_or_stock_effect_and_custom_numbering_is_atomic(self):
        product,godown=self.stock_setup()
        result=self.voucher('sale-order',party=self.customer,requiredDate='2026-02-02',items=[self.item(product,godown,'5','100')])
        self.assertEqual(result.status_code,201,result.data);self.assertEqual(StockOrder.objects.count(),1)
        self.assertEqual(Document.objects.count(),0);self.assertEqual(StockEntry.objects.count(),0)
        custom=self.client.post('/api/accounting/voucher-entry/',{'action':'create-type','name':'Mobile Sales','baseKind':'invoice','numbering':'automatic','prefix':'MOB-','nextNumber':41,'padding':4},format='json')
        self.assertEqual(custom.status_code,201,custom.data)
        result=self.voucher('invoice',voucherType=custom.data['id'],party=self.customer,items=[{'description':'Service','quantity':'1','rate':'100'}])
        self.assertEqual(result.status_code,201,result.data);self.assertEqual(result.data['number'],'MOB-0041')
        self.assertEqual(VoucherType.objects.get(pk=custom.data['id']).next_number,42)
