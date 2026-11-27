from django.db import transaction, IntegrityError
from django.db.models.deletion import ProtectedError
from .api import AccountingAPIView
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError
from .models import Book, Account, Party, Document, DocumentLine, JournalLine, PostingEvent, AccountGroup, CostCategory, Currency, VoucherType
from .services import ACCOUNTS, RECEIPT_COST_REQUIRED, require, text, day, post, outstanding
from .reports import report, document_data


def access(user, write=False, admin=False):
    from .scope import company_id
    from .models import CompanyMember
    if company_id() != 1 and not (user.is_authenticated and (user.is_superuser or user.effective_role == 'admin')):
        member = CompanyMember.objects.filter(company_id=company_id(),user=user).first()
        if not member or (write and not member.can_write):
            raise PermissionDenied('You do not have access to this company.')
    roles = {'admin'} if admin else {'admin','accounts'} if write else {'admin','accounts','project_manager','production_manager'}
    if not user.is_authenticated or not user.is_active or not user.effective_role or (not user.is_superuser and user.effective_role not in roles):
        raise PermissionDenied('Your account cannot perform this accounting action.')


class Bootstrap(AccountingAPIView):
    def get(self, request):
        access(request.user)
        b = Book.objects.first()
        from .models import CostCentre
        from erp.models import Customer
        return Response({'book': {'id':b.pk,'company':b.company,'currency':b.currency,'startDate':str(b.start_date),'fiscalMonth':b.fiscal_month,'valuation':b.valuation,'ledAccount':b.led_account,'closedThrough':str(b.closed_through) if b.closed_through else ''} if b else None,
            'accounts':list(Account.objects.order_by('code').values('code','name','kind','cash','control','is_current','group_id','pnl_section')),
            'parties':list(Party.objects.order_by('name').values('id','name','kind','source','group_id')),
            'groups':list(AccountGroup.objects.order_by('name').values('id','name','kind','parent_id')),
            'costCentres':list(CostCentre.objects.values('id','name','category_id','parent_id')),
            'costCategories':list(CostCategory.objects.order_by('name').values('id','name')),
            'currencies':list(Currency.objects.order_by('code').values('code','name','symbol','decimal_places','show_in_millions','suffix_symbol','space_between','decimal_word','words_decimal_places')),
            'voucherTypes':list(VoucherType.objects.order_by('name').values('id','name','base_kind')),
            'erpCustomers':list(Customer.objects.filter(is_active=True).order_by('name','pk').values('id','name')) if b and b.pk==1 and request.user.has_perm('erp.view_customer') else [],
            'canCreateErpCustomer':bool(b and b.pk==1 and request.user.has_perm('erp.add_customer')),
            'canWrite':request.user.is_superuser or request.user.effective_role=='admin' or (request.user.effective_role=='accounts' and (not b or b.pk==1 or __import__('accounting.models',fromlist=['CompanyMember']).CompanyMember.objects.filter(company=b,user=request.user,can_write=True).exists())),
            'supportsManualCashSales':True,
            'supportsPaidPurchases':True,
            'receiptModes':[{'value':value,'label':label} for value,label in Document.ReceiptMode.choices],
            'purchaseMethods':[{'value':value,'label':label} for value,label in Document.PurchaseMethod.choices],
            'canConfigure':request.user.is_superuser or request.user.effective_role == 'admin'})

    @transaction.atomic
    def post(self, request):
        access(request.user, admin=True)
        import re
        require(not Book.objects.exists(), 'Accounting is already configured. Currency/cutover cannot change after activation.')
        p = request.data
        require(re.fullmatch('[A-Z]{3}', p.get('currency','')) is not None, 'Enter a three-letter reporting currency.')
        month = p.get('fiscalMonth',1)
        require(type(month) is int and 1 <= month <= 12, 'Fiscal start month must be 1–12.')
        require(p.get('valuation') == 'weighted-average', 'This release supports moving weighted-average valuation.')
        Book.objects.create(company=text(p.get('company'),200),currency=p['currency'],start_date=day(p.get('startDate')),fiscal_month=month,created_by=request.user)
        from .scope import company_id
        for model in [AccountGroup,CostCategory,VoucherType,Account,Party]:model.all_objects.filter(company__isnull=True).update(company_id=company_id())
        for code,name,kind,cash in ACCOUNTS:
            Account.objects.create(code=code,name=name,kind=kind,cash=cash,control=code in {'1300','1400','1500','2100','2200','2300','1600'})
        from .masters import seed_masters
        seed_masters(book=Book.objects.first(), account_model=Account)
        from .tally_ledgers import seed_tally_ledgers
        seed_tally_ledgers()
        return self.get(request)


