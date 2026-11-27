from decimal import Decimal
from uuid import uuid4
from rest_framework.test import APITestCase
from . import tests as baseline
from .models import Book, Document, StockValue, CostCategory, JournalLine
from .stock_models import StockLayer, StockEntry, StockProduct


class CompleteAccountingTests(APITestCase):
    setUp=baseline.AccountingTests.setUp
    master=baseline.AccountingTests.master
    command=baseline.AccountingTests.command
    def invoice(self,kind='invoice',**values):
        payload={'party':self.customer if kind=='invoice' else self.supplier,'items':[{'description':'Test item','item':'test','quantity':'2','unit':'kg','price':'100','tax':'20','account':'6100'}]}
        payload.update(values)
        return self.command(kind,**payload)
    report=baseline.AccountingTests.report

    def test_companies_isolate_chart_documents_numbers_and_cross_references(self):
        first=self.invoice(number='SAME-NUMBER');self.assertEqual(first.status_code,201,first.data)
        r=self.client.post('/api/accounting/companies/',{'company':'Second company','currency':'USD','startDate':'2026-01-01'},format='json')
        self.assertEqual(r.status_code,201,r.data);second=r.data['id']
        self.client.credentials(HTTP_X_ACCOUNTING_COMPANY=str(second))
        b=self.client.get('/api/accounting/setup/');self.assertEqual(b.status_code,200,b.data)
        self.assertEqual(b.data['book']['company'],'Second company')
        self.assertEqual(b.data['parties'],[])
        self.assertTrue(all(a['code'].startswith(str(second)+':') for a in b.data['accounts']))
        self.assertEqual(self.invoice(party=self.customer,currency='USD').status_code,400)
        customer=self.master('customer','Second customer')
        r=self.invoice(party=customer,currency='USD',number='SAME-NUMBER');self.assertEqual(r.status_code,201,r.data)
        data=self.report();self.assertEqual(len(data['documents']),1);self.assertEqual(data['currency'],'USD')
        self.assertEqual(self.client.post('/api/accounting/commands/',{'commandId':str(uuid4()),'kind':'reverse','number':'CROSS','date':'2026-02-01','document':first.data['id'],'notes':'Wrong company'},format='json').status_code,400)
        self.client.credentials()
        self.assertEqual(len(self.report()['documents']),1)

    def test_company_membership_read_only_and_request_scope_reset(self):
        r=self.client.post('/api/accounting/companies/',{'company':'Private company','currency':'UGX','startDate':'2026-01-01'},format='json');second=r.data['id']
        self.client.credentials(HTTP_X_ACCOUNTING_COMPANY=str(second));self.client.force_authenticate(self.accounts)
        self.assertEqual(self.client.get('/api/accounting/setup/').status_code,403)
        self.client.force_authenticate(self.admin)
        r=self.client.post('/api/accounting/company-members/',{'username':self.accounts.username,'canWrite':False},format='json');self.assertEqual(r.status_code,200,r.data)
        self.client.force_authenticate(self.accounts)
        r=self.client.get('/api/accounting/setup/');self.assertEqual(r.status_code,200,r.data);self.assertFalse(r.data['canWrite'])
        self.assertEqual(self.command('payment',ledgerAccount=f'{second}:6100',cashAccount=f'{second}:1100',amount='1').status_code,403)
        self.client.credentials();self.assertEqual(Book.objects.get().pk,1)

    def test_partial_credit_note_rounding_outstanding_and_reversal(self):
        original=self.invoice();self.assertEqual(original.status_code,201,original.data)
        line=original.data['items'][0]['id']
        note=self.command('credit-note',document=original.data['id'],items=[{'originalLine':line,'quantity':'1'}],notes='One damaged item')
        self.assertEqual(note.status_code,201,note.data);self.assertEqual(note.data['total'],'110.00')
        from .services import outstanding
        doc=Document.objects.get(pk=original.data['id'])
        self.assertEqual(outstanding(doc),Decimal('110'))
        self.assertEqual(outstanding(doc,__import__('datetime').date(2026,1,31)),Decimal('220'))
        bad=self.command('credit-note',document=doc.pk,items=[{'originalLine':line,'quantity':'2'}],notes='Too many')
        self.assertEqual(bad.status_code,400)
        r=self.command('reverse',document=note.data['id'],notes='Cancelled return');self.assertEqual(r.status_code,201,r.data)
        self.assertEqual(outstanding(doc),Decimal('220'))

    def test_debit_note_reduces_purchase_tax_and_supplier_balance(self):
        bill=self.invoice(kind='bill');self.assertEqual(bill.status_code,201,bill.data)
        r=self.command('debit-note',document=bill.data['id'],items=[{'originalLine':bill.data['items'][0]['id'],'quantity':'2'}],notes='Returned purchase')
        self.assertEqual(r.status_code,201,r.data)
        self.assertEqual(JournalLine.objects.get(document_id=r.data['id'],account_id='1500').credit,Decimal('20'))
        from .services import outstanding
        self.assertEqual(outstanding(Document.objects.get(pk=bill.data['id'])),0)

    def test_interest_uses_historical_daily_principal(self):
        invoice=self.invoice(items=[{'description':'Service','quantity':'1','price':'36500','tax':'0'}],date='2026-02-01',dueDate='2026-02-01',annualInterestRate='10')
        self.assertEqual(invoice.status_code,201,invoice.data)
        r=self.command('receipt',party=self.customer,date='2026-02-06',cashAccount='1100',amount='18250',allocations=[{'bill':invoice.data['id'],'amount':'18250'}]);self.assertEqual(r.status_code,201,r.data)
        data=self.client.get('/api/accounting/outstanding/',{'asOf':'2026-02-11'}).data
        # 4 days at 36500 and 6 days at 18250, 10% actual/365.
        self.assertEqual(data['rows'][0]['interest'],'70.00')
        self.assertEqual(data['rows'][0]['outstanding'],'18250.00')

    def test_budget_and_cost_centre_use_actual_journals(self):
        c=self.client.post('/api/accounting/masters/cost-categories/',{'name':'Departments'},format='json');self.assertEqual(c.status_code,201,c.data)
        r=self.client.post('/api/accounting/planning/',{'kind':'centre','name':'Printing','category':c.data['id']},format='json');self.assertEqual(r.status_code,201,r.data);centre=r.data['id']
        r=self.command('payment',ledgerAccount='6100',cashAccount='1100',amount='25',costCentre=centre);self.assertEqual(r.status_code,201,r.data)
        r=self.client.post('/api/accounting/planning/',{'kind':'budget','name':'Printing expense','start':'2026-02-01','end':'2026-02-28','account':'6100','centre':centre,'amount':'100'},format='json');self.assertEqual(r.status_code,201,r.data)
        d=self.client.get('/api/accounting/planning/',{'start':'2026-02-01','end':'2026-02-28'}).data
        self.assertEqual(d['budgets'][0]['remaining'],'75.00');self.assertEqual(d['centres'][0]['expenses'],'25.00')

    def stock(self,**p):
        return self.client.post('/api/accounting/stock-workspace/',p,format='json')

    def stock_setup(self,valuation='fifo',**extras):
        unit=self.stock(action='master',kind='unit',name='kg');self.assertEqual(unit.status_code,201,unit.data)
        godown=self.stock(action='master',kind='godown',name='Main');self.assertEqual(godown.status_code,201,godown.data)
        product=self.stock(action='product',sku='FILM',name='Film',unit=unit.data['id'],valuation=valuation,**extras);self.assertEqual(product.status_code,201,product.data)
        return product.data['id'],godown.data['id']

    def move(self,product,godown,**extra):
        payload=dict(action='movement',commandId=str(uuid4()),number=uuid4().hex,date='2026-02-01',product=product,godown=godown);payload.update(extra);return self.stock(**payload)

    def test_fifo_transfer_and_consumption_reconcile_financial_stock(self):
        product,godown=self.stock_setup()
        for value in ['100','200']:
            r=self.move(product,godown,kind='receipt',quantity='10',totalCost=value,batch=value);self.assertEqual(r.status_code,201,r.data)
        destination=self.stock(action='master',kind='godown',name='Branch').data['id']
        transfer=self.move(product,godown,kind='transfer',quantity='5',destination=destination);self.assertEqual(transfer.status_code,201,transfer.data)
        self.assertEqual(StockValue.objects.get().quantity,Decimal('20'))
        issue=self.move(product,godown,kind='delivery',quantity='10',netRevenue='400');self.assertEqual(issue.status_code,201,issue.data)
        self.assertEqual(issue.data['value'],'150.00')
        self.assertEqual(StockValue.objects.get().value,Decimal('150'))
        self.assertEqual(sum(l.value for l in StockLayer.objects.all()),Decimal('150'))
        self.assertEqual(self.move(product,godown,kind='delivery',quantity='20',netRevenue='1').status_code,400)

    def test_average_cost_idempotency_and_landed_cost_quantity(self):
        product,godown=self.stock_setup('average')
        receipt=self.move(product,godown,kind='receipt',quantity='10',totalCost='100');self.assertEqual(receipt.status_code,201,receipt.data)
        cost=self.move(product,godown,kind='additional-cost',quantity='0',totalCost='50',reference=receipt.data['id'],notes='Freight');self.assertEqual(cost.status_code,201,cost.data)
        self.assertEqual(StockValue.objects.get().quantity,Decimal('10'))
        r=self.move(product,godown,kind='receipt',quantity='10',totalCost='250');self.assertEqual(r.status_code,201,r.data)
        payload=dict(action='movement',commandId=str(uuid4()),number='SALE-RETRY',date='2026-02-01',product=product,godown=godown,kind='delivery',quantity='5',netRevenue='200')
        first=self.stock(**payload);second=self.stock(**payload)
        self.assertEqual(first.status_code,201,first.data);self.assertEqual(first.data['id'],second.data['id']);self.assertEqual(first.data['value'],'100.00')
        self.assertEqual(StockValue.objects.get().value,Decimal('300'))
        self.assertEqual(sum(l.value for l in StockLayer.objects.all()),Decimal('300'))
        self.assertEqual(self.move(product,godown,kind='additional-cost',quantity='0',totalCost='1',reference=receipt.data['id'],notes='Late freight').status_code,400)

    def test_serial_expiry_and_order_price_validation(self):
        product,godown=self.stock_setup(serialised=True,batchRequired=True)
        r=self.move(product,godown,kind='receipt',quantity='1',totalCost='10',serial='S1',batch='B1',expiry='2026-02-02');self.assertEqual(r.status_code,201,r.data)
        self.assertEqual(self.move(product,godown,kind='receipt',quantity='1',totalCost='10',serial='S1',batch='B1').status_code,400)
        r=self.move(product,godown,kind='delivery',quantity='1',serial='S1',batch='B1',date='2026-02-03',netRevenue='20')
        self.assertEqual(r.status_code,400,r.data)

    def test_purchase_quote_order_receipt_bill_tax_payment_and_reports(self):
        product,godown=self.stock_setup()
        r=self.client.post('/api/accounting/purchase-workspace/',{'action':'supplier','name':'Kit supplier','gstin':'27AAPFU0939F1ZV'},format='json')
        self.assertEqual(r.status_code,201,r.data);supplier=r.data['id']
        r=self.client.post('/api/accounting/purchase-workspace/',{'action':'quote','number':'Q-1','date':'2026-02-01','validUntil':'2026-02-28','supplier':supplier,'product':product,'quantity':'10','price':'10','currency':'UGX'},format='json')
        self.assertEqual(r.status_code,201,r.data);quote=r.data['id']
        for status in ['requested','received','approved','ordered']:
            r=self.client.post('/api/accounting/purchase-workspace/',{'action':'quote-transition','id':quote,'status':status,'date':'2026-02-01','requiredDate':'2026-02-02','number':'PO-1'},format='json');self.assertEqual(r.status_code,200,r.data)
        order=r.data['order']
        payload={'action':'bill','order':order,'commandId':str(uuid4()),'number':'SUP-1','date':'2026-02-01','quantity':'10','inputGST':'18'}
        self.assertEqual(self.client.post('/api/accounting/purchase-workspace/',payload,format='json').status_code,400)
        r=self.move(product,godown,kind='receipt',order=order,quantity='10',totalCost='100');self.assertEqual(r.status_code,201,r.data)
        r=self.client.post('/api/accounting/purchase-workspace/',payload,format='json');self.assertEqual(r.status_code,201,r.data);bill=r.data['id']
        replay=self.client.post('/api/accounting/purchase-workspace/',payload,format='json');self.assertEqual(replay.status_code,201,replay.data);self.assertEqual(replay.data['id'],bill)
        r=self.command('payment',party=supplier,cashAccount='1100',amount='118',allocations=[{'bill':bill,'amount':'118'}]);self.assertEqual(r.status_code,201,r.data)
        r=self.client.get('/api/accounting/purchase-workspace/',{'start':'2026-02-01','end':'2026-02-28'});self.assertEqual(r.status_code,200,r.data)
        self.assertEqual(r.data['outstanding'],[]);self.assertEqual(r.data['orders'][0]['pendingBill'],'0.000000')
        self.assertEqual(r.data['supplierReport'][0]['inputGST'],'18.00')

    def test_mis_drilldown_cashflow_and_comparisons_reconcile(self):
        self.invoice()
        r=self.command('payment',ledgerAccount='6100',cashAccount='1100',amount='25');self.assertEqual(r.status_code,201,r.data)
        r=self.client.get('/api/accounting/mis/',{'start':'2026-02-01','end':'2026-02-28'});self.assertEqual(r.status_code,200,r.data)
        self.assertEqual(r.data['reports']['Cash Flow'][0]['outflow'],'25.00')
        self.assertEqual(r.data['reports']['Gross / Net profit'][0]['netProfit'],'175.00')
        doc=r.data['reports']['Day Book'][0]['document']
        r=self.client.get(f'/api/accounting/vouchers/{doc}/');self.assertEqual(r.status_code,200,r.data);self.assertTrue(r.data['journal'])

    def test_mis_separate_analysis_reports_and_exact_summary_evidence(self):
        invoice=self.invoice(salesperson='Salesperson A')
        self.assertEqual(invoice.status_code,201,invoice.data)
        expense=self.command('payment',ledgerAccount='6100',cashAccount='1100',amount='25')
        self.assertEqual(expense.status_code,201,expense.data)
        transfer=self.command('transfer',fromAccount='1100',toAccount='1200',amount='40')
        self.assertEqual(transfer.status_code,201,transfer.data)
        reports=self.client.get('/api/accounting/mis/',{'start':'2026-02-01','end':'2026-02-28'}).data['reports']
        required={'Balance Sheet','Profit and Loss Account','Trial Balance','Cash Flow','Fund Flow','Day Book','Cash Book','Bank Book','General Ledger','Group Summary','Ratio Analysis','Sales Register','Sales Order Book','Customer-wise sales','Product-wise sales','Salesperson-wise sales','Sales returns','Purchase Register','Purchase order status','Gross profit','Net profit','Expense analysis','Cash flow analysis','Period-wise comparisons'}
        self.assertTrue(required<=reports.keys())
        self.assertEqual(reports['Customer-wise sales'][0]['voucherIds'],[invoice.data['id']])
        self.assertEqual(reports['Product-wise sales'][0]['voucherIds'],[invoice.data['id']])
        self.assertEqual(reports['Salesperson-wise sales'][0]['voucherIds'],[invoice.data['id']])
        self.assertEqual(reports['Expense analysis'][0]['voucherIds'],[expense.data['id']])
        self.assertEqual(reports['Cash Flow'][0]['voucherIds'],[expense.data['id']])
        self.assertEqual(reports['Cash Flow'][0]['inflow'],'0')
        self.assertEqual(reports['Cash Flow'][0]['outflow'],'25.00')
        self.assertEqual(reports['Cash flow analysis'][0]['voucherIds'],[expense.data['id']])
        self.assertEqual(reports['Gross profit'][0]['grossProfit'],'200.00')
        self.assertEqual(reports['Net profit'][0]['netProfit'],'175.00')

    def test_mis_closing_and_comparison_evidence_include_earlier_vouchers(self):
        earlier=self.invoice(date='2026-01-15')
        now=self.invoice(date='2026-02-01')
        data=self.client.get('/api/accounting/mis/',{'start':'2026-02-01','end':'2026-02-28'}).data
        account=next(r for r in data['reports']['Balance Sheet'] if r['code']=='1300')
        self.assertEqual(set(account['voucherIds']),{earlier.data['id'],now.data['id']})
        for row in data['reports']['Period-wise comparisons']:
            self.assertEqual(set(row['voucherIds']),{earlier.data['id'],now.data['id']})
        self.assertEqual([d['id'] for d in data['documents']],[now.data['id']])
        self.assertEqual(self.client.get(f"/api/accounting/vouchers/{earlier.data['id']}/").status_code,200)
        ledger=[r for r in data['reports']['General Ledger'] if r['code']=='1300']
        self.assertEqual(Decimal(ledger[0]['balance']),Decimal('220'))
        self.assertEqual(ledger[0]['voucherIds'],[earlier.data['id']])
        self.assertEqual(Decimal(ledger[-1]['balance']),Decimal('440'))

    def test_mis_keeps_distinct_customer_ledgers_with_identical_names(self):
        one=self.master('customer','Shared name');two=self.master('customer','Shared name')
        first=self.invoice(party=one);second=self.invoice(party=two)
        rows=self.client.get('/api/accounting/mis/',{'start':'2026-02-01','end':'2026-02-28'}).data['reports']['Customer-wise sales']
        self.assertEqual(len(rows),2)
        self.assertEqual({r['customerId'] for r in rows},{one,two})
        self.assertEqual({tuple(r['voucherIds']) for r in rows},{(first.data['id'],),(second.data['id'],)})

    def test_saved_receipt_cost_repairs_pending_queue_without_quantity_conversion(self):
        from erp.models import SharedEntry
        from .integration import enqueue
        from .models import PostingEvent
        movement={'id':'priced-cartons','productId':'carton-test','date':'2026-02-01','type':'IN','unit':'ctn','quantity':10,'receiptPricing':{'currency':'UGX','unitPrice':200,'priceBasis':'kg','cartons':10,'kgPerCarton':5}}
        source='finished-movement:'+movement['id']
        enqueue(source,{'kind':'stock-receipt','number':'CARTON-COST','date':movement['date'],'item':'finished:carton-test','unit':'ctn','quantity':'10','contra':'2300'},self.admin)
        SharedEntry.objects.create(key='inventory-ledger',content={'movements':[movement]},updated_by=self.admin)
        event=PostingEvent.objects.get(pk=source)
        self.assertNotIn('value',event.payload)
        response=self.client.get('/api/accounting/posting-queue/')
        self.assertEqual(response.data[0]['payload']['value'],'10000.00')
        event.refresh_from_db();self.assertNotIn('value',event.payload)  # GET is read-only.
        response=self.client.post('/api/accounting/posting-queue/',{'source':source,'value':'1'},format='json')
        self.assertEqual(response.status_code,200,response.data)
        stock=StockValue.objects.get(pk='finished:carton-test')
        self.assertEqual(stock.value,Decimal('10000'));self.assertEqual(stock.quantity,Decimal('10'));self.assertEqual(stock.unit,'ctn')
        self.assertEqual(self.client.post('/api/accounting/posting-queue/',{'source':source},format='json').status_code,400)

    def test_new_finished_receipts_use_saved_kg_cost_without_a_source_lookup(self):
        from .integration import shared_saved
        from .models import PostingEvent
        movement={'id':'priced-kg','productId':'kg-test','date':'2026-02-01','type':'IN','unit':'kg','quantity':50,'receiptPricing':{'currency':'UGX','unitPrice':1250,'priceBasis':'kg','cartons':10,'kgPerCarton':5}}
        shared_saved('inventory-ledger',{'movements':[movement],'dispatches':[]},None,self.admin)
        self.assertTrue(PostingEvent.objects.get(pk='finished-movement:priced-kg').document_id)
        self.assertEqual(StockValue.objects.get(pk='finished:kg-test').value,Decimal('62500'))

    def test_ambiguous_receipt_prices_are_not_inferred(self):
        from .receipt_costs import recorded_cost
        base={'type':'IN','unit':'ctn','quantity':10,'receiptPricing':{'currency':'UGX','unitPrice':200,'priceBasis':'kg','cartons':10}}
        self.assertEqual(recorded_cost(base),{})
        self.assertEqual(recorded_cost({**base,'receiptPricing':{**base['receiptPricing'],'cartons':9,'kgPerCarton':5}}),{})
        self.assertEqual(recorded_cost({**base,'receiptPricing':{**base['receiptPricing'],'unitPrice':True,'kgPerCarton':5}}),{})


    def test_inventory_master_edit_delete_and_used_unit_protection(self):
        unit=self.stock(action='master',kind='unit',name='bundle').data['id']
        edited=self.stock(action='master',id=unit,kind='unit',name='bundles')
        self.assertEqual(edited.status_code,201,edited.data)
        product=self.stock(action='product',name='Test',sku='DELETE-TEST',unit=unit).data['id']
        blocked=self.stock(action='delete',recordType='master',id=unit)
        self.assertEqual(blocked.status_code,400,blocked.data)
        self.assertEqual(self.stock(action='delete',recordType='product',id=product).status_code,200)
        self.assertEqual(self.stock(action='delete',recordType='master',id=unit).status_code,200)
        parent=self.stock(action='master',kind='group',name='Parent').data['id']
        child=self.stock(action='master',kind='group',name='Child',parent=parent).data['id']
        self.assertEqual(self.stock(action='master',kind='group',id=parent,name='Parent',parent=child).status_code,400)
        self.assertEqual(self.stock(action='delete',recordType='master',id=parent).status_code,400)

    def test_inventory_edit_and_delete_respect_company_scope(self):
        unit=self.stock(action='master',kind='unit',name='private-unit').data['id']
        other=self.client.post('/api/accounting/companies/',{'company':'Other stock company','currency':'UGX','startDate':'2026-01-01'},format='json').data['id']
        self.client.credentials(HTTP_X_ACCOUNTING_COMPANY=str(other))
        self.assertEqual(self.stock(action='delete',recordType='master',id=unit).status_code,400)
        self.assertEqual(self.stock(action='master',id=unit,kind='unit',name='Wrong company').status_code,400)

    def test_inventory_item_price_order_updates_and_posted_history_guards(self):
        product,godown=self.stock_setup()
        from .stock_models import StockProduct
        obj=StockProduct.objects.get(pk=product)
        item=dict(action='product',id=product,name=obj.name,sku=obj.sku,unit=obj.unit_id,valuation=obj.valuation,reorder='9')
        self.assertEqual(self.stock(**item).status_code,201)
        price=dict(action='price',product=product,start='2026-02-01',end='2026-03-01',currency='UGX',price='10',discount='0')
        result=self.stock(**price);self.assertEqual(result.status_code,201,result.data)
        price.update(id=result.data['id'],price='12')
        self.assertEqual(self.stock(**price).status_code,201)
        self.assertEqual(self.stock(action='delete',recordType='price',id=result.data['id']).status_code,200)
        order=dict(action='order',kind='purchase',number='EDIT-ORDER',date='2026-02-01',requiredDate='2026-02-02',party=self.supplier,product=product,quantity='2',unitPrice='10',currency='UGX')
        result=self.stock(**order);self.assertEqual(result.status_code,201,result.data)
        order.update(id=result.data['id'],quantity='3')
        self.assertEqual(self.stock(**order).status_code,201)
        received=self.move(product,godown,kind='receipt',quantity='1',totalCost='10',order=result.data['id'])
        self.assertEqual(received.status_code,201,received.data)
        self.assertEqual(self.stock(**order).status_code,400)
        self.assertEqual(self.stock(action='delete',recordType='order',id=result.data['id']).status_code,400)
        self.assertEqual(self.stock(action='delete',recordType='product',id=product).status_code,400)
        item['reorder']='20'
        self.assertEqual(self.stock(**item).status_code,201)
        item['unit']=self.stock(action='master',kind='unit',name='pcs').data['id']
        self.assertEqual(self.stock(**item).status_code,400)
