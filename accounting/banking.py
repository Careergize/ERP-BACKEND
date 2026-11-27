import csv
import io
from decimal import Decimal
from uuid import uuid4
from django.db import transaction, IntegrityError
from django.db.models import Sum
from django.http import HttpResponse
from rest_framework.response import Response
from .api import AccountingAPIView
from .models import Book, Account, AccountGroup, JournalLine
from .bank_models import BankProfile, BankStatement, BankTransaction, BankReconciliation, BankReconcileLink, ChequeBook, BankCheque, BankDeposit, BankDepositLine, BankPaymentInstruction
from .bank_services import parse_statement, import_statement, suggestions, reconcile, statement_voucher, available_journals, available_transactions
from .services import require, day, text, ZERO, post
from .stock_api import reference
from .views import access


def mask(value):return ('*'*max(0,len(value)-4))+value[-4:] if value else ''


def profile_data(bank,as_of):
    values=JournalLine.objects.filter(account=bank.ledger,document__date__lte=as_of).aggregate(debit=Sum('debit'),credit=Sum('credit'))
    balance=(values['debit'] or ZERO)-(values['credit'] or ZERO)
    return {'id':bank.pk,'ledger':bank.ledger_id,'name':bank.ledger.name,'kind':bank.kind,'bankName':bank.bank_name,'country':bank.country,'accountNumber':mask(bank.account_number),'branch':bank.branch,'routingCode':bank.routing_code,'provider':bank.provider,'bookBalance':str(balance),'chequeLayout':bank.cheque_layout}


