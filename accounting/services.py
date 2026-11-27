"""Atomic accounting commands. No browser-computed totals are authoritative."""
import hashlib
import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import UUID

from django.db import transaction
from django.db.models import Sum, Q
from rest_framework.exceptions import ValidationError

from .scope import scoped_key, local_code
from .models import Book, Account, Party, Document, DocumentLine, JournalLine, Allocation, StockValue, ValueMovement, CostAssignment, VoucherType, CostCategory

ZERO = Decimal('0')
CENT = Decimal('.01')
RECEIPT_COST_REQUIRED = 'Enter the total receipt cost to post this stock receipt.'
ACCOUNTS = [
    ('1100', 'Cash', 'asset', True), ('1200', 'Bank', 'asset', True),
    ('1300', 'Customer receivables', 'asset', False), ('1400', 'Inventory', 'asset', False),
    ('1500', 'Recoverable purchase tax', 'asset', False),
    ('2100', 'Supplier payables', 'liability', False), ('2200', 'Sales tax payable', 'liability', False),
    ('2300', 'Goods received clearing', 'liability', False), ('3100', 'Opening equity', 'equity', False),
    ('4100', 'Sales', 'income', False), ('4200', 'Exchange differences', 'income', False),
    ('5100', 'Cost of goods sold', 'expense', False), ('6100', 'General expenses', 'expense', False),
    ('1600', 'Work in progress', 'asset', False),
]


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def dec(value, places=2, positive=False):
    try:
        require(not isinstance(value, bool), 'Invalid numeric value.')
        n = Decimal(str(value))
        require(n.is_finite() and ZERO <= n <= Decimal('1e14') and (not positive or n > 0), 'Enter a finite nonnegative amount (maximum 100 trillion).')
        require(n == n.quantize(Decimal(1).scaleb(-places)), f'Use at most {places} decimal places.')
        return n
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError('Enter a valid decimal number.')


def money(value):
    require(value.is_finite() and abs(value) <= Decimal('1e20'), 'Amount exceeds the supported accounting range.')
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def day(value):
    try:
        result = date.fromisoformat(value)
        require(result.isoformat() == value, 'Use YYYY-MM-DD dates.')
        return result
    except (TypeError, ValueError):
        raise ValidationError('Enter a valid date (YYYY-MM-DD).')


def text(value, limit=250):
    require(isinstance(value, str) and bool(value.strip()) and len(value) <= limit and not re.search(r'[\x00-\x1f]', value), 'Enter nonempty text within the field length limit.')
    return value.strip()


def account(code, kind=None, cash=None):
    a = Account.objects.filter(pk=scoped_key(code)).first()
    require(a is not None and (kind is None or a.kind == kind) and (cash is None or a.cash == cash), 'Select an appropriate account.')
    return a


def journal(doc, code, signed, party=None, foreign=ZERO):
    if not signed:
        return
    JournalLine.objects.create(document=doc, account=account(code), party=party,
        debit=max(signed, ZERO), credit=max(-signed, ZERO), foreign_amount=foreign)


def outstanding(doc, as_of=None):
    if doc.kind in {'invoice','bill'} and doc.trade_payment=='cash':return ZERO
    rows = doc.settlements.select_related('payment').all()
    allocated = sum((a.amount for a in rows if (not as_of or (a.date or a.payment.date) <= as_of) and (not hasattr(a.payment,'reversal') or (as_of and a.payment.reversal.date > as_of))), ZERO)
    credits = sum((a.total for a in doc.adjustments.select_related('reversal') if (not as_of or a.date<=as_of) and (not hasattr(a,'reversal') or (as_of and a.reversal.date>as_of))),ZERO)
    return max(ZERO,doc.total - allocated - credits)


def unit_key(unit):
    # Cosmetic spelling only; never infer carton/piece/weight conversions.
    return unit.strip().casefold()


