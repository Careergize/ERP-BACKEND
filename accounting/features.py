"""Company management, planning and dated outstanding reports."""
from decimal import Decimal
from datetime import timedelta
from django.db import transaction
from django.db.models import Q, Sum
from rest_framework.response import Response
from .api import AccountingAPIView
from .models import Book, CompanyMember, Account, CostCategory, CostCentre, Budget, Document, JournalLine
from .scope import _company, company_id
from .services import ACCOUNTS, account, day, dec, text, require, money, outstanding, ZERO
from .views import access


class Companies(AccountingAPIView):
    def get(self, request):
        access(request.user)
        books = Book.all_objects.all()
        if not (request.user.is_superuser or request.user.effective_role=='admin'):
            books = books.filter(Q(pk=1)|Q(members__user=request.user)).distinct()
        return Response(list(books.order_by('pk').values('id','company','currency','start_date','closed_through')))

    @transaction.atomic
    def post(self, request):
        access(request.user, admin=True)
        p=request.data
        currency=text(p.get('currency'),3)
        require(len(currency)==3 and currency.isascii() and currency.isupper() and currency.isalpha(), 'Enter a three-letter currency.')
        month=p.get('fiscalMonth',1)
        require(type(month) is int and 1<=month<=12, 'Fiscal month must be 1–12.')
        book=Book.all_objects.create(company=text(p.get('company'),200),currency=currency,start_date=day(p.get('startDate')),fiscal_month=month,created_by=request.user)
        token=_company.set(book.pk)
        try:
            for code,name,kind,cash in ACCOUNTS:
                Account.objects.create(code=code,name=name,kind=kind,cash=cash,control=code in {'1300','1400','1500','2100','2200','2300','1600'})
            from .masters import seed_masters
            seed_masters(book=book,account_model=Account)
            CompanyMember.objects.create(company=book,user=request.user,can_write=True)
        finally: _company.reset(token)
        return Response({'id':book.pk},status=201)


class CompanyMembers(AccountingAPIView):
    def get(self,request):
        access(request.user,admin=True)
        return Response(list(CompanyMember.objects.filter(company_id=company_id()).values('user_id','user__username','can_write')))

    @transaction.atomic
    def post(self,request):
        access(request.user,admin=True)
        from django.contrib.auth import get_user_model
        p=request.data
        require(type(p.get('canWrite')) is bool,'Specify read or write access.')
        user=get_user_model().objects.filter(username=p.get('username'),is_active=True).first()
        require(user is not None,'Select an active user by username.')
        require(Book.objects.exists(),'Select an existing company.')
        CompanyMember.objects.update_or_create(company_id=company_id(),user=user,defaults={'can_write':p['canWrite']})
        return Response({'user':user.pk})

    def delete(self,request):
        access(request.user,admin=True)
        CompanyMember.objects.filter(company_id=company_id(),user_id=request.data.get('user')).delete()
        return Response(status=204)


class Planning(AccountingAPIView):
    def get(self,request):
        access(request.user)
        rows=[]
        for b in Budget.objects.select_related('account','cost_centre'):
            lines=JournalLine.objects.filter(account=b.account,document__date__range=(b.start_date,b.end_date))
            if b.cost_centre_id: lines=lines.filter(document__cost_centre=b.cost_centre)
            actual=sum((l.debit-l.credit if b.account.kind!='income' else l.credit-l.debit for l in lines),ZERO)
            rows.append({'id':b.pk,'name':b.name,'start':str(b.start_date),'end':str(b.end_date),'account':b.account_id,'ledger':b.account.name,'centre':b.cost_centre.name if b.cost_centre else 'All centres','budget':str(b.amount),'actual':str(actual),'remaining':str(b.amount-actual),'variance':str(actual-b.amount),'voucherIds':sorted({l.document_id for l in lines})})
        start=day(request.query_params.get('start')) if request.query_params.get('start') else Book.objects.get().start_date
        end=day(request.query_params.get('end')) if request.query_params.get('end') else __import__('datetime').date.today()
        require(start<=end,'End date must follow start date.')
        centres=[]
        for c in CostCentre.objects.select_related('category'):
            lines=JournalLine.objects.filter(document__cost_centre=c,document__date__range=(start,end))
            expense=sum((l.debit-l.credit for l in lines if l.account.kind=='expense'),ZERO)
            income=sum((l.credit-l.debit for l in lines if l.account.kind=='income'),ZERO)
            centres.append({'id':c.pk,'name':c.name,'category':c.category.name,'categoryId':c.category_id,'parent':c.parent_id,'expenses':str(expense),'income':str(income),'net':str(income-expense),'voucherIds':sorted({l.document_id for l in lines if l.account.kind in {'income','expense'}})})
        return Response({'centres':centres,'budgets':rows,'currency':Book.objects.get().currency})

    @transaction.atomic
    def post(self,request):
        access(request.user,write=True)
        p=request.data
        if p.get('kind')=='centre':
            category=CostCategory.objects.filter(pk=p.get('category')).first()
            require(category is not None,'Select an existing cost category.')
            parent=CostCentre.objects.filter(pk=p.get('parent')).first() if p.get('parent') else None
            require(not p.get('parent') or parent is not None,'Select a cost centre in this company.')
            require(not parent or parent.category_id==category.pk,'Parent and child must share a category.')
            require(not CostCentre.objects.filter(name__iexact=text(p.get('name'),150)).exists(),'A cost centre with this name exists.')
            obj=CostCentre.objects.create(name=text(p.get('name'),150),category=category,parent=parent)
        elif p.get('kind')=='budget':
            start,end=day(p.get('start')),day(p.get('end'))
            require(start<=end,'Budget end must follow start.')
            a=account(p.get('account'))
            require(a.kind in {'income','expense'},'Select an income or expense ledger.')
            centre=CostCentre.objects.filter(pk=p.get('centre')).first() if p.get('centre') else None
            require(not p.get('centre') or centre is not None,'Select a cost centre in this company.')
            values=dict(name=text(p.get('name'),150),start_date=start,end_date=end,account=a,cost_centre=centre,amount=dec(p.get('amount')))
            if p.get('id'):
                obj=Budget.objects.select_for_update().filter(pk=p['id']).first()
                require(obj is not None,'Select a budget in this company.')
                for k,v in values.items():setattr(obj,k,v)
                obj.save()
            else: obj=Budget.objects.create(**values,created_by=request.user)
        else: require(False,'Select a planning action.')
        return Response({'id':obj.pk},status=201)

    def delete(self,request):
        access(request.user,write=True)
        Budget.objects.filter(pk=request.data.get('id')).delete()
        return Response(status=204)