class Masters(AccountingAPIView):
    @transaction.atomic
    def post(self, request, kind):
        access(request.user, write=True)
        p = request.data
        if kind == 'parties':
            require(p.get('kind') in {'customer','supplier'}, 'Select customer or supplier.')
            group = master_group(p, 'asset' if p['kind']=='customer' else 'liability')
            require(type(p.get('createErpCustomer',False)) is bool, 'Choose whether to create an ERP customer.')
            if p.get('createErpCustomer'):
                from .customer_links import link_customer
                require(p['kind']=='customer', 'ERP customer creation is only available for customer ledgers.')
                # Reuse an accepted creation request instead of making a second
                # party on network retries. Canonical serializer checks its data.
                from erp.models import Customer
                from rest_framework import serializers
                key=serializers.UUIDField().run_validation(p.get('creationKey'))
                canonical=Customer.objects.filter(creation_key=key).first()
                obj=Party.objects.filter(source=f'customer:{canonical.pk}').first() if canonical else None
                if obj:
                    require(obj.name==text(p.get('name'),200) and obj.group_id==(group.pk if group else None), 'This customer request was accepted with different ledger details.')
                else: obj=Party.objects.create(name=text(p.get('name'),200),kind=p['kind'],group=group)
                link_customer(obj,p,request.user)
            else:
                name = text(p.get('name'),200)
                if p.get('reuseSupplier') is True:
                    require(p['kind']=='supplier' and group is None, 'Quick creation is for supplier ledgers.')
                    # Serialize quick creation so a retried save can select the same supplier.
                    require(Book.objects.select_for_update().filter(pk=1).first() is not None,
                            'Configure the accounting book first.')
                    matches = list(Party.objects.filter(kind='supplier',name__iexact=name).order_by('pk')[:2])
                    require(len(matches)<2, 'More than one supplier has this name. Select the correct supplier from the dropdown.')
                    obj = matches[0] if matches else Party.objects.create(name=name,kind='supplier')
                else:
                    obj = Party.objects.create(name=name,kind=p['kind'],group=group)
            return Response({'id':obj.pk,'source':obj.source,'name':obj.name})
        if kind == 'customer-link':
            from .customer_links import link_customer
            require(type(p.get('party')) is int, 'Select an accounting customer ledger.')
            obj=Party.objects.select_for_update().filter(pk=p['party'],kind='customer').first()
            require(obj is not None, 'Select a customer ledger.')
            link_customer(obj,p,request.user)
            return Response({'id':obj.pk,'source':obj.source})
        if kind == 'accounts':
            access(request.user, admin=True)
            require(p.get('kind') in {'asset','liability','equity','income','expense'}, 'Select an account type.')
            require(type(p.get('cash',False)) is bool and (not p.get('cash') or p['kind']=='asset'), 'Cash/bank accounts must be assets.')
            try:
                obj = Account.objects.create(code=text(p.get('code'),30),name=text(p.get('name'),150),kind=p['kind'],cash=p.get('cash',False),group=master_group(p,p['kind']))
            except IntegrityError:
                raise ValidationError('Account code already exists.')
            return Response({'id':obj.pk})
        access(request.user, admin=True)
        if kind in {'group-update', 'group-delete'}:
            require(type(p.get('group')) is int, 'Select a saved account group.')
            groups = {g.pk: g for g in AccountGroup.objects.select_for_update().order_by('pk')}
            obj = groups.get(p['group'])
            require(obj is not None, 'This group no longer exists.')
            require(obj.name == p.get('expectedName') and obj.parent_id == p.get('expectedParent'),
                    'This group has changed. Refresh Masters and try again.')
            if kind == 'group-delete':
                try:
                    with transaction.atomic():
                        obj.delete()
                except (ProtectedError, IntegrityError):
                    raise ValidationError('Move the ledgers and subgroups out of this group before deleting it.')
                return Response({'detail': 'Group deleted.'})
            parent = master_group({'group': p.get('parent')}, obj.kind)
            ancestor = parent
            seen = {obj.pk}
            while ancestor is not None:
                require(ancestor.pk not in seen, 'Choose a parent outside this group and its subgroups.')
                seen.add(ancestor.pk)
                ancestor = groups.get(ancestor.parent_id)
            obj.name = text(p.get('name'), 150)
            obj.parent = parent
            try:
                with transaction.atomic():
                    obj.save(update_fields=['name', 'parent'])
            except IntegrityError:
                raise ValidationError('An account group with this name already exists.')
            return Response({'id': obj.pk})
        if kind == 'pnl-classification':
            require(isinstance(p.get('account'),str), 'Select a saved ledger code.')
            obj=Account.objects.select_for_update().filter(pk=p.get('account'),kind__in=['income','expense']).first()
            require(obj is not None, 'Select an income or expense ledger.')
            require('expectedSection' in p and p['expectedSection']==obj.pnl_section, 'The P&L classification changed. Reload before updating.')
            allowed={'','sales','other_income'} if obj.kind=='income' else {'','cost_of_sales','direct_expense','indirect_expense'}
            section=p.get('section')
            require(isinstance(section,str) and section in allowed, 'Choose a P&L section matching the ledger classification.')
            require(obj.code not in {'4100','5100'} or section=={'4100':'sales','5100':'cost_of_sales'}[obj.code], 'Standard sales and cost-of-goods-sold accounts retain their posting purpose.')
            obj.pnl_section=section;obj.save(update_fields=['pnl_section'])
            return Response({'id':obj.pk,'pnl_section':section})
        if kind in {'ledger-update', 'ledger-delete'}:
            from django.db.models.deletion import ProtectedError
            model = Account if p.get('ledgerType') == 'account' else Party if p.get('ledgerType') == 'party' else None
            require(model is not None, 'Select a ledger type.')
            require((model is Account and isinstance(p.get('ledger'), str)) or
                    (model is Party and type(p.get('ledger')) is int), 'Select a saved ledger.')
            allowed = {'ledgerType', 'ledger', 'expectedName', 'expectedGroup', 'name', 'group'} if kind == 'ledger-update' else {'ledgerType', 'ledger', 'expectedName', 'expectedGroup'}
            require(not set(p) - allowed, 'Ledger identity, classification, cash status and ERP links cannot be changed here.')
            obj = model.objects.select_for_update().filter(pk=p['ledger']).first()
            require(obj is not None, 'This ledger no longer exists. Reload the ledger list.')
            require(p.get('expectedName') == obj.name and 'expectedGroup' in p and p['expectedGroup'] == obj.group_id,
                    'This ledger changed. Reload before saving or deleting.')
            if kind == 'ledger-update':
                expected = obj.kind if model is Account else 'asset' if obj.kind == 'customer' else 'liability'
                obj.name = text(p.get('name'), 150 if model is Account else 200)
                obj.group = master_group(p, expected)
                obj.save(update_fields=['name', 'group'])
                return Response({'id': obj.pk})
            require(not PostingEvent.objects.filter(document__isnull=True, cancelled=False).exists(),
                    'Resolve the posting queue before deleting ledgers; pending transactions may reference them.')
            if model is Party:
                require(not obj.source, 'ERP-linked ledgers cannot be deleted. Their customer or supplier identity must be preserved.')
            else:
                require(not obj.control and obj.code not in {row[0] for row in ACCOUNTS},
                        'Built-in and control accounts cannot be deleted.')
                require(not Book.objects.filter(led_account=obj.code).exists(), 'The configured LED account cannot be deleted.')
            try:
                with transaction.atomic():
                    obj.delete()
            except ProtectedError:
                raise ValidationError('This ledger has financial history and cannot be deleted, even when its balance is zero.')
            return Response({'detail': 'Unused ledger deleted.'})
        if kind == 'group-membership':
            model = Account if p.get('ledgerType')=='account' else Party if p.get('ledgerType')=='party' else None
            require(model is not None, 'Select a ledger type.')
            require((model is Account and isinstance(p.get('ledger'),str)) or
                    (model is Party and type(p.get('ledger')) is int), 'Select a valid ledger reference.')
            obj = model.objects.select_for_update().filter(pk=p.get('ledger')).first()
            require(obj is not None, 'Select an existing ledger.')
            expected = obj.kind if model is Account else 'asset' if obj.kind=='customer' else 'liability'
            obj.group = master_group(p, expected)
            obj.save(update_fields=['group'])
            return Response({'id':obj.pk, 'group':obj.group_id})
        try:
            if kind == 'groups':
                require(p.get('kind') in {'asset','liability','equity','income','expense'}, 'Select a group classification.')
                parent = master_group({'group':p.get('parent')}, p['kind'])
                obj = AccountGroup.objects.create(name=text(p.get('name'),150),kind=p['kind'],parent=parent)
            elif kind == 'cost-categories':
                obj = CostCategory.objects.create(name=text(p.get('name'),150))
            elif kind == 'currencies':
                import re
                code = p.get('code')
                require(isinstance(code,str) and re.fullmatch('[A-Z]{3}',code), 'Use a three-letter uppercase currency code.')
                symbol = p.get('symbol','')
                require(isinstance(symbol,str) and len(symbol)<=12, 'Currency symbol must be at most 12 characters.')
                display = {}
                for field in ('decimal_places','words_decimal_places'):
                    value=p.get(field,2)
                    require(type(value) is int and 0 <= value <= 6, 'Decimal places must be a whole number between 0 and 6.')
                    display[field]=value
                for field in ('show_in_millions','suffix_symbol','space_between'):
                    value=p.get(field,False)
                    require(type(value) is bool, 'Currency display flags must be Yes or No.')
                    display[field]=value
                word=p.get('decimal_word','')
                require(isinstance(word,str) and len(word)<=100, 'The decimal amount word must be at most 100 characters.')
                display['decimal_word']=word.strip()
                obj = Currency.objects.create(code=code,name=text(p.get('name'),100),symbol=symbol,**display)
            elif kind == 'voucher-types':
                from .masters import BASE_VOUCHERS
                require(p.get('baseKind') in BASE_VOUCHERS, 'Choose a supported voucher behaviour.')
                numbering=p.get('numbering','manual');require(numbering in {'manual','automatic'},'Choose manual or automatic numbering.')
                padding=p.get('padding',6);next_number=p.get('nextNumber',1)
                require(type(padding) is int and 1<=padding<=12 and type(next_number) is int and 1<=next_number<=10**12,'Enter a valid number width and start number.')
                obj = VoucherType.objects.create(name=text(p.get('name'),100),base_kind=p['baseKind'],numbering=numbering,prefix=str(p.get('prefix',''))[:20],padding=padding,next_number=next_number)
            else:
                raise ValidationError('Unknown master type.')
        except IntegrityError:
            raise ValidationError('A master with this name or code already exists.')
        return Response({'id':obj.pk},status=201)