class Banking(AccountingAPIView):
    def get(self,request):
        access(request.user)
        as_of=day(request.query_params.get('asOf')) if request.query_params.get('asOf') else __import__('datetime').date.today()
        profiles=list(BankProfile.objects.select_related('ledger'))
        payload={'profiles':[profile_data(b,as_of) for b in profiles],'accounts':list(Account.objects.filter(cash=True).values('code','name')),'currency':Book.objects.get().currency,'providers':[{'id':'manual','name':'Manual statements and reconciliation'},{'id':'file','name':'Bank file upload (user submits to bank)'}],'livePaymentProcessing':False}
        bank=reference(BankProfile,request.query_params['bank']) if request.query_params.get('bank') else profiles[0] if profiles else None
        if not bank:return Response(payload)
        rows=list(available_transactions(bank,as_of));lines=list(available_journals(bank,as_of))
        latest=BankStatement.objects.filter(bank=bank,start__lte=as_of).order_by('-end','-pk').first()
        bank_balance=latest.opening+sum((Decimal(r['amount']) for r in latest.rows if r['date']<=str(as_of)),ZERO) if latest else None
        book_balance=Decimal(profile_data(bank,as_of)['bookBalance'])
        outstanding_payments=sum((l.credit-l.debit for l in lines if l.credit>l.debit),ZERO)
        outstanding_receipts=sum((l.debit-l.credit for l in lines if l.debit>l.credit),ZERO)
        bank_only=sum((r.amount for r in rows),ZERO)
        adjusted=book_balance+outstanding_payments-outstanding_receipts+bank_only
        payload.update(bank=bank.pk,asOf=str(as_of),statements=list(BankStatement.objects.filter(bank=bank).order_by('-end').values('id','name','start','end','opening','closing')),
            transactions=[{'id':r.pk,'date':str(r.date),'reference':r.reference,'description':r.description,'amount':str(r.amount),'generatedVoucher':r.generated_document_id} for r in rows],
            journals=[{'id':l.pk,'document':l.document_id,'number':l.document.number,'date':str(l.document.date),'party':l.party.name if l.party else '', 'notes':l.document.notes,'amount':str(l.debit-l.credit)} for l in lines],
            reconciliation={'bookBalance':str(book_balance),'bankBalance':str(bank_balance) if bank_balance is not None else None,'bankBalanceThrough':str(min(as_of,latest.end)) if latest else None,'unpresentedPayments':str(outstanding_payments),'unclearedReceipts':str(outstanding_receipts),'unrecordedBankNet':str(bank_only),'adjustedBookBalance':str(adjusted),'difference':str(bank_balance-adjusted) if bank_balance is not None else None},
            matches=[{'id':g.pk,'bankDate':str(g.bank_date),'notes':g.notes,'actor':g.actor.get_username(),'active':g.active,'cancelReason':g.cancel_reason,'transactionIds':list(g.links.filter(transaction__isnull=False).values_list('transaction_id',flat=True)),'journalIds':list(g.links.filter(journal__isnull=False).values_list('journal_id',flat=True))} for g in BankReconciliation.objects.filter(bank=bank,bank_date__lte=as_of).select_related('actor').order_by('-pk')],
            suggestions=suggestions(bank,as_of=as_of),chequeBooks=list(ChequeBook.objects.filter(bank=bank).values('id','prefix','first','last','next_number')),
            cheques=[{'id':c.pk,'number':c.number,'direction':c.direction,'date':str(c.date),'payee':c.payee,'amount':str(c.amount),'status':('cleared' if c.status=='issued' and BankReconcileLink.objects.filter(journal=c.journal,active=True,reconciliation__bank_date__lte=as_of).exists() else c.status),'journal':c.journal_id,'document':c.journal.document_id,'printed':c.print_count,'confirmation':c.confirmation} for c in BankCheque.objects.filter(bank=bank,date__lte=as_of).select_related('journal')],
            deposits=list(BankDeposit.objects.filter(bank=bank,date__lte=as_of).values('id','number','date','amount','notes','cancelled')),
            payments=[{'id':p.pk,'payee':p.payee,'beneficiaryAccount':mask(p.beneficiary_account),'beneficiaryBank':p.beneficiary_bank,'reference':p.reference,'amount':str(p.amount),'status':p.status,'confirmation':p.confirmation,'document':p.journal.document_id,'history':p.history} for p in BankPaymentInstruction.objects.filter(bank=bank).select_related('journal')],
            voucherChoices=[{'journal':l.pk,'document':l.document_id,'number':l.document.number,'date':str(l.document.date),'amount':str(l.debit-l.credit),'party':l.document.party.name if l.document.party else ''} for l in JournalLine.objects.filter(account=bank.ledger,document__date__lte=as_of,document__reversal_of__isnull=True,document__reversal__isnull=True).select_related('document__party')])
        return Response(payload)

    @transaction.atomic
    def post(self,request):
        access(request.user,write=True)
        book=Book.objects.select_for_update().get()
        p=request.data;action=p.get('action')
        try:
            return self.perform(request,book,p,action)
        except IntegrityError:
            from rest_framework.exceptions import ValidationError
            raise ValidationError('This bank record or reconciliation already exists. Reload before retrying.')

    def perform(self,request,book,p,action):
        user=request.user
        if action=='profile':
            access(user,admin=True)
            kind=p.get('kind','bank');require(kind in {'bank','cash'},'Select bank or cash account.')
            if p.get('ledger'):ledger=reference(Account,p['ledger'],cash=True)
            else:
                group,_=AccountGroup.objects.get_or_create(name='Bank Accounts' if kind=='bank' else 'Cash-in-Hand',defaults={'kind':'asset'})
                ledger=Account.objects.create(code=text(p.get('code'),20),name=text(p.get('name'),150),kind='asset',cash=True,is_current=True,group=group)
            provider=p.get('provider','manual');require(provider in {'manual','file'},'A supported live bank adapter must be configured on the server before it can be selected.')
            profile=BankProfile.objects.filter(ledger=ledger).first()
            layout=p.get('chequeLayout',profile.cheque_layout if profile else {})
            require(isinstance(layout,dict),'Cheque layout must be an object of millimetre positions.')
            limits={'width':(100,300),'height':(60,200),'dateX':(0,300),'dateY':(0,200),'payeeX':(0,300),'payeeY':(0,200),'amountX':(0,300),'amountY':(0,200),'wordsX':(0,300),'wordsY':(0,200),'fontSize':(6,18)}
            for key,value in layout.items():require(key in limits and type(value) in (int,float) and limits[key][0]<=value<=limits[key][1],'Cheque layout contains invalid positions or dimensions.')
            values={'kind':kind,'bank_name':str(p.get('bankName',''))[:150],'country':str(p.get('country',''))[:60],'branch':str(p.get('branch',''))[:150],'routing_code':str(p.get('routingCode',''))[:40],'provider':provider,'cheque_layout':layout}
            if p.get('accountNumber') is not None:values['account_number']=str(p['accountNumber'])[:60]
            if profile:
                for k,v in values.items():setattr(profile,k,v)
                profile.save()
            else:profile=BankProfile.objects.create(ledger=ledger,**values)
            return Response({'id':profile.pk},status=201)
        bank=reference(BankProfile,p.get('bank'))
        if action=='preview-import':
            rows,opening,closing,start,end,_,_=parse_statement(p)
            return Response({'rows':rows,'opening':str(opening),'closing':str(closing),'start':str(start),'end':str(end)})
        if action=='import':
            statement,count,repeated=import_statement(bank,p,user)
            return Response({'id':statement.pk,'imported':count,'alreadyImported':repeated},status=201)
        if action=='reconcile':
            group=reconcile(bank,p.get('transactions'),p.get('journals'),user,p.get('notes',''),p.get('bankDate'))
            return Response({'id':group.pk},status=201)
        if action=='auto-match':
            matched=[]
            as_of=day(p.get('asOf')) if p.get('asOf') else None
            for candidate in suggestions(bank,p.get('toleranceDays',7),as_of):
                if not candidate['automatic']:continue
                journal=next(c['journal'] for c in candidate['candidates'] if c['strong'])
                group=reconcile(bank,[candidate['transaction']],[journal],user,'Automatic unique amount/reference match')
                matched.append(group.pk)
            return Response({'matched':len(matched),'ids':matched})
        if action=='unreconcile':
            access(user,admin=True)
            group=reference(BankReconciliation,p.get('id'),bank=bank,active=True)
            group.active=False;group.cancel_reason=text(p.get('reason'),2000);group.cancelled_by=user;group.save()
            for instruction in BankPaymentInstruction.objects.filter(journal_id__in=group.links.filter(journal__isnull=False).values('journal_id'),status='confirmed'):
                instruction.status='submitted';instruction.history=[*instruction.history,{'status':'submitted','reason':'Reconciliation undone','actor':user.pk}];instruction.save()
            group.links.update(active=False)
            return Response({'id':group.pk})
        if action=='create-voucher':
            row=reference(BankTransaction,p.get('transaction'),bank=bank)
            doc=statement_voucher(row,p,user)
            return Response({'id':doc.pk,'number':doc.number},status=201)
        if action=='cheque-book':
            access(user,admin=True)
            first,last=p.get('first'),p.get('last');require(type(first) is int and type(last) is int and 0<=first<=last<=999999999999,'Enter a valid cheque-number range.')
            prefix=str(p.get('prefix',''));require(len(prefix)<=12,'Cheque prefix is too long.')
            require(not ChequeBook.objects.filter(bank=bank,prefix=prefix,first__lte=last,last__gte=first).exists(),'This cheque-book range overlaps another book.')
            obj=ChequeBook.objects.create(bank=bank,prefix=prefix,first=first,last=last,next_number=first)
            return Response({'id':obj.pk},status=201)
        if action=='cheque':
            line=reference(JournalLine,p.get('journal'),account=bank.ledger)
            require(not hasattr(line.document,'reversal'),'Select an active voucher.')
            direction=p.get('direction','outgoing');require(direction in {'incoming','outgoing'},'Select cheque direction.')
            require((line.credit>line.debit) if direction=='outgoing' else (line.debit>line.credit),'Cheque direction does not match this bank entry.')
            require(not BankPaymentInstruction.objects.filter(journal=line).exclude(status='cancelled').exists(),'This payment already has a bank instruction.')
            when=day(p.get('date'));require(when>=line.document.date,'Cheque date precedes its voucher.')
            cheque_book=reference(ChequeBook,p.get('book'),bank=bank) if direction=='outgoing' else None
            if cheque_book:
                require(cheque_book.next_number<=cheque_book.last,'The cheque book is exhausted.')
                number=cheque_book.prefix+str(cheque_book.next_number);cheque_book.next_number+=1;cheque_book.save()
            else:number=text(p.get('number'),40)
            cheque=BankCheque.objects.create(bank=bank,book=cheque_book,journal=line,number=number,direction=direction,date=when,payee=text(p.get('payee'),200),amount=abs(line.debit-line.credit),actor=user)
            return Response({'id':cheque.pk,'number':cheque.number},status=201)
        if action in {'cheque-stop','cheque-cancel','cheque-dishonour'}:
            cheque=reference(BankCheque,p.get('id'),bank=bank,status__in=['issued','stopped'] if action=='cheque-cancel' else ['issued'])
            require((cheque.direction=='incoming') if action=='cheque-dishonour' else (cheque.direction=='outgoing'),'Select the matching received or issued cheque action.')
            require(not BankReconcileLink.objects.filter(journal=cheque.journal,active=True).exists(),'Unreconcile the cleared bank entry before changing this cheque.')
            confirmation=text(p.get('confirmation'),200)
            cheque.status={'cheque-stop':'stopped','cheque-cancel':'cancelled','cheque-dishonour':'dishonoured'}[action];cheque.confirmation=confirmation;cheque.save()
            if action!='cheque-stop' and not hasattr(cheque.journal.document,'reversal'):
                post({'commandId':str(uuid4()),'kind':'reverse','number':text(p.get('reversalNumber'),80),'date':p.get('date'),'document':cheque.journal.document_id,'notes':confirmation},user)
            return Response({'id':cheque.pk})
        if action=='deposit':
            ids=p.get('journals',[]);require(isinstance(ids,list) and ids and len(ids)==len(set(ids)),'Select each deposited book entry once.')
            lines=list(JournalLine.objects.filter(pk__in=ids,account=bank.ledger,debit__gt=0).select_related('document'))
            require(len(lines)==len(ids),'Select positive entries belonging to this bank.')
            require(not BankDepositLine.objects.filter(journal_id__in=ids,deposit__cancelled=False).exists(),'A selected entry is already on a deposit slip.')
            when=day(p.get('date'));require(all(l.document.date<=when and not hasattr(l.document,'reversal') for l in lines),'Select earlier active receipt vouchers.')
            obj=BankDeposit.objects.create(bank=bank,number=text(p.get('number'),60),date=when,notes=str(p.get('notes',''))[:2000],amount=sum((l.debit-l.credit for l in lines),ZERO),actor=user)
            for line in lines:BankDepositLine.objects.create(deposit=obj,journal=line)
            return Response({'id':obj.pk},status=201)
        if action=='deposit-void':
            obj=reference(BankDeposit,p.get('id'),bank=bank);obj.cancelled=True;obj.notes+='\nVoided: '+text(p.get('reason'),1000);obj.save();return Response({'id':obj.pk})
        if action=='payment-instruction':
            require(bank.kind=='bank','Select a bank account.')
            line=reference(JournalLine,p.get('journal'),account=bank.ledger,credit__gt=0)
            require(not hasattr(line.document,'reversal'),'Select an active payment voucher.')
            require(not BankCheque.objects.filter(journal=line,status='issued').exists(),'This payment already has an issued cheque.')
            instruction=BankPaymentInstruction.objects.create(bank=bank,journal=line,payee=text(p.get('payee'),200),beneficiary_account=text(p.get('beneficiaryAccount'),60),beneficiary_bank=str(p.get('beneficiaryBank',''))[:150],routing_code=str(p.get('routingCode',''))[:40],reference=text(p.get('reference'),100),amount=line.credit-line.debit,actor=user,history=[{'status':'prepared','actor':user.pk}])
            return Response({'id':instruction.pk,'status':instruction.status},status=201)
        if action in {'payment-submitted','payment-cancel','payment-failed'}:
            instruction=reference(BankPaymentInstruction,p.get('id'),bank=bank)
            require(instruction.status in ({'prepared','exported','submitted'} if action=='payment-failed' else {'prepared','exported'}),'This instruction cannot be changed in its current status.')
            instruction.status='submitted' if action=='payment-submitted' else 'failed' if action=='payment-failed' else 'cancelled';instruction.confirmation=text(p.get('confirmation'),200);instruction.history=[*instruction.history,{'status':instruction.status,'actor':user.pk,'confirmation':instruction.confirmation}];instruction.save()
            return Response({'id':instruction.pk,'status':instruction.status})
        if action=='payment-export':
            require(bank.provider=='file','Configure this bank for bank-file upload first.')
            instruction=reference(BankPaymentInstruction,p.get('id'),bank=bank)
            require(instruction.status in {'prepared','exported'} and not hasattr(instruction.journal.document,'reversal'),'Select an active, unsubmitted payment instruction.')
            output=io.StringIO(newline='');writer=csv.writer(output)
            writer.writerow(['Payee','Beneficiary account','Beneficiary bank','Routing code','Amount','Currency','Reference'])
            # Prevent spreadsheet formula execution in bank files.
            safe=lambda value:"'"+value if str(value).startswith(('=','+','-','@','\t','\r')) else value
            writer.writerow([safe(instruction.payee),safe(instruction.beneficiary_account),safe(instruction.beneficiary_bank),safe(instruction.routing_code),str(instruction.amount),book.currency,safe(instruction.reference)])
            instruction.status='exported';instruction.history=[*instruction.history,{'status':'exported','actor':user.pk}];instruction.save()
            response=HttpResponse(output.getvalue(),content_type='text/csv');response['Content-Disposition']=f'attachment; filename="bank-payment-{instruction.pk}.csv"';return response
        require(False,'Select a supported banking action.')