def interest_amount(doc, as_of):
    """Simple actual/365 interest; payment day stops interest on paid principal."""
    due=doc.due_date or doc.date
    begin=due+timedelta(days=1)
    finish=as_of+timedelta(days=1)
    if hasattr(doc,'reversal'): finish=min(finish,doc.reversal.date)
    if begin>=finish or not doc.annual_interest_rate:return ZERO
    events=[]
    for a in doc.settlements.select_related('payment__reversal'):
        events.append((a.date or a.payment.date,-a.amount))
        if hasattr(a.payment,'reversal'):events.append((a.payment.reversal.date,a.amount))
    for a in doc.adjustments.select_related('reversal'):
        events.append((a.date,-a.total))
        if hasattr(a,'reversal'):events.append((a.reversal.date,a.total))
    principal=doc.total;cursor=begin;result=ZERO
    for when,delta in sorted(events):
        if when>=finish:break
        if when>cursor:
            result+=max(principal,ZERO)*Decimal((when-cursor).days)*doc.annual_interest_rate/Decimal('36500')
            cursor=when
        principal+=delta
    result+=max(principal,ZERO)*Decimal((finish-cursor).days)*doc.annual_interest_rate/Decimal('36500')
    return money(result)


class Outstanding(AccountingAPIView):
    def get(self,request):
        access(request.user)
        as_of=day(request.query_params.get('asOf'))
        rows=[]
        for d in Document.objects.filter(kind__in=['invoice','bill'],date__lte=as_of).select_related('party','reversal'):
            if hasattr(d,'reversal') and d.reversal.date<=as_of:continue
            balance=outstanding(d,as_of)
            interest=interest_amount(d,as_of)
            if not balance and not interest:continue
            due=d.due_date or d.date;days=max((as_of-due).days,0)
            rows.append({'id':d.pk,'document':d.pk,'voucherIds':[d.pk],'number':d.number,'kind':d.kind,'party':d.party.name if d.party else '', 'date':str(d.date),'due':str(due),'currency':d.currency,'total':str(d.total),'outstanding':str(balance),'overdueDays':days,'bucket':'Current' if not days else '1–30' if days<=30 else '31–60' if days<=60 else '61–90' if days<=90 else '90+','annualRate':str(d.annual_interest_rate),'interest':str(interest)})
        totals={}
        for r in rows:
            key=(r['kind'],r['currency']);v=totals.setdefault(key,[ZERO,ZERO]);v[0]+=Decimal(r['outstanding']);v[1]+=Decimal(r['interest'])
        return Response({'asOf':str(as_of),'basis':'Simple interest, actual days / 365; excludes payment day. Interest is calculated, not posted.','rows':rows,'totals':[{'kind':k[0],'currency':k[1],'outstanding':str(v[0]),'interest':str(v[1])} for k,v in totals.items()]})


class ReturnOptions(AccountingAPIView):
    def get(self,request):
        access(request.user)
        from .reports import document_data
        return Response([document_data(d) for d in Document.objects.filter(kind__in=['invoice','bill'],reversal__isnull=True).select_related('party')])


class VoucherDetail(AccountingAPIView):
    def delete(self, request, pk):
        from .views import VoucherDelete
        return VoucherDelete().delete(request, pk)

    def get(self,request,pk):
        access(request.user)
        from .reports import document_data
        from rest_framework.exceptions import NotFound
        doc=Document.objects.filter(pk=pk).first()
        if not doc:raise NotFound('Voucher not found in this company.')
        return Response(document_data(doc))