def master_group(payload, expected):
    value = payload.get('group')
    if value in (None, ''): return None
    require(type(value) is int, 'Select a saved account group.')
    group = AccountGroup.objects.filter(pk=value).first()
    require(group is not None and group.kind==expected, 'Group classification must match the ledger or parent group.')
    return group


class Commands(AccountingAPIView):
    def post(self, request):
        access(request.user, write=True)
        try:
            d = post(request.data,request.user)
        except IntegrityError:
            raise ValidationError('Duplicate document number or concurrent command. Reload before retrying.')
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValidationError('Complete all required fields with valid types and references.')
        return Response(document_data(d),status=201)


class VoucherDelete(AccountingAPIView):
    @transaction.atomic
    def delete(self, request, pk):
        access(request.user, write=True)
        book = Book.objects.select_for_update().first()
        require(book is not None, 'Configure the accounting book first.')
        voucher = Document.objects.select_for_update().filter(pk=pk).first()
        if voucher is None:
            return Response(status=204)
        require(not book.closed_through or voucher.date > book.closed_through,
                'This voucher is in a closed period.')
        require(not voucher.source and not voucher.valuations.exists(),
                'This voucher is linked to an operational record or stock valuation. Correct it through the source workflow.')
        require(not voucher.reversal_of_id and not hasattr(voucher, 'reversal'),
                'This voucher is part of a reversal. Its linked entries must be resolved together.')
        try:
            # The explicit delete action is the only exception to posted row immutability.
            # Django protects dependent rows and the transaction rolls back on failure.
            JournalLine._base_manager.filter(document_id=pk).delete()
            DocumentLine.objects.filter(document_id=pk).delete()
            Document._base_manager.filter(pk=pk).delete()
        except ProtectedError:
            raise ValidationError('This voucher has linked payments, allocations, or other accounting records. Resolve those links before deleting it.')
        return Response(status=204)


