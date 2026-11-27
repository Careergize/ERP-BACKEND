"""Statement parsing, evidence-preserving reconciliation and voucher preparation."""
import csv
import hashlib
import io
import json
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import uuid5, NAMESPACE_URL
from django.db.models import Sum
from .models import Book, Document, JournalLine, Party
from .bank_models import BankStatement, BankTransaction, BankReconciliation, BankReconcileLink, BankCheque, BankPaymentInstruction
from .services import require, day, text, money, post, ZERO


def signed_amount(value):
    require(not isinstance(value,bool),'Enter a decimal bank amount.')
    raw=str(value).strip()
    if not raw or raw=='-':return ZERO
    if raw.startswith('(') and raw.endswith(')'):raw='-'+raw[1:-1]
    require(bool(re.fullmatch(r'-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?',raw)),'Use a decimal amount with at most two places.')
    try:n=Decimal(raw.replace(',',''))
    except InvalidOperation:require(False,'Enter a decimal bank amount.')
    require(n.is_finite() and abs(n)<=Decimal('1e14'),'Bank amount exceeds the supported range.')
    return n


def parse_statement(payload):
    content=payload.get('csv','')
    require(isinstance(content,str) and 0<len(content)<=2000000,'Upload a CSV statement no larger than 2 MB.')
    mapping=payload.get('mapping',{})
    require(isinstance(mapping,dict) and mapping.get('date'),'Map the transaction date column.')
    delimiter=payload.get('delimiter',',')
    require(delimiter in {',',';','\t'},'Choose comma, semicolon or tab delimiter.')
    date_format=payload.get('dateFormat','%Y-%m-%d')
    require(date_format in {'%Y-%m-%d','%d/%m/%Y','%m/%d/%Y','%d-%m-%Y'},'Choose a supported date format.')
    reader=csv.DictReader(io.StringIO(content.lstrip('\ufeff')),delimiter=delimiter)
    headers=reader.fieldnames or []
    require(headers and len(headers)==len(set(headers)),'Statement headers must be present and unique.')
    for field in ['date','description','reference','amount','debit','credit','balance','transactionId']:
        require(not mapping.get(field) or mapping[field] in headers,f'Mapped {field} column is missing.')
    require(bool(mapping.get('amount')) != bool(mapping.get('debit') or mapping.get('credit')),'Map either signed amount or debit/credit columns.')
    require(payload.get('opening') not in (None,'') and payload.get('closing') not in (None,''),'Enter the opening and closing statement balances; unknown balances cannot be assumed zero.')
    opening=signed_amount(payload.get('opening'))
    closing=signed_amount(payload.get('closing'))
    rows=[];balance=opening;external_ids=set()
    try:
        for number,row in enumerate(reader,2):
            require(number<=10001,'Import at most 10,000 statement rows at a time.')
            require(None not in row,'A CSV row has more cells than its headers.')
            if not any(str(v or '').strip() for v in row.values()):continue
            try:when=datetime.strptime(str(row.get(mapping['date'],'')).strip(),date_format).date()
            except ValueError:require(False,f'Row {number}: invalid date.')
            get=lambda key:str(row.get(mapping.get(key,''),'') or '').strip()
            if mapping.get('amount'):amount=signed_amount(get('amount'))
            else:
                debit,credit=signed_amount(get('debit')),signed_amount(get('credit'))
                require(debit>=0 and credit>=0 and not(debit and credit),f'Row {number}: use a positive debit or credit, not both.')
                amount=credit-debit
            balance+=amount
            if mapping.get('balance') and get('balance'):require(signed_amount(get('balance'))==balance,f'Row {number}: running balance does not reconcile. Import rows in bank order.')
            external=get('transactionId')
            if mapping.get('transactionId'):
                require(bool(external) and external not in external_ids,f'Row {number}: transaction ID is missing or repeated.')
                external_ids.add(external)
            if not amount:continue
            require(len(get('description'))<=500 and len(get('reference'))<=150,'Statement description or reference is too long.')
            rows.append({'date':str(when),'amount':str(amount),'description':get('description'),'reference':get('reference'),'externalId':external})
    except csv.Error:require(False,'The statement CSV is malformed.')
    require(rows,'No nonzero transactions were found.')
    require(balance==closing,'Opening balance plus statement transactions does not equal closing balance.')
    dates=[r['date'] for r in rows]
    start=day(payload['start']) if payload.get('start') else day(min(dates))
    end=day(payload['end']) if payload.get('end') else day(max(dates))
    require(start<=day(min(dates))<=day(max(dates))<=end,'Statement dates are outside the selected period.')
    digest=hashlib.sha256(json.dumps({'rows':rows,'opening':str(opening),'closing':str(closing),'start':str(start),'end':str(end)},sort_keys=True).encode()).hexdigest()
    return rows,opening,closing,start,end,digest,bool(mapping.get('transactionId'))


