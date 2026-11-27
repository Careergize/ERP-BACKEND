from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from django.db import transaction
from rest_framework.response import Response
from .api import AccountingAPIView
from .models import Book, Account, Document, DocumentLine, JournalLine
from .scope import local_code
from .services import ZERO, day, require, money
from .views import access


class MIS(AccountingAPIView):
    def get(self,request):
        access(request.user)
        start,end=day(request.query_params.get('start')),day(request.query_params.get('end'))
        require(start<=end,'Select a valid period.')
        from .reports import report, document_data
        current=report(str(start),str(end))
        delta=end-start+timedelta(days=1)
        previous=report(str(start-delta),str(start-timedelta(days=1)))
        docs=Document.objects.filter(date__range=(start,end)).select_related('party','reversal_of','adjustment_of').prefetch_related('items','journal__account')
        sales=[];purchases=[];cash=[];bank=[];ledger=[];monthly=defaultdict(lambda:[ZERO,ZERO]);expenses=defaultdict(lambda:ZERO)
        customer_sales=defaultdict(lambda:ZERO);product_sales=defaultdict(lambda:ZERO);person_sales=defaultdict(lambda:ZERO)
        customer_refs=defaultdict(set);product_refs=defaultdict(set);person_refs=defaultdict(set);month_refs=defaultdict(set);expense_refs=defaultdict(set);cash_classes=defaultdict(lambda:[ZERO,ZERO]);class_refs=defaultdict(set)
        for d in docs:
            original=d.reversal_of if d.kind=='reverse' else d
            kind=original.kind
            if kind in {'invoice','credit-note','bill','debit-note'}:
                sign=(-1 if kind in {'credit-note','debit-note'} else 1)*(-1 if d.kind=='reverse' else 1)
                for line in original.items.all():
                    row={'document':d.pk,'number':d.number,'date':str(d.date),'party':original.party.name if original.party else '', 'product':line.description,'unit':line.unit,'quantity':str(line.quantity*sign),'currency':d.currency,'net':str(line.net*sign),'tax':str(line.tax*sign),'baseNet':str(money(line.net*d.fx*sign)),'kind':kind}
                    if kind in {'invoice','credit-note'}:
                        sales.append(row);customer_key=(original.party_id,row['party']);product_key=(line.item,line.description,line.unit)
                        customer_sales[customer_key]+=Decimal(row['baseNet']);product_sales[product_key]+=Decimal(row['baseNet'])
                        customer_refs[customer_key].add(d.pk);product_refs[product_key].add(d.pk)
                        person=(original.adjustment_of.salesperson if original.adjustment_of else original.salesperson) or 'Unassigned';row['salesperson']=person;person_sales[person]+=Decimal(row['baseNet']);person_refs[person].add(d.pk)
                    else:purchases.append(row)
            for j in d.journal.select_related('account','party'):
                row={'document':d.pk,'number':d.number,'date':str(d.date),'ledger':j.account.name,'code':j.account_id,'party':j.party.name if j.party else '', 'debit':str(j.debit),'credit':str(j.credit),'kind':d.kind}
                ledger.append(row)
                if j.account.cash:
                    group=j.account.group.name.lower() if j.account.group else ''
                    (cash if local_code(j.account_id)=='1100' or 'cash-in-hand' in group else bank).append(row)
                if j.account.kind=='expense':expenses[j.account_id]+=j.debit-j.credit;expense_refs[j.account_id].add(d.pk)
            if d.kind not in {'opening','transfer'} and not(d.kind=='reverse' and d.reversal_of and d.reversal_of.kind=='transfer'):
                net_cash=sum((j.debit-j.credit for j in d.journal.all() if j.account.cash),ZERO)
                if net_cash:
                    inflow,outflow=max(net_cash,ZERO),max(-net_cash,ZERO)
                    values=monthly[str(d.date)[:7]];values[0]+=inflow;values[1]+=outflow;month_refs[str(d.date)[:7]].add(d.pk)
                    values=cash_classes[d.cash_class];values[0]+=inflow;values[1]+=outflow;class_refs[d.cash_class].add(d.pk)
        month=start.replace(day=1);monthly_rows=[]
        while month<=end:
            key=str(month)[:7];v=monthly[key];monthly_rows.append({'month':key,'inflow':str(v[0]),'outflow':str(v[1]),'net':str(v[0]-v[1]),'voucherIds':sorted(month_refs[key])})
            month=(month.replace(day=28)+timedelta(days=4)).replace(day=1)
        prev={r['code']:Decimal(r['balance']) for r in previous['trialBalance']}
        current_assets=ZERO;current_liabilities=ZERO;working_start=ZERO;funds=[]
        account_map={a.pk:a for a in Account.objects.all()}
        for row in current['trialBalance']:
            a=account_map[row['code']];balance=Decimal(row['balance']);opening=prev.get(a.pk,ZERO);change=balance-opening
            if a.is_current and a.kind in {'asset','liability'}:
                if a.kind=='asset':current_assets+=balance
                else:current_liabilities-=balance
                working_start+=opening
            elif a.kind in {'asset','liability','equity'} and change:
                # Positive debit movement consumes funds; positive credit supplies funds.
                funds.append({'code':a.pk,'ledger':a.name,'source':str(max(-change,ZERO)),'application':str(max(change,ZERO))})
        sales_accounts=set(DocumentLine.objects.filter(document__kind='invoice',document__date__lte=end,category__isnull=False).values_list('category_id',flat=True))
        net=Decimal(current['profitLoss']['netProfit']);sales_total=sum((Decimal(r['credit'])-Decimal(r['debit']) for r in current['trialBalance'] if r['code'] in sales_accounts or local_code(r['code'])=='4100' or account_map[r['code']].pnl_section=='sales'),ZERO)
        cogs=sum((Decimal(r['debit'])-Decimal(r['credit']) for r in current['trialBalance'] if local_code(r['code'])=='5100'),ZERO)
        direct=sum((Decimal(r['debit'])-Decimal(r['credit']) for r in current['trialBalance'] if account_map[r['code']].pnl_section=='direct_expense'),ZERO)
        gross=sales_total-cogs-direct
        funds.append({'ledger':'Net profit / loss for period','source':str(max(net,ZERO)),'application':str(max(-net,ZERO))})
        ratio=lambda n,d: str(money(n/d)) if d else None
        ratios=[{'ratio':'Current ratio','value':ratio(current_assets,current_liabilities),'basis':'Current assets / current liabilities; classify current ledgers below.'},{'ratio':'Gross profit margin (%)','value':ratio(gross*100,sales_total),'basis':'(Net sales - cost of sales - direct expenses) / net sales × 100'},{'ratio':'Net profit margin (%)','value':ratio(net*100,sales_total),'basis':'Net profit / net sales × 100'},{'ratio':'Working capital','value':str(current_assets-current_liabilities),'basis':'Current assets - current liabilities'}]
        comparisons=[{'metric':label,'previous':previous['profitLoss'][key],'current':current['profitLoss'][key],'change':str(Decimal(current['profitLoss'][key])-Decimal(previous['profitLoss'][key]))} for label,key in [('Income','income'),('Expenses','expenses'),('Net profit','netProfit')]]
        payload={'currency':current['currency'],'start':str(start),'end':str(end),'previousStart':str(start-delta),'previousEnd':str(start-timedelta(days=1)), 'documents':[document_data(d) for d in docs], 'reports':{'Balance Sheet':current['balanceSheet']['accounts'],'Profit and Loss':current['profitLoss']['accounts'],'Trial Balance':current['trialBalance'],'Cash Flow':monthly_rows,'Fund Flow':funds,'Day Book':[{'document':d.pk,'number':d.number,'date':str(d.date),'kind':d.kind,'party':d.party.name if d.party else '', 'currency':d.currency,'amount':str(d.total)} for d in docs], 'Cash Book':cash,'Bank Book':bank,'General Ledger':ledger,'Group Summary':current['groupSummary'],'Ratio Analysis':ratios,'Sales Register':sales,'Customer-wise sales':[{'customerId':k[0],'customer':k[1],'currency':current['currency'],'netSales':str(v),'voucherIds':sorted(customer_refs[k])} for k,v in customer_sales.items()],'Product-wise sales':[{'item':k[0],'product':k[1],'unit':k[2],'currency':current['currency'],'netSales':str(v),'voucherIds':sorted(product_refs[k])} for k,v in product_sales.items()],'Salesperson-wise sales':[{'salesperson':k,'currency':current['currency'],'netSales':str(v),'voucherIds':sorted(person_refs[k])} for k,v in person_sales.items()],'Sales returns':[r for r in sales if r['kind']=='credit-note'],'Purchase Register':purchases,'Expense analysis':[{'code':k,'ledger':account_map[k].name,'expense':str(v),'voucherIds':sorted(expense_refs[k])} for k,v in expenses.items()],'Period-wise comparisons':comparisons,'Gross / Net profit':[{'grossProfit':str(gross),'netProfit':str(net),'netSales':str(sales_total),'costOfSales':str(cogs),'directExpenses':str(direct)}]},'currentAccounts':list(Account.objects.filter(kind__in=['asset','liability']).values('code','name','is_current')),'workingCapitalChange':str(current_assets-current_liabilities-working_start),'basis':'Amounts use posted journals. Sales breakdowns use invoice lines. Ratios with zero denominators are unavailable. Each currency remains separate in invoice registers.'}

        history=list(JournalLine.objects.filter(document__date__lte=end).select_related('account__group','document'))
        closing_refs=defaultdict(set);period_refs=defaultdict(set);group_refs=defaultdict(set)
        profit_refs=set();profit_closing_refs=set();previous_profit_refs=set();current_refs=set()
        for line in history:
            closing_refs[line.account_id].add(line.document_id)
            if line.account.kind in {'income','expense'}:profit_closing_refs.add(line.document_id)
            if start<=line.document.date<=end:
                period_refs[line.account_id].add(line.document_id)
                if line.account.kind in {'income','expense'}:profit_refs.add(line.document_id)
            if start-delta<=line.document.date<start and line.account.kind in {'income','expense'}:previous_profit_refs.add(line.document_id)
            if line.account.is_current and line.account.kind in {'asset','liability'}:current_refs.add(line.document_id)
            group=line.account.group;seen=set()
            while group and group.pk not in seen:
                seen.add(group.pk);group_refs[group.pk].add(line.document_id);group=group.parent
        reports=payload['reports']
        reports['Profit and Loss Account']=reports.pop('Profit and Loss')
        for name in ['Balance Sheet','Trial Balance','Profit and Loss Account']:
            for row in reports[name]:
                row['voucherIds']=sorted((period_refs if name=='Profit and Loss Account' else closing_refs)[row['code']])
        reports['Balance Sheet'].append({'code':'retained-earnings','name':'Profit & Loss A/c','kind':'equity','balance':str(-Decimal(current['balanceSheet']['retainedEarnings'])),'voucherIds':sorted(profit_closing_refs)})
        for row in reports['Fund Flow']:
            row['voucherIds']=sorted(profit_refs if row['ledger']=='Net profit / loss for period' else period_refs[row['code']])
        for row in reports['Group Summary']:row['voucherIds']=sorted(group_refs[row['id']]) if row['id'] else sorted({line.document_id for line in history if not line.account.group_id and line.account.kind==row['kind']})
        for row in reports['Ratio Analysis']:row['voucherIds']=sorted(current_refs if row['ratio'] in {'Current ratio','Working capital'} else profit_refs)
        for row in reports['Period-wise comparisons']:row['voucherIds']=sorted(profit_refs|previous_profit_refs)
        opening_balances=defaultdict(lambda:ZERO)
        for line in history:
            if line.document.date<start:opening_balances[line.account_id]+=line.debit-line.credit
        def with_balances(rows):
            result=[];codes={row['code'] for row in rows}
            for code,value in opening_balances.items():
                account=account_map[code]
                cash_on_hand=local_code(code)=='1100' or bool(account.group and 'cash-in-hand' in account.group.name.lower())
                if value and (rows is ledger or (account.cash and (rows is cash)==cash_on_hand)):codes.add(code)
            for code in sorted(codes):
                running=opening_balances[code];account=account_map[code]
                earlier={line.document_id for line in history if line.account_id==code and line.document.date<start}
                result.append({'date':str(start),'ledger':account.name,'code':code,'kind':'Opening balance','debit':'0.00','credit':'0.00','balance':str(running),'voucherIds':sorted(earlier)})
                for row in rows:
                    if row['code']!=code:continue
                    running+=Decimal(row['debit'])-Decimal(row['credit']);result.append(dict(row,balance=str(running)))
                result.append({'date':str(end),'ledger':account.name,'code':code,'kind':'Closing balance','debit':'0.00','credit':'0.00','balance':str(running),'voucherIds':sorted(closing_refs[code])})
            return result
        reports['General Ledger']=with_balances(ledger);reports['Cash Book']=with_balances(cash);reports['Bank Book']=with_balances(bank)
        reports['Gross profit']=[{'netSales':str(sales_total),'costOfSales':str(cogs),'directExpenses':str(direct),'grossProfit':str(gross),'voucherIds':sorted(profit_refs)}]
        reports['Net profit']=[{'income':current['profitLoss']['income'],'expenses':current['profitLoss']['expenses'],'netProfit':str(net),'voucherIds':sorted(profit_refs)}]
        reports['Cash flow analysis']=[{'category':key,'inflow':str(v[0]),'outflow':str(v[1]),'net':str(v[0]-v[1]),'voucherIds':sorted(class_refs[key])} for key,v in cash_classes.items()]
        from .commitments import order_commitments
        orders=order_commitments(end,include_complete=True)
        reports['Sales Order Book']=[dict(row,source='ERP') for row in orders['sales']]
        reports['Purchase order status']=[dict(row,source='ERP') for row in orders['purchases']]
        payload['metrics']={'grossProfit':str(gross),'netProfit':str(net),'cashInflow':str(sum((v[0] for v in monthly.values()),ZERO)),'cashOutflow':str(sum((v[1] for v in monthly.values()),ZERO))}
        return Response(payload)


    @transaction.atomic
    def post(self,request):
        access(request.user,admin=True)
        require(type(request.data.get('isCurrent')) is bool,'Choose current or non-current.')
        a=Account.objects.filter(pk=request.data.get('account'),kind__in=['asset','liability']).first()
        require(a is not None,'Select an asset or liability ledger in this company.')
        a.is_current=request.data['isCurrent'];a.save(update_fields=['is_current'])
        return Response({'code':a.pk})