class ReceiptInvoices(AccountingAPIView):
    def get(self, request):
        access(request.user, write=True)
        when = day(request.query_params.get('date'))
        customer = request.query_params.get('customer', '')
        require(customer.isdecimal() and len(customer) <= 18, 'Select a customer ledger.')
        history = request.query_params.get('history') == 'true'
        invoices = Document.objects.filter(
            kind='invoice', party_id=customer, party__kind='customer', date__lte=when,
            reversal__isnull=True,
        ).order_by('date', 'pk')
        payment_types = {}
        if history:
            from erp.models import SharedEntry
            snapshot = SharedEntry.objects.filter(pk='invoices').first()
            if snapshot:
                payment_types = {
                    'invoice:'+str(row['id']): (row.get('dispatchPayment') or {}).get('kind')
                    for row in snapshot.content
                }
        else:
            invoices = invoices.filter(currency=request.query_params.get('currency'))
        rows = []
        for invoice in invoices:
            balance = outstanding(invoice)
            if history or balance > 0:
                rows.append({
                    'id': invoice.pk, 'number': invoice.number, 'date': str(invoice.date),
                    'currency': invoice.currency, 'outstanding': str(balance),
                    **({
                        'total': str(invoice.total), 'paid': str(invoice.total - balance),
                        'paymentType': invoice.trade_payment or payment_types.get(invoice.source) or '',
                    } if history else {}),
                    'items': list(invoice.items.values('id', 'description')),
                })
        return Response(rows)


