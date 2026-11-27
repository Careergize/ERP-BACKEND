from copy import deepcopy
from decimal import Decimal
from uuid import uuid4
from django.utils import timezone
from rest_framework.test import APITestCase
from erp import test_operational_records as operational_tests
from erp.models import Customer, SharedEntry, EntryRevision
from .models import Document, JournalLine, PostingEvent, Party


class DispatchSaleTests(APITestCase):
    setUp = operational_tests.OperationalRecordTests.setUp
    put = operational_tests.OperationalRecordTests.put
    ledger = operational_tests.OperationalRecordTests.ledger

    def prepare(self, kind='credit', amount=2):
        self.client.force_authenticate(self.users['admin'])
        result=self.client.post('/api/accounting/setup/',{'company':'Test seller','currency':'USD','startDate':self.today,'fiscalMonth':1,'valuation':'weighted-average'},format='json')
        self.assertEqual(result.status_code,200,result.data)
        customer=Customer.objects.create(name='Saved buyer')
        self.order.data['customerId']=f'db:{customer.pk}'
        self.order.data['commercialPricing']={'taxMode':'exclusive','discount':1}
        self.order.save()
        self.party=Party.objects.create(name=customer.name,kind='customer',source=f'customer:{customer.pk}')
        body=self.ledger(amount)
        self.identity=str(uuid4())
        body['dispatches'][0]['sale']={'id':self.identity,'payment':{'kind':kind,'fx':'1','cashAccount':'1100','seller':'Test seller','billingAddress':'Buyer billing'}}
        return body

    def balance(self):
        return sum((r.debit-r.credit for r in JournalLine.objects.filter(party=self.party,account_id='1300')),Decimal(0))

    def test_credit_dispatch_posts_invoice_with_approved_rates_and_retries_once(self):
        body=self.prepare();command=str(uuid4())
        duplicate_customer=Customer.objects.create(name=self.party.name)
        duplicate_party=Party.objects.create(name=self.party.name,kind='customer',source=f'customer:{duplicate_customer.pk}')
        # Display/browser totals never determine financial posting.
        body['dispatches'][0]['sale']['total']=1
        r=self.put('inventory-ledger',body,command,0);self.assertEqual(r.status_code,200,r.data)
        invoice=SharedEntry.objects.get(pk='invoices').content[0]
        self.assertEqual(invoice['total'],4.48)
        self.assertEqual(invoice['discount'],0.2)
        self.assertEqual(self.balance(),Decimal('4.48'))
        self.assertFalse(JournalLine.objects.filter(party=duplicate_party).exists())
        self.assertEqual(Document.objects.get(kind='invoice').party_id,self.party.pk)
        self.assertEqual(Document.objects.filter(kind='receipt').count(),0)
        self.assertEqual(self.put('inventory-ledger',body,command,0).status_code,200)
        self.assertEqual(Document.objects.filter(kind='invoice').count(),1)
        self.assertEqual(len(SharedEntry.objects.get(pk='inventory-ledger').content['movements']),1)
        self.assertEqual(EntryRevision.objects.filter(entry_id='invoices').count(),1)
        r=self.client.get('/api/accounting/dispatch-options/',{'orderId':self.order.data['id']})
        self.assertEqual(r.status_code,200,r.data);self.assertEqual(Decimal(r.data['balance']),self.balance())

    def test_cash_dispatch_posts_full_allocated_receipt_without_changing_previous_balance(self):
        body=self.prepare('cash')
        from .services import post
        post({'commandId':str(uuid4()),'kind':'receipt','number':'PRIOR-ADVANCE','date':self.today,'party':self.party.pk,'currency':'USD','cashAccount':'1100','amount':'10'},self.users['admin'])
        before=self.balance()
        r=self.put('inventory-ledger',body);self.assertEqual(r.status_code,200,r.data)
        self.assertEqual(self.balance(),before)
        invoice=Document.objects.get(kind='invoice');receipt=Document.objects.get(source='dispatch-receipt:'+self.identity)
        self.assertEqual(receipt.allocations.get().bill,invoice)
        self.assertEqual(receipt.total,invoice.total)
        self.assertEqual(SharedEntry.objects.get(pk='invoices').content[0]['dispatchPayment']['receiptId'],receipt.pk)
        self.assertTrue(JournalLine.objects.filter(document=receipt,account_id='1100',debit=invoice.total).exists())

    def test_bad_cash_account_rolls_back_stock_invoice_receipt_and_evidence(self):
        body=self.prepare('cash');body['dispatches'][0]['sale']['payment']['cashAccount']='4100'
        r=self.put('inventory-ledger',body);self.assertEqual(r.status_code,400,r.data)
        self.assertFalse(SharedEntry.objects.filter(pk__in=['invoices','inventory-ledger']).exists())
        self.assertEqual(Document.objects.count(),0);self.assertEqual(EntryRevision.objects.count(),0)
        self.assertEqual(PostingEvent.objects.count(),0)

    def test_invalid_choice_missing_address_and_approval_cannot_dispatch(self):
        body=self.prepare()
        for problem in ('kind','address','approval','customer'):
            changed=deepcopy(body)
            if problem=='kind':changed['dispatches'][0]['sale']['payment']['kind']='other'
            if problem=='address':changed['dispatches'][0]['sale']['payment']['billingAddress']=''
            original=deepcopy(self.order.data)
            if problem=='approval':self.order.data.pop('salesOrderApproval')
            if problem=='customer':self.order.data['customerId']='db:999999'
            self.order.save()
            r=self.put('inventory-ledger',changed);self.assertEqual(r.status_code,400,(problem,r.data))
            self.order.data=original;self.order.save()
        self.assertFalse(SharedEntry.objects.filter(pk='inventory-ledger').exists())

    def test_cash_credit_finance_is_restricted_to_existing_invoice_authority(self):
        body=self.prepare('cash');self.client.force_authenticate(self.users['store_keeper'])
        self.assertEqual(self.client.get('/api/accounting/dispatch-options/',{'orderId':self.order.data['id']}).status_code,403)
        self.assertEqual(self.put('inventory-ledger',body).status_code,403)
        self.assertEqual(Document.objects.count(),0)
        self.client.force_authenticate(self.users['receptionist'])
        r=self.put('inventory-ledger',body);self.assertEqual(r.status_code,200,r.data)

    def test_foreign_currency_requires_explicit_fx_and_balances_use_reporting_currency(self):
        body=self.prepare()
        self.order.data['currency']='EUR';self.order.save()
        body['dispatches'][0]['sale']['payment'].pop('fx')
        r=self.put('inventory-ledger',body)
        # No silent reporting-currency rate for a foreign sale.
        self.assertEqual(r.status_code,400,r.data)
        body['dispatches'][0]['sale']['payment']['fx']='2'
        r=self.put('inventory-ledger',body);self.assertEqual(r.status_code,200,r.data)
        self.assertEqual(self.balance(),Decimal('8.96'))

    def test_partial_then_final_dispatch_reconciles_discount_and_prevents_second_invoicing(self):
        body=self.prepare(amount=2)
        self.assertEqual(self.put('inventory-ledger',body).status_code,200)
        first_invoice=deepcopy(SharedEntry.objects.get(pk='invoices').content[0])
        second=self.ledger(8)
        for key in ('movements','dispatches','allocations'):
            for row in second[key]:
                if 'id' in row:row['id']=row['id'].replace('dispatch1','dispatch2').replace('allocation1','allocation2')
                if 'dispatchId' in row:row['dispatchId']='dispatch2'
                if 'allocationId' in row:row['allocationId']='allocation2'
        second['dispatches'][0]['sale']={'id':str(uuid4()),'payment':deepcopy(body['dispatches'][0]['sale']['payment'])}
        for key in second:second[key]=body[key]+second[key]
        r=self.put('inventory-ledger',second);self.assertEqual(r.status_code,200,r.data)
        invoices=SharedEntry.objects.get(pk='invoices').content
        self.assertEqual(sum(Decimal(str(i['total'])) for i in invoices),Decimal('22.42'))
        self.assertEqual(sum(Decimal(str(i['discount'])) for i in invoices),Decimal('1'))
        self.assertEqual(invoices[0],first_invoice)
        # Operational invoice validation rejects billing the same dispatch again.
        duplicate={**first_invoice,'id':'duplicate','number':'DUPLICATE'}
        r=self.put('invoices',invoices+[duplicate]);self.assertEqual(r.status_code,400,r.data)

    def test_dashboard_sale_selected_ledger_tax_cost_and_reports_are_posted_once(self):
        body=self.prepare()
        from .models import Account, StockValue
        from .services import post
        Account.objects.create(code='4310',name='Packaging sales',kind='income')
        post({'commandId':str(uuid4()),'kind':'stock-receipt','number':'OPEN-COST','date':self.today,'item':'finished:'+self.product.pk,'unit':'ctn','quantity':'10','value':'10','contra':'2300'},self.users['admin'])
        body['dispatches'][0]['sale']['payment']['salesLedger']='4310'
        body['dispatches'][0]['remarks']='Delivered packaging'
        command=str(uuid4())
        result=self.put('inventory-ledger',body,command,0)
        self.assertEqual(result.status_code,200,result.data)
        invoice=Document.objects.get(kind='invoice')
        self.assertEqual(invoice.notes,'Delivered packaging')
        self.assertEqual(JournalLine.objects.get(document=invoice,account_id='4310').credit,Decimal('3.80'))
        self.assertEqual(JournalLine.objects.get(document=invoice,account_id='2200').credit,Decimal('0.68'))
        self.assertEqual(self.balance(),Decimal('4.48'))
        self.assertEqual(StockValue.objects.get(item='finished:'+self.product.pk).quantity,Decimal('8'))
        self.assertEqual(StockValue.objects.get(item='finished:'+self.product.pk).value,Decimal('8'))
        cost=PostingEvent.objects.get(source='dispatch:dispatch1')
        self.assertIsNotNone(cost.document_id)
        self.assertEqual(JournalLine.objects.get(document=cost.document,account_id='5100').debit,Decimal('2'))
        self.assertEqual(PostingEvent.objects.filter(document__isnull=True).count(),0)
        self.assertEqual(self.put('inventory-ledger',body,command,0).status_code,200)
        self.assertEqual(Document.objects.filter(kind='invoice').count(),1)
        self.assertEqual(StockValue.objects.get(item='finished:'+self.product.pk).quantity,Decimal('8'))
        report=self.client.get('/api/accounting/reports/',{'start':self.today,'end':self.today})
        self.assertEqual(report.status_code,200,report.data)
        self.assertTrue(any(row['kind']=='invoice' for row in report.data['transactions']))

    def test_dashboard_sale_rejects_non_sales_ledger_without_saving(self):
        body=self.prepare();body['dispatches'][0]['sale']['payment']['salesLedger']='1100'
        result=self.put('inventory-ledger',body)
        self.assertEqual(result.status_code,400,result.data)
        self.assertFalse(SharedEntry.objects.filter(pk='inventory-ledger').exists())
        self.assertFalse(Document.objects.exists())

    def test_simple_sales_tab_order_is_shared_with_accounterp_and_has_no_posting(self):
        self.prepare()
        from .stock_models import StockMaster, StockProduct, StockOrder
        unit=StockMaster.objects.create(kind='unit',name='ctn')
        product=StockProduct.objects.create(name='Packaging',sku='SIMPLE-SALE',unit=unit)
        self.client.force_authenticate(self.users['receptionist'])
        options=self.client.get('/api/accounting/sales-orders/')
        self.assertEqual(options.status_code,200,options.data)
        self.assertEqual(str(options.data['products'][0]['id']),str(product.pk))
        payload={'product':product.pk,'number':'SO-SIMPLE','date':self.today,'requiredDate':self.today,'party':self.party.pk,'quantity':'5','unitPrice':'12','discount':'3','currency':'USD'}
        result=self.client.post('/api/accounting/sales-orders/',payload,format='json')
        self.assertEqual(result.status_code,201,result.data)
        self.assertEqual(StockOrder.objects.get(pk=result.data['id']).kind,'sale')
        self.assertEqual(self.client.get('/api/accounting/sales-orders/').data['orders'][0]['number'],'SO-SIMPLE')
        self.assertFalse(Document.objects.exists())
        self.assertEqual(self.client.post('/api/accounting/sales-orders/',payload,format='json').status_code,400)
        self.assertEqual(StockOrder.objects.count(),1)
        self.client.force_authenticate(self.users['admin'])
        workspace=self.client.get('/api/accounting/stock-workspace/')
        self.assertEqual(workspace.status_code,200,workspace.data)
        self.assertEqual(workspace.data['orders'][0]['id'],result.data['id'])
        self.client.force_authenticate(self.users['store_keeper'])
        self.assertEqual(self.client.post('/api/accounting/sales-orders/',payload,format='json').status_code,403)

    def test_sales_order_lists_existing_erp_inventory_and_links_without_copying_stock(self):
        self.prepare()
        from .stock_models import StockProduct, StockOrder, StockEntry, StockLayer
        self.client.force_authenticate(self.users['receptionist'])
        options=self.client.get('/api/accounting/sales-orders/')
        self.assertEqual(options.status_code,200,options.data)
        source='finished:'+self.product.pk
        self.assertTrue(any(p['id']==source for p in options.data['products']))
        self.assertFalse(StockProduct.objects.exists())
        payload={'product':source,'number':'ERP-ITEM-ORDER','date':self.today,'requiredDate':self.today,'party':self.party.pk,'quantity':'2','unitPrice':'3','discount':'0','currency':'USD'}
        result=self.client.post('/api/accounting/sales-orders/',payload,format='json')
        self.assertEqual(result.status_code,201,result.data)
        product=StockProduct.objects.get(source_reference=source)
        self.assertEqual(product.unit.name,self.product.unit)
        self.assertEqual(StockOrder.objects.get(pk=result.data['id']).product_id,product.pk)
        self.assertFalse(StockEntry.objects.exists());self.assertFalse(StockLayer.objects.exists())
        self.assertFalse(Document.objects.exists())
        options=self.client.get('/api/accounting/sales-orders/').data
        self.assertEqual(len([p for p in options['products'] if p['name']==self.product.name]),1)
        payload['number']='ERP-ITEM-ORDER-2'
        self.assertEqual(self.client.post('/api/accounting/sales-orders/',payload,format='json').status_code,201)
        self.assertEqual(StockProduct.objects.count(),1)

    def test_purchase_tab_order_uses_accounterp_supplier_and_order_ledger(self):
        self.prepare()
        from django.contrib.auth.models import Permission
        from .stock_models import StockOrder
        supplier=Party.objects.create(kind='supplier',name='Purchase supplier')
        purchaser=self.users['receptionist']
        purchaser.user_permissions.add(Permission.objects.get(codename='view_purchaseorder'),Permission.objects.get(codename='add_purchaseorder'))
        self.client.force_authenticate(purchaser)
        options=self.client.get('/api/accounting/purchase-orders/')
        self.assertEqual(options.status_code,200,options.data)
        self.assertCountEqual(options.data['customers'],[{'id':supplier.pk,'name':supplier.name},
            {'id':Party.objects.get(kind='supplier',name='Supplier A').pk,'name':'Supplier A'}])
        payload={'product':'finished:'+self.product.pk,'number':'PO-SHARED','date':self.today,'requiredDate':self.today,'party':supplier.pk,'quantity':'3','unitPrice':'25','discount':'5','currency':'USD'}
        result=self.client.post('/api/accounting/purchase-orders/',payload,format='json')
        self.assertEqual(result.status_code,201,result.data)
        order=StockOrder.objects.get(pk=result.data['id'])
        self.assertEqual(order.kind,'purchase');self.assertEqual(order.party_id,supplier.pk)
        self.assertFalse(Document.objects.exists())
        self.assertEqual(self.client.post('/api/accounting/purchase-orders/',payload,format='json').status_code,400)
        self.assertEqual(StockOrder.objects.count(),1)
        payload.update(number='WRONG-SUPPLIER',party=self.party.pk)
        self.assertEqual(self.client.post('/api/accounting/purchase-orders/',payload,format='json').status_code,400)
        self.client.force_authenticate(self.users['admin'])
        workspace=self.client.get('/api/accounting/stock-workspace/')
        self.assertTrue(any(row['id']==order.pk and row['kind']=='purchase' for row in workspace.data['orders']))
        self.client.credentials(HTTP_X_ACCOUNTING_COMPANY='2')
        self.assertEqual(self.client.get('/api/accounting/purchase-orders/').status_code,400)
        self.client.credentials()
        self.client.force_authenticate(self.users['production_operator'])
        self.assertEqual(self.client.get('/api/accounting/purchase-orders/').status_code,403)