def import_statement(bank,payload,user):
    require(bank.kind=='bank','Statements belong to bank ledgers.')
    require(payload.get('currency',Book.objects.get().currency)==Book.objects.get().currency,'Statement currency must match the company reporting currency for this ledger.')
    rows,opening,closing,start,end,digest,stable_ids=parse_statement(payload)
    prior=BankStatement.objects.filter(bank=bank,digest=digest).first()
    if prior:return prior,0,True
    require(stable_ids or not BankStatement.objects.filter(bank=bank,start__lte=end,end__gte=start).exists(),'This period overlaps a previous statement. Use stable bank transaction IDs or a non-overlapping statement period.')
    statement=BankStatement.objects.create(bank=bank,name=text(payload.get('name'),150),digest=digest,start=start,end=end,opening=opening,closing=closing,rows=rows,imported_by=user)
    occurrences=Counter();created=0
    for row in rows:
        identity=json.dumps([row['date'],row['amount'],row['description'],row['reference']],ensure_ascii=True)
        occurrences[identity]+=1
        fingerprint=hashlib.sha256(('id:'+row['externalId'] if stable_ids else identity+':'+str(occurrences[identity])).encode()).hexdigest()
        existing=BankTransaction.objects.filter(bank=bank,fingerprint=fingerprint).first()
        if existing:
            require(str(existing.date)==row['date'] and existing.amount==Decimal(row['amount']) and existing.reference==row['reference'] and existing.description==row['description'],'A bank transaction ID was reused with different details.')
            continue
        BankTransaction.objects.create(bank=bank,statement=statement,fingerprint=fingerprint,date=day(row['date']),description=row['description'],reference=row['reference'],amount=Decimal(row['amount']))
        created+=1
    return statement,created,False


def available_journals(bank,as_of=None):
    linked=BankReconcileLink.objects.filter(active=True,journal__isnull=False)
    if as_of:linked=linked.filter(reconciliation__bank_date__lte=as_of)
    rows=JournalLine.objects.filter(account=bank.ledger).exclude(document__kind='opening').exclude(pk__in=linked.values('journal_id')).select_related('document','party')
    return rows.filter(document__date__lte=as_of) if as_of else rows


def available_transactions(bank,as_of=None):
    linked=BankReconcileLink.objects.filter(active=True,transaction__isnull=False)
    if as_of:linked=linked.filter(reconciliation__bank_date__lte=as_of)
    rows=BankTransaction.objects.filter(bank=bank).exclude(pk__in=linked.values('transaction_id'))
    return rows.filter(date__lte=as_of) if as_of else rows


def suggestions(bank,tolerance=7,as_of=None):
    require(type(tolerance) is int and 0<=tolerance<=90,'Matching tolerance must be 0–90 days.')
    journals=list(available_journals(bank,as_of));rows=list(available_transactions(bank,as_of))
    cheques={c.journal_id:c.number for c in BankCheque.objects.filter(bank=bank,status='issued')}
    normalize=lambda s:re.sub('[^A-Z0-9]','',str(s).upper())
    results=[]
    for row in rows:
        matches=[]
        for line in journals:
            days=(row.date-line.document.date).days
            if line.debit-line.credit!=row.amount or not 0<=days<=tolerance:continue
            ref=normalize(row.reference)
            references=[normalize(line.document.number),normalize(cheques.get(line.pk,''))]
            strong=bool(len(ref)>=3 and any(len(v)>=3 and v==ref for v in references))
            matches.append({'journal':line.pk,'voucher':line.document.number,'date':str(line.document.date),'amount':str(line.debit-line.credit),'score':100 if strong else max(30,70-days),'strong':strong,'reason':'Same amount and reference/cheque number' if strong else 'Same amount within date tolerance; review required'})
        results.append({'transaction':row.pk,'reference':row.reference,'date':str(row.date),'amount':str(row.amount),'candidates':sorted(matches,key=lambda m:(-m['score'],m['journal']))})
    strong_refs=Counter(c['journal'] for result in results for c in result['candidates'] if c['strong'])
    for result in results:
        strong=[c for c in result['candidates'] if c['strong']]
        result['automatic']=len(strong)==1 and strong_refs[strong[0]['journal']]==1
    return results