class Reports(AccountingAPIView):
    def get(self,request):
        access(request.user)
        return Response(report(request.query_params.get('start'),request.query_params.get('end'),request.query_params.get('party'),request.query_params.get('account')))


class ClosePeriod(AccountingAPIView):
    @transaction.atomic
    def post(self,request):
        access(request.user, admin=True)
        b = Book.objects.select_for_update().first()
        require(b is not None, 'Configure accounting first.')
        when = day(request.data.get('date'))
        require(when >= b.start_date and (not b.closed_through or when > b.closed_through), 'Close date must advance the existing lock.')
        b.closed_through = when; b.save(update_fields=['closed_through'])
        return Response({'closedThrough':str(when)})


class PostingQueue(AccountingAPIView):
    def get(self,request):
        access(request.user)
        from .receipt_costs import resolve_receipt_cost
        rows=[]
        for e in PostingEvent.objects.filter(document__isnull=True,cancelled=False).order_by('created_at'):
            payload=resolve_receipt_cost(e.source,e.payload)
            needs_cost = payload.get('kind') == 'stock-receipt' and payload.get('value') in (None, '')
            error=RECEIPT_COST_REQUIRED if needs_cost else '' if payload!=e.payload else e.error
            rows.append({'source':e.source,'payload':payload,'error':error,'createdAt':e.created_at.isoformat()})
        return Response(rows)

    @transaction.atomic
    def post(self,request):
        access(request.user,write=True)
        e=PostingEvent.objects.select_for_update().filter(pk=request.data.get('source'),document__isnull=True,cancelled=False).first()
        require(e is not None, 'Select an unposted source event.')
        from .receipt_costs import resolve_receipt_cost
        p=resolve_receipt_cost(e.source,e.payload)
        if p.get('kind')=='stock-receipt' and p.get('value') in (None,''):
            p['value']=request.data.get('value')
        # Only genuinely absent inputs may be supplied; source quantities/prices
        # and identities cannot be overwritten from the accounting screen.
        if p.get('blocked'):
            if p['blocked'].startswith('LED account'):
                b=Book.objects.first()
                require(bool(b.led_account),'Configure the LED liability account in Setup first.')
                for row in p['items']:
                    if row.get('description')=='LED levy':row['taxAccount']=b.led_account
                p.pop('blocked')
            else:
                require(p.get('blocked','').startswith('Map this invoice'), p['blocked'])
                p['party']=request.data.get('party'); p.pop('blocked')
        if p['kind']=='stock-receipt' and p.get('value') in (None, ''):
            p['value']=request.data.get('value')
            require(p['value'] not in (None, ''), RECEIPT_COST_REQUIRED)
        if p.get('currency') and Book.objects.first().currency != p['currency']:
            p['fx']=request.data.get('fx') or p.get('fx')
            require(p['fx'] not in (None, ''), 'Enter the exchange rate to the reporting currency.')
            if p['kind']=='stock-receipt':
                from .services import dec, money
                p['value']=str(money(dec(p['value'])*dec(p['fx'],8,True))); p['currency']=Book.objects.first().currency; p['fx']='1'
        if p['kind']=='invoice' and not p.get('party'):
            p['party']=request.data.get('party')
        d=post(p,request.user,source=e.source)
        e.document=d; e.error=''; e.payload=p; e.save(update_fields=['document','error','payload'])
        return Response(document_data(d))