def stock_move(doc, item, unit, qty, value=None):
    require(not item.startswith('inventory:'),'Use Inventory management for tracked items so quantities and cost layers remain reconciled.')
    from .valuation_items import catalog_unit
    expected_unit = catalog_unit(item)
    require(not expected_unit or unit_key(unit) == unit_key(expected_unit), f'{item}: item unit is {expected_unit}; received {unit}. Select the item to use its automatic unit. No unit conversion is performed.')
    item = scoped_key(item)
    stock = StockValue.objects.select_for_update().filter(pk=item).first()
    if not stock:
        require(qty > 0 and value is not None, f'Opening quantity/value required for {item}.')
        stock = StockValue.objects.create(item=item, unit=unit, last_date=doc.date)
    require(unit_key(stock.unit) == unit_key(unit), f'{item}: existing accounting valuation uses {stock.unit}, but this movement uses {unit}. Reconcile the earlier valuation; existing quantities cannot be relabeled or converted automatically.')
    require(doc.date >= stock.last_date, f'{item}: valuation date {doc.date} is before the latest valued movement on {stock.last_date}. Backdated valuation would invalidate later costs. Review the valuation history before correcting it.')
    if qty < 0:
        require(stock.quantity >= -qty, f'Insufficient valued stock: {item}. Set reconciled opening values first.')
        value = -stock.value if stock.quantity == -qty else -money(stock.value * -qty / stock.quantity)
    require(value is not None and stock.value + value >= 0, 'Invalid stock value.')
    stock.quantity += qty; stock.value += value; stock.last_date = doc.date
    stock.save()
    ValueMovement.objects.create(document=doc, stock=stock, quantity=qty, value=value)
    return value