def reconcile(bank,transaction_ids,journal_ids,user,notes='',when=None):
    require(isinstance(transaction_ids,list) and isinstance(journal_ids,list) and transaction_ids and journal_ids,'Select bank rows and book entries to reconcile.')
    require(len(transaction_ids)==len(set(transaction_ids)) and len(journal_ids)==len(set(journal_ids)),'Select each bank and book entry once.')
    rows=list(available_transactions(bank).filter(pk__in=transaction_ids));lines=list(available_journals(bank).filter(pk__in=journal_ids))
    require(len(rows)==len(transaction_ids) and len(lines)==len(journal_ids),'One or more entries are already matched or belong to another bank/company.')
    require(sum((r.amount for r in rows),ZERO)==sum((l.debit-l.credit for l in lines),ZERO),'Selected bank and book amounts do not balance.')
    bank_date=day(when) if when else max(r.date for r in rows)
    require(all(r.date<=bank_date for r in rows) and all(l.document.date<=bank_date for l in lines),'Reconciliation date cannot precede selected bank or voucher dates.')
    group=BankReconciliation.objects.create(bank=bank,bank_date=bank_date,actor=user,notes=str(notes)[:2000])
    for row in rows:BankReconcileLink.objects.create(reconciliation=group,transaction=row)
    for line in lines:
        BankReconcileLink.objects.create(reconciliation=group,journal=line)
        instruction=BankPaymentInstruction.objects.filter(journal=line).first()
        if instruction and instruction.status not in {'cancelled','confirmed'}:
            instruction.status='confirmed';instruction.confirmation='Matched bank statement';instruction.history=[*instruction.history,{'status':'confirmed','reconciliation':group.pk,'actor':user.pk}];instruction.save()
    return group


def statement_voucher(row,payload,user):
    require(not BankReconcileLink.objects.filter(transaction=row,active=True).exists(),'This statement row is already reconciled.')
    if row.generated_document_id:
        doc=row.generated_document
        require(not hasattr(doc,'reversal'),'The generated voucher was reversed; reconcile its correction manually.')
        lines=list(doc.journal.filter(account=row.bank.ledger))
        require(len(lines)==1,'The generated voucher bank entry is ambiguous.')
        reconcile(row.bank,[row.pk],[lines[0].pk],user,'Reused existing statement voucher',str(max(row.date,doc.date)))
        return doc
    bank=row.bank;book=Book.objects.get();amount=abs(row.amount)
    target=str(payload.get('target',''));prefix,_,identity=target.partition(':')
    require(prefix in {'account','party'} and identity,'Select a target ledger or party.')
    party=Party.objects.filter(pk=identity).first() if prefix=='party' and identity.isdigit() else None
    require(prefix!='party' or party is not None,'Select a party in this company.')
    command={'commandId':str(uuid5(NAMESPACE_URL,f'navapack-bank-row:{row.pk}')),'number':text(payload.get('number'),80),'date':str(row.date),'currency':book.currency,'fx':'1','notes':(row.description+' '+row.reference).strip(),'amount':str(amount),'cashAccount':bank.ledger_id}
    if row.amount<0:command.update(kind='payment',**({'party':party.pk} if party else {'ledgerAccount':identity}))
    elif party and party.kind=='customer':command.update(kind='receipt',party=party.pk)
    else:
        from .services import account
        contra=account(identity) if not party else account('2100')
        require((party is not None) or (not contra.control and not contra.cash),'Choose a non-cash general ledger or a party.')
        command.update(kind='journal',lines=[{'account':bank.ledger_id,'debit':str(amount),'credit':'0'},{'account':contra.pk,'debit':'0','credit':str(amount),**({'party':party.pk} if party else {})}])
    doc=post(command,user,source='bank-statement:'+str(row.pk))
    row.generated_document=doc;row.save(update_fields=['generated_document'])
    lines=list(doc.journal.filter(account=bank.ledger))
    require(len(lines)==1,'The bank voucher must contain exactly one posting to this bank.')
    reconcile(bank,[row.pk],[lines[0].pk],user,'Created from bank statement',str(row.date))
    return doc