class TaxMapping(AccountingAPIView):
    @transaction.atomic
    def post(self,request):
        access(request.user,admin=True)
        from .services import account
        b=Book.objects.select_for_update().first()
        require(b is not None,'Configure accounting first.')
        code=request.data.get('ledAccount')
        require(account(code).kind=='liability','LED must map to a liability account.')
        b.led_account=code;b.save(update_fields=['led_account'])
        return Response({'ledAccount':code})


class ImportMasters(AccountingAPIView):
    def initial(self, request, *args, **kwargs):
        super().initial(request,*args,**kwargs)
        from .scope import company_id
        require(company_id()==1,'Operational ERP source records belong to the original company. Use manual vouchers for this company.')

    @transaction.atomic
    def post(self,request):
        access(request.user,write=True)
        from erp.models import Customer, Supplier
        for model,kind in [(Customer,'customer'),(Supplier,'supplier')]:
            for row in model.objects.filter(is_active=True):
                Party.objects.get_or_create(source=f'{kind}:{row.pk}',defaults={'name':row.name,'kind':kind})
        return Response({'detail':'Canonical customers and suppliers linked by stable IDs; names were not merged.'})


class PurchaseBills(AccountingAPIView):
    def initial(self, request, *args, **kwargs):
        super().initial(request,*args,**kwargs)
        from .scope import company_id
        require(company_id()==1,'Operational ERP source records belong to the original company. Use manual vouchers for this company.')

    def get(self,request):
        access(request.user)
        from erp.models import PurchaseOrder
        from .models import DocumentLine
        from .services import ZERO
        rows=[]
        for order in PurchaseOrder.objects.prefetch_related('lines').order_by('-order_date','-pk')[:500]:
            lines=[]
            for line in order.lines.all():
                billed=sum((i.quantity for i in DocumentLine.objects.filter(item=f'purchase-line:{line.pk}',document__kind='bill',document__reversal__isnull=True)),ZERO)
                lines.append({'id':line.pk,'description':line.description,'unit':line.unit,'quantity':str(line.quantity),'price':str(line.unit_price),'remaining':str(line.quantity-billed)})
            rows.append({'id':order.pk,'number':order.number,'supplier':order.supplier_name,'currency':order.currency,'date':str(order.order_date),'lines':lines})
        return Response(rows)

    @transaction.atomic
    def post(self,request):
        access(request.user,write=True)
        from erp.models import PurchaseOrder
        from .models import DocumentLine
        from .services import ZERO, dec
        b=Book.objects.select_for_update().first()
        require(b is not None,'Configure accounting first.')
        order=PurchaseOrder.objects.select_for_update().filter(pk=request.data.get('purchaseOrder')).first()
        require(order is not None,'Select a saved purchase order.')
        p=request.data
        # A replay is handled by the command before recalculating remaining scope.
        previous=Document.objects.filter(command=p.get('commandId')).first()
        if previous:
            require(previous.actor_id==request.user.pk and previous.source==f'purchase-bill:{order.pk}:{p.get("number")}', 'Command ID belongs to a different bill.')
            expected={i.item.removeprefix('purchase-line:'):i.quantity for i in previous.items.all()}
            supplied={str(k):dec(v,6) for k,v in p.get('quantities',{}).items() if dec(v,6)>0}
            require(expected==supplied and previous.date==day(p.get('date')) and previous.party_id==p.get('party') and previous.fx==dec(p.get('fx','1'),8,True), 'This command was already accepted with different bill details.')
            require(all(i.tax==dec(p.get('taxes',{}).get(i.item.removeprefix('purchase-line:'),'0')) for i in previous.items.all()),'This bill was already accepted with different tax amounts.')
            return Response(document_data(previous))
        requested=p.get('quantities',{})
        require(isinstance(requested,dict),'Supply quantities by purchase-line ID.')
        require(isinstance(p.get('taxes',{}),dict),'Supply tax amounts by purchase-line ID.')
        items=[]
        for line in order.lines.all():
            qty=dec(requested.get(str(line.pk),'0'),6)
            if not qty:continue
            billed=sum((i.quantity for i in DocumentLine.objects.filter(item=f'purchase-line:{line.pk}',document__kind='bill',document__reversal__isnull=True)),ZERO)
            require(qty <= line.quantity-billed,'Billed quantity exceeds this purchase line’s remaining scope.')
            items.append({'item':f'purchase-line:{line.pk}','description':line.description,'quantity':str(qty),'unit':line.unit,'price':str(line.unit_price),'tax':str(dec(p.get('taxes',{}).get(str(line.pk),'0'))),'account':'2300' if line.stock_item_id else '6100'})
        payload={k:p[k] for k in ['commandId','number','date','party','fx'] if k in p}
        payload.update(kind='bill',currency=order.currency,items=items,notes=f'Supplier bill matched to {order.number}; explicit tax amounts are recoverable input tax.')
        doc=post(payload,request.user,source=f'purchase-bill:{order.pk}:{p.get("number")}')
        return Response(document_data(doc),status=201)