@transaction.atomic
def post(payload, user, source=None):
    require(isinstance(payload, dict), 'Supply an accounting command object.')
    try:
        command = UUID(str(payload['commandId']))
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
    except (KeyError, ValueError, TypeError):
        raise ValidationError('Supply a valid commandId UUID and finite JSON fields.')
    # Serialize all commands against the book, including first writes, allocations,
    # period close and stock valuation. Keep this lock before reading balances.
    book = Book.objects.select_for_update().first()
    require(book is not None, 'Configure the accounting book first.')
    existing = Document.objects.filter(command=command).first()
    if existing:
        require(existing.digest == digest and existing.actor_id == user.pk, 'Command ID was used for different details or another account.')
        return existing
    if source:
        require(not Document.objects.filter(source=source).exists(), 'This source document is already posted.')
    kind = payload.get('kind')
    require(kind in {'invoice', 'bill', 'receipt', 'payment', 'allocate', 'expense', 'transfer', 'opening', 'stock-receipt', 'stock-issue', 'reverse', 'assign-cost', 'journal', 'credit-note', 'debit-note'}, 'Unsupported accounting command.')
    voucher_type = None; cost_category = None
    if payload.get('voucherType') not in (None, ''):
        require(type(payload['voucherType']) is int, 'Select a saved voucher type.')
        voucher_type = VoucherType.objects.filter(pk=payload['voucherType'],base_kind=kind).first()
        require(voucher_type is not None, 'Voucher type must match this transaction behaviour.')
    if payload.get('costCategory') not in (None, ''):
        require(type(payload['costCategory']) is int, 'Select a saved cost category.')
        cost_category = CostCategory.objects.filter(pk=payload['costCategory']).first()
        require(cost_category is not None, 'Select a valid cost category.')
    when = day(payload.get('date'))
    require(when >= book.start_date and (not book.closed_through or when > book.closed_through), 'Date is before cutover or in a closed period.')
    currency = payload.get('currency', book.currency)
    require(isinstance(currency, str) and re.fullmatch('[A-Z]{3}', currency), 'Select a three-letter currency.')
    fx = dec(payload.get('fx', '1'), 8, True)
    require(currency == book.currency or 'fx' in payload, 'An explicit exchange rate is required for foreign currency.')
    require(currency != book.currency or fx == 1, 'Reporting currency exchange rate must be 1.')
    trade_payment = ''
    for key, trade_kind in (('salePayment', 'invoice'), ('purchasePayment', 'bill')):
        if key in payload:
            trade_payment = payload[key]
            require(kind == trade_kind and source is None and trade_payment in ('cash', 'credit'),
                    'Select paid in full or credit for a manual sales or purchase voucher.')
    purchase_method = payload.get('purchaseMethod', '')
    if 'purchaseMethod' in payload:
        require(kind == 'bill' and trade_payment == 'cash' and purchase_method in Document.PurchaseMethod.values,
                'Select a payment method for a paid-in-full purchase.')
    receipt_mode = payload.get('receiptMode', '')
    if 'receiptMode' in payload:
        require(kind == 'receipt' and source is None and receipt_mode in Document.ReceiptMode.values,
                'Select a valid receipt allocation type.')
    paid_trade = trade_payment == 'cash'
    walk_in_sale = paid_trade and kind == 'invoice'
    cash_account = account(payload.get('cashAccount'), cash=True) if paid_trade else None
    party = None
    payment_ledger = None
    if kind in {'payment','receipt'} and payload.get('ledgerAccount'):
        require(not payload.get('party'), 'Select one payment ledger.')
        payment_ledger = account(payload['ledgerAccount'])
        require(not payment_ledger.control, 'Select a party for a control ledger, or use its dedicated valuation workflow.')
    elif kind=='invoice' and payload.get('salePayment')=='cash' and not payload.get('party'):
        account(payload.get('cashAccount'),cash=True)
    elif kind in {'invoice', 'bill', 'receipt', 'payment', 'allocate'}:
        party = Party.objects.filter(pk=payload.get('party')).first()
        require(party is not None and (kind in {'allocate','payment','receipt'} or party.kind == ('customer' if kind in {'invoice', 'receipt'} else 'supplier')), 'Select the correct customer or supplier.')
    customer = None
    if payload.get('customer'):
        customer = Party.objects.filter(pk=payload['customer'], kind='customer').first()
        require(customer is not None, 'Select a valid customer for cost attribution.')
    if kind == 'assign-cost':
        require(customer is not None, 'Select the customer receiving this cost.')
        party = customer
    doc = Document.objects.create(command=command, digest=digest, source=source, kind=kind,
        number=text(payload.get('number'), 80), date=when, currency=currency, fx=fx, party=party,
        total=0, notes=str(payload.get('notes', ''))[:2000], actor=user,
        cash_class='operating' if paid_trade else payload.get('cashClass', 'operating'), trade_payment=trade_payment, purchase_method=purchase_method, receipt_mode=receipt_mode, voucher_type=voucher_type, cost_category=cost_category)
    doc.entry_mode=str(payload.get('entryMode',''))[:12]
    doc.external_number=str(payload.get('supplierInvoiceNumber',''))[:80]
    doc.external_date=day(payload['supplierInvoiceDate']) if payload.get('supplierInvoiceDate') else None
    require(not doc.external_date or doc.external_date<=when,'Supplier invoice date cannot be after the voucher date.')
    require(doc.cash_class in {'operating', 'investing', 'financing'}, 'Select a cash-flow classification.')
    from .models import CostCentre
    if payload.get('costCentre'):
        centre=CostCentre.objects.filter(pk=payload['costCentre']).first()
        require(centre is not None,'Select a cost centre in this company.')
        require(not cost_category or centre.category_id==cost_category.pk,'Cost centre and category must match.')
        doc.cost_centre=centre;doc.cost_category=centre.category
    if kind=='bill' and payload.get('inventoryOrder'):
        from .stock_models import StockOrder, StockEntry
        order=StockOrder.objects.filter(pk=payload['inventoryOrder'],kind='purchase',cancelled=False,party=party).first()
        require(order is not None and order.date<=when,'Select an earlier matching purchase order.')
        require(order.currency==currency,'Use the purchase order currency.')
        qty=sum((dec(row.get('quantity'),6,True) for row in payload.get('items',[])),ZERO)
        received=StockEntry.objects.filter(order=order,kind='receipt',date__lte=when).aggregate(q=Sum('quantity'))['q'] or ZERO
        billed=sum((line.quantity for d in order.bills.filter(kind='bill',reversal__isnull=True) for line in d.items.all()),ZERO)
        require(qty+billed<=received,'Bill quantity exceeds received, unbilled purchase order quantity.')
        require(all(row.get('item')==f'inventory:{order.product_id}' and row.get('unit')==order.product.unit.name for row in payload.get('items',[])),'Bill lines must match the purchase order product and unit.')
        doc.purchase_order=order
    if kind=='receipt' and payload.get('receiptMode'):
        require(payload['receiptMode'] in {'advance','against-ref','new-ref','on-account'},'Choose a valid bill allocation mode.')
        doc.receipt_mode=payload['receiptMode']
        if doc.receipt_mode=='against-ref':require(party and party.kind=='customer' and payload.get('allocations'),'Select an outstanding invoice reference.')
    if kind in {'invoice','bill'}:
        payment_mode=payload.get('salePayment' if kind=='invoice' else 'purchasePayment')
        require(payment_mode in (None,'cash','credit'),'Choose cash or credit.')
        doc.trade_payment=payment_mode or ''
        if kind=='bill' and payment_mode=='cash':
            require(payload.get('purchaseMethod') in {'cash','bank-transfer','cheque','mobile-money','other'},'Choose a purchase payment method.')
            doc.purchase_method=payload['purchaseMethod']
    if kind=='invoice':doc.salesperson=str(payload.get('salesperson','')).strip()[:200]
    if kind in {'invoice','bill'}:
        doc.due_date=day(payload['dueDate']) if payload.get('dueDate') else when
        require(doc.due_date>=when,'Due date cannot precede the voucher date.')
        doc.annual_interest_rate=dec(payload.get('annualInterestRate','0'),4)
        require(doc.annual_interest_rate<=10000,'Annual interest rate cannot exceed 10000%.')

    if kind in {'invoice', 'bill', 'expense'}:
        items = payload.get('items')
        require(isinstance(items, list) and 1 <= len(items) <= 200 and all(isinstance(i, dict) for i in items), 'Enter 1–200 item lines.')
        total = ZERO
        for row in items:
            qty, price, tax = dec(row.get('quantity'), 6, True), dec(row.get('price'), 6), dec(row.get('tax', '0'))
            net = dec(row['sourceNet']) if source and 'sourceNet' in row else money(qty * price)
            total += net + tax
            line = DocumentLine.objects.create(document=doc, item=str(row.get('item', ''))[:120],
                description=text(row.get('description')), quantity=qty, unit=str(row.get('unit', ''))[:30], price=price,original_price=dec(row.get('originalPrice',str(price)),6),discount_rate=dec(row.get('discountRate','0'),4), net=net, tax=tax)
            if kind == 'invoice':
                a=account((row.get('account') if payload.get('entryMode') in {'item','accounting'} else None) or payload.get('salesAccount') or '4100',kind='income')
                journal(doc,a.pk,-money(net*fx),party)
                default_tax=row.get('taxAccount','2200') if source else '2200'
            else:
                target = row.get('account', '6100')
                a = account(target)
                require((not a.control and not a.cash and a.kind in {'expense', 'asset'}) or (kind == 'bill' and local_code(target) == '2300'), 'Select an expense/asset category or goods-received clearing for a matched stock bill.')
                require(not customer or a.kind == 'expense', 'Customer costs must use expense categories, not assets or clearing.')
                journal(doc,target,money(net*fx),customer)
                default_tax='1500'
            line.category=a
            components=row.get('taxComponents')
            require(components is None or (isinstance(components,list) and len(components)<=8),'Use at most eight tax components.')
            components=components if components is not None else ([{'account':default_tax,'amount':str(tax)}] if tax else [])
            require(sum((dec(c.get('amount')) for c in components),ZERO)==tax,'Tax components must equal the line tax amount.')
            saved=[]
            for component in components:
                tax_ledger=account(component.get('account'));amount=dec(component.get('amount'))
                require(tax_ledger.kind=='liability' if kind=='invoice' else (tax_ledger.kind=='asset' and not tax_ledger.cash and (not tax_ledger.control or local_code(tax_ledger.pk)=='1500')),'Choose an output-tax liability or recoverable input-tax asset ledger.')
                item={'account':tax_ledger.pk,'name':tax_ledger.name,'amount':str(amount)}
                if component.get('rate') is not None:
                    rate=dec(component['rate'],4);require(rate<=100 and money(net*rate/100)==amount,'Tax amount does not match the entered rate.')
                    item['rate']=str(rate)
                saved.append(item);journal(doc,tax_ledger.pk,money(amount*fx)*(-1 if kind=='invoice' else 1))
            line.tax_components=saved;line.save(update_fields=['category','tax_components'])
        doc.total = money(total)
        require(doc.total > 0, 'Document total must be positive.')
        paid=(kind=='invoice' and payload.get('salePayment')=='cash') or (kind=='bill' and payload.get('purchasePayment')=='cash')
        control=account(payload.get('cashAccount'),cash=True).pk if paid or kind=='expense' else '1300' if kind=='invoice' else '2100'
        signed = money(doc.total * fx) * (1 if kind == 'invoice' else -1)
        foreign = doc.total if kind == 'invoice' else -doc.total
        if cash_account:
            journal(doc, cash_account.pk, signed, foreign=foreign)
        else:
            journal(doc, control, signed, party, foreign)
    elif kind in {'credit-note','debit-note'}:
        original=Document.objects.select_for_update().filter(pk=payload.get('document'),kind='invoice' if kind=='credit-note' else 'bill').first()
        require(original is not None and original.date<=when and not hasattr(original,'reversal'),'Select an active earlier sales invoice or purchase bill in this company.')
        require(currency==original.currency and fx==original.fx,'Use the original document currency and exchange rate.')
        require(bool(doc.notes.strip()),'Record the return or adjustment reason.')
        doc.party=original.party;doc.adjustment_of=original
        doc.cost_centre=original.cost_centre;doc.cost_category=original.cost_category
        rows=payload.get('items')
        require(isinstance(rows,list) and 1<=len(rows)<=200,'Select original lines and returned quantities.')
        seen=set();doc.total=ZERO
        for row in rows:
            line=original.items.filter(pk=row.get('originalLine')).first()
            require(line is not None and line.pk not in seen,'Select each original line once.')
            seen.add(line.pk);qty=dec(row.get('quantity'),6,True)
            prior=DocumentLine.objects.filter(original_line=line).select_related('document__reversal')
            active=[r for r in prior if not hasattr(r.document,'reversal')]
            used=sum((r.quantity for r in active),ZERO)
            require(qty+used<=line.quantity,'Return quantity exceeds the remaining original quantity.')
            remaining=qty+used==line.quantity
            net=line.net-sum((r.net for r in active),ZERO) if remaining else money(line.net*qty/line.quantity)
            tax=line.tax-sum((r.tax for r in active),ZERO) if remaining else money(line.tax*qty/line.quantity)
            DocumentLine.objects.create(document=doc,original_line=line,item=line.item,description=line.description,quantity=qty,unit=line.unit,price=line.price,net=net,tax=tax,category=line.category)
            doc.total+=net+tax
            sign=-1 if kind=='credit-note' else 1
            target=(line.category_id or '4100') if kind=='credit-note' else line.category_id
            require(target is not None,'Original purchase line has no ledger category.')
            journal(doc,target,-sign*money(net*fx),original.party if kind=='credit-note' else None)
            if line.tax_components:
                budgets=[dec(c['amount'])-sum((dec(r.tax_components[i]['amount']) for r in active if len(r.tax_components)>i),ZERO) for i,c in enumerate(line.tax_components)]
                left=tax;returned=[]
                for i,component in enumerate(line.tax_components):
                    preferred=left if i==len(budgets)-1 else money(tax*dec(component['amount'])/line.tax) if line.tax else ZERO
                    part=max(ZERO,min(budgets[i],preferred),left-sum(budgets[i+1:],ZERO))
                    require(part<=budgets[i] and part<=left,'Returned tax exceeds the original component.')
                    left-=part;returned.append({**component,'amount':str(part)})
                    journal(doc,component['account'],-sign*money(part*fx))
                require(left==0,'Returned tax components do not balance.')
                returned_line=doc.items.get(original_line=line);returned_line.tax_components=returned;returned_line.save(update_fields=['tax_components'])
            elif tax:journal(doc,'2200' if kind=='credit-note' else '1500',-sign*money(tax*fx))
        contra='1300' if kind=='credit-note' else '2100'
        if original.trade_payment=='cash':
            cash_line=original.journal.filter(account__cash=True).first()
            require(cash_line is not None,'The original cash invoice has no cash/bank entry.')
            contra=cash_line.account_id;doc.trade_payment='cash'
        journal(doc,contra,(-1 if kind=='credit-note' else 1)*money(doc.total*fx),original.party,(-1 if kind=='credit-note' else 1)*doc.total)
    elif kind in {'receipt', 'payment', 'allocate'}:
        payment_doc=doc
        if kind=='allocate':
            payment_doc=Document.objects.select_for_update().filter(pk=payload.get('paymentDocument'),kind__in=['receipt','payment'],party=party,currency=currency,reversal__isnull=True).first()
            require(payment_doc is not None and payment_doc.date<=when and payment_doc.fx==fx,'Select an earlier active payment with the same party, currency and original FX rate.')
            require(party.kind == ('customer' if payment_doc.kind=='receipt' else 'supplier'), 'This payment is not an allocatable supplier advance.')
            doc.total=ZERO
            sign=1 if payment_doc.kind=='receipt' else -1
        else:
            doc.total = dec(payload.get('amount'), positive=True)
            cash = account(payload.get('cashAccount'), cash=True)
            require(not payment_ledger or payment_ledger.pk != cash.pk, 'Choose different payment and cash ledgers.')
            sign = 1 if kind == 'receipt' else -1
            journal(doc, cash.pk, money(doc.total * fx) * sign)
        # Full payment is recorded in the party control, with unapplied amounts
        # remaining explicit customer/supplier advances in the party ledger.
        if kind!='allocate':journal(doc, payment_ledger.pk if payment_ledger else '1300' if party.kind=='customer' else '2100', -money(doc.total * fx) * sign, party, -doc.total * sign if party else ZERO)
        allocations = payload.get('allocations', [])
        require(isinstance(allocations, list) and len(allocations) <= 200, 'Invalid allocations.')
        if receipt_mode and receipt_mode != Document.ReceiptMode.AGAINST_REF:
            require(not allocations, 'Choose Against Ref to apply this receipt to an existing invoice.')
        require(not allocations or (party and party.kind == ('customer' if sign==1 else 'supplier')), 'Bill allocations require the matching customer or supplier ledger.')
        used = ZERO
        for row in allocations:
            bill = Document.objects.select_for_update().filter(pk=row.get('bill'), kind='invoice' if sign==1 else 'bill', party=party, currency=currency, reversal__isnull=True).first()
            require(bill is not None and bill.date <= when, 'Allocate only to an active earlier invoice/bill for this party and currency.')
            n = dec(row.get('amount'), positive=True)
            require(n <= outstanding(bill), 'Allocation exceeds the outstanding invoice/bill balance.')
            item = None
            if row.get('itemLine'):
                item = bill.items.filter(pk=row['itemLine']).first()
                require(item is not None, 'Allocation item must belong to the selected bill.')
                previous = Allocation.objects.filter(item_line=item, payment__reversal__isnull=True).aggregate(n=Sum('amount'))['n'] or ZERO
                require(n + previous <= item.net + item.tax, 'Item allocation exceeds its value.')
            Allocation.objects.create(payment=payment_doc, bill=bill, item_line=item, amount=n,date=when,recorded_document=doc)
            used += n
            # Settle historical base-currency receivables/payables at bill rate.
            delta = money(n * fx) - money(n * bill.fx)
            journal(doc, '1300' if sign == 1 else '2100', delta * sign, party)
            journal(doc, '4200', -delta * sign)
        if kind=='allocate':
            require(used>0,'Select at least one allocation.')
            allocated=payment_doc.allocations.aggregate(n=Sum('amount'))['n'] or ZERO
            require(allocated<=payment_doc.total,'Allocations exceed the original payment amount.')
        elif receipt_mode == Document.ReceiptMode.AGAINST_REF:
            require(used == doc.total, 'Allocate the full receipt amount against existing invoices.')
        else:require(used <= doc.total, 'Allocations exceed payment amount.')
    elif kind == 'assign-cost':
        require(currency == book.currency, 'Assign costs in reporting currency.')
        line = JournalLine.objects.select_related('document', 'account').filter(pk=payload.get('sourceLine')).first()
        require(line is not None and line.account.kind == 'expense' and line.debit > 0 and not line.party_id,
                'Select an unassigned expense debit.')
        require(line.document.kind not in {'assign-cost', 'reverse'} and not hasattr(line.document, 'reversal'),
                'Select an active original expense, not a reclassification or reversal.')
        require(when >= line.document.date, 'Cost assignment cannot precede the source expense.')
        previous = CostAssignment.objects.filter(source_line=line).select_related('document__reversal')
        require(all(when >= (a.document.reversal.date if hasattr(a.document, 'reversal') else a.document.date)
                    for a in previous), 'Assignment must follow all earlier assignments and their reversals for this source.')
        used = CostAssignment.objects.filter(source_line=line, document__reversal__isnull=True).aggregate(n=Sum('amount'))['n'] or ZERO
        doc.total = dec(payload.get('amount'), positive=True)
        require(doc.total <= line.debit-used, 'Assignment exceeds the remaining unassigned source cost.')
        require(bool(doc.notes.strip()), 'Record the reason for assigning this cost.')
        journal(doc, line.account_id, doc.total, customer)
        journal(doc, line.account_id, -doc.total)
        CostAssignment.objects.create(document=doc, source_line=line, amount=doc.total)
    elif kind == 'transfer':
        doc.total = dec(payload.get('amount'), positive=True)
        require(currency == book.currency, 'Cash transfers currently require reporting currency.')
        a, b = account(payload.get('fromAccount'), cash=True), account(payload.get('toAccount'), cash=True)
        require(a != b, 'Choose different cash/bank accounts.')
        journal(doc, a.pk, -doc.total); journal(doc, b.pk, doc.total)
    elif kind in {'opening', 'journal'}:
        require(currency == book.currency, 'Journal and opening entries use reporting currency.')
        if kind == 'opening': require(when == book.start_date, 'Opening balances must use the cutover date.')
        rows = payload.get('lines')
        require(isinstance(rows, list) and 2 <= len(rows) <= 500, 'Enter a balanced opening journal.')
        for row in rows:
            a = account(row.get('account')); debit, credit = dec(row.get('debit', '0')), dec(row.get('credit', '0'))
            if kind == 'opening': require(a.kind in {'asset','liability','equity'}, 'Opening balances use balance sheet accounts.')
            require((debit > 0) != (credit > 0), 'Each opening line must have only a debit or a credit.')
            p = Party.objects.filter(pk=row.get('party')).first() if row.get('party') else None
            require(not row.get('party') or p is not None, 'Select a valid journal party.')
            require(local_code(a.pk) not in {'1300','2100'} or (p and p.kind == ('customer' if local_code(a.pk) == '1300' else 'supplier')), 'Opening control balances require the correct party.')
            require(local_code(a.pk) != '1400', 'Inventory entries must use the valuation workflow.')
            journal(doc, a.pk, debit-credit, p, debit-credit if p else ZERO)
        doc.total = sum((j.debit for j in doc.journal.all()), ZERO)
    elif kind in {'stock-receipt', 'stock-issue'}:
        require(currency == book.currency, 'Valuation commands use reporting currency.')
        qty = dec(payload.get('quantity'), 6, True)
        item, unit = text(payload.get('item'), 120), text(payload.get('unit'), 30)
        value = None
        if kind == 'stock-receipt':
            require(payload.get('value') not in (None, ''), RECEIPT_COST_REQUIRED)
            value = dec(payload['value'], positive=True)
        moved = stock_move(doc, item, unit, qty if kind == 'stock-receipt' else -qty, value)
        doc.total = abs(moved)
        contra = payload.get('contra', '2300' if kind == 'stock-receipt' else '5100')
        require(local_code(contra) in ({'2300','3100','1600'} if kind == 'stock-receipt' else {'5100','1600','6100'}), 'Select an approved stock contra account.')
        require(not customer or (kind == 'stock-issue' and account(contra).kind == 'expense'), 'Customer stock costs require an expense issue.')
        journal(doc, '1400', moved); journal(doc, contra, -moved, customer)
    elif kind == 'reverse':
        original = Document.objects.select_for_update().filter(pk=payload.get('document')).first()
        require(original is not None and original.kind != 'reverse' and not Document.objects.filter(reversal_of=original).exists() and when >= original.date, 'Select an unreversed original document dated on or before reversal.')
        from .bank_models import BankReconcileLink, BankCheque, BankDepositLine, BankPaymentInstruction
        require(not BankReconcileLink.objects.filter(journal__document=original,active=True).exists(),'Unreconcile this voucher in Banking before reversing it.')
        require(not BankCheque.objects.filter(journal__document=original,status__in=['issued','stopped']).exists(),'Cancel or dishonour the cheque in Banking before reversing its voucher.')
        require(not BankDepositLine.objects.filter(journal__document=original,deposit__cancelled=False).exists(),'Void the deposit slip before reversing this receipt.')
        require(not BankPaymentInstruction.objects.filter(journal__document=original,status__in=['submitted','confirmed']).exists(),'Record the bank rejection or undo confirmed reconciliation before reversing this payment.')
        require(not (original.source or '').startswith('stock-entry:'),'Use a physical stock or stock journal correction in Inventory; its layers must change with the accounts.')
        require(not original.stock_entries.exists(),'Use a linked debit/credit note so the invoice and its physical stock are corrected together.')
        require(not original.adjustments.filter(reversal__isnull=True).exists(),'Reverse active debit/credit notes first.')
        require(not original.settlements.filter(payment__reversal__isnull=True).exists(), 'Reverse allocated payments before reversing an invoice/bill.')
        require(not CostAssignment.objects.filter(source_line__document=original).filter(
                    Q(document__reversal__isnull=True) | Q(document__reversal__date__gt=when)).exists(),
                'Reverse active customer cost assignments before reversing their source expense.')
        require(original.kind!='allocate', 'Reverse the original payment to undo its allocations.')
        for movement in original.valuations.select_related('stock'):
            stock=StockValue.objects.select_for_update().get(pk=movement.stock_id)
            require(when>=stock.last_date,'Inventory reversal cannot precede later valuation movements.')
            if movement.quantity>0:
                require(not ValueMovement.objects.filter(stock=stock,pk__gt=movement.pk).exists(),'Receipt reversal requires no subsequent valuation movements; use a reviewed supplier return workflow otherwise.')
            require(stock.quantity-movement.quantity>=0 and stock.value-movement.value>=0,'Reversal exceeds available valued stock.')
            stock.quantity-=movement.quantity;stock.value-=movement.value;stock.last_date=when;stock.save()
            ValueMovement.objects.create(document=doc,stock=stock,quantity=-movement.quantity,value=-movement.value)
        require(bool(doc.notes.strip()), 'A reversal reason is required.')
        doc.reversal_of = original; doc.total = original.total; doc.currency = original.currency; doc.fx = original.fx; doc.party = original.party; doc.cash_class = original.cash_class
        doc.cost_category = original.cost_category
        doc.cost_centre = original.cost_centre
        for line in original.journal.all():
            journal(doc, line.account_id, line.credit-line.debit, line.party, -line.foreign_amount)
        # Later application of an advance can have its own FX settlement journal.
        # Reverse those differences together with the original payment.
        for allocation_doc in Document.objects.filter(allocation_commands__payment=original).exclude(pk=original.pk).distinct():
            for line in allocation_doc.journal.all():
                journal(doc,line.account_id,line.credit-line.debit,line.party,-line.foreign_amount)
    balances = doc.journal.aggregate(dr=Sum('debit'), cr=Sum('credit'))
    # Explicit rounding account handles only cent differences produced by line FX.
    diff = (balances['dr'] or ZERO) - (balances['cr'] or ZERO)
    if diff and kind in {'invoice','bill','expense','credit-note','debit-note'} and abs(diff) <= CENT * 200:
        journal(doc, '4200', -diff)
    balances = doc.journal.aggregate(dr=Sum('debit'), cr=Sum('credit'))
    require((kind=='allocate' and not balances['dr'] and not balances['cr']) or (balances['dr'] and balances['dr'] == balances['cr']), 'Journal must balance and contain a nonzero posting.')
    require(doc.total <= Decimal('1e20'), 'Document total exceeds the supported range.')
    doc.save()
    return doc