class CaptureSources(AccountingAPIView):
    def initial(self, request, *args, **kwargs):
        super().initial(request,*args,**kwargs)
        from .scope import company_id
        require(company_id()==1,'Operational ERP source records belong to the original company. Use manual vouchers for this company.')

    @transaction.atomic
    def post(self,request):
        access(request.user,write=True)
        from erp.models import SharedEntry, PurchaseOrder, GoodsReceivedNote
        from inventory.models import RawMovement
        from .integration import shared_saved, purchase_received
        from .signals import raw_movement
        b=Book.objects.select_for_update().first()
        require(b is not None,'Configure accounting first.')
        invoices=SharedEntry.objects.filter(pk='invoices').first()
        shared_saved('invoices',[i for i in (invoices.content if invoices else []) if i['date']>=str(b.start_date)],None,request.user)
        ledger=SharedEntry.objects.filter(pk='inventory-ledger').first()
        shared_saved('inventory-ledger',{'dispatches':[d for d in (ledger.content if ledger else {}).get('dispatches',[]) if d['date']>=str(b.start_date)],'movements':[m for m in (ledger.content if ledger else {}).get('movements',[]) if m['date']>=str(b.start_date)]},None,request.user)
        for order in PurchaseOrder.objects.filter(order_date__gte=b.start_date,receipt_method='immediate'):
            purchase_received(order,request.user)
        for note in GoodsReceivedNote.objects.filter(receipt_date__gte=b.start_date).select_related('purchase_order'):
            purchase_received(note.purchase_order,request.user,note)
        for movement in RawMovement.objects.filter(date__gte=b.start_date).select_related('material','created_by'):
            raw_movement(RawMovement,movement,True)
        return Response({'detail':'Eligible saved source events captured. Missing accounting inputs remain in Posting Queue.'})
