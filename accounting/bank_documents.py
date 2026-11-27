from io import BytesIO
from decimal import Decimal
from xml.sax.saxutils import escape
from django.db import transaction
from django.http import HttpResponse
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfgen import canvas
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from .api import AccountingAPIView
from .models import Book, JournalLine
from .bank_models import BankProfile, BankCheque, BankDeposit
from .stock_api import reference
from .services import require, ZERO
from .views import access


def words(number):
    ones=['zero','one','two','three','four','five','six','seven','eight','nine','ten','eleven','twelve','thirteen','fourteen','fifteen','sixteen','seventeen','eighteen','nineteen']
    tens=['','','twenty','thirty','forty','fifty','sixty','seventy','eighty','ninety']
    def integer(n):
        if n<20:return ones[n]
        if n<100:return tens[n//10]+(' '+ones[n%10] if n%10 else '')
        if n<1000:return ones[n//100]+' hundred'+(' '+integer(n%100) if n%100 else '')
        for divisor,label in [(10**12,'trillion'),(10**9,'billion'),(10**6,'million'),(1000,'thousand')]:
            if n>=divisor:return integer(n//divisor)+' '+label+(' '+integer(n%divisor) if n%divisor else '')
    amount=Decimal(number);whole=int(amount);fraction=int((amount-whole)*100)
    return (integer(whole)+(' and '+str(fraction).zfill(2)+'/100' if fraction else '')+' only').capitalize()


def cheque_pdf(cheque,currency):
    layout={'width':210,'height':100,'dateX':175,'dateY':15,'payeeX':25,'payeeY':33,'amountX':180,'amountY':56,'wordsX':25,'wordsY':47,'fontSize':10,**cheque.bank.cheque_layout}
    width,height=layout['width']*mm,layout['height']*mm
    for key in ['date','payee','amount','words']:
        require(0<=layout[key+'X']<=layout['width']-5 and 0<=layout[key+'Y']<=layout['height']-5,'Cheque fields must fit inside the configured paper size.')
    buffer=BytesIO();page=canvas.Canvas(buffer,pagesize=(width,height));page.setTitle('Cheque '+cheque.number)
    page.setFont('Helvetica',layout['fontSize'])
    page.drawRightString(layout['dateX']*mm,height-layout['dateY']*mm,str(cheque.date))
    # Shrink long payee/word lines rather than clipping or overflowing the cheque.
    def fit(value,x,y,available):
        size=layout['fontSize']
        while size>6 and page.stringWidth(value,'Helvetica',size)>available:size-=.25
        require(page.stringWidth(value,'Helvetica',size)<=available,'Cheque text exceeds this layout; widen the field or use a larger cheque format.')
        page.setFont('Helvetica',size);page.drawString(x,y,value)
    fit(cheque.payee,layout['payeeX']*mm,height-layout['payeeY']*mm,width-layout['payeeX']*mm-10*mm)
    fit(currency+' '+words(cheque.amount),layout['wordsX']*mm,height-layout['wordsY']*mm,width-layout['wordsX']*mm-10*mm)
    page.setFont('Helvetica',layout['fontSize']);page.drawRightString(layout['amountX']*mm,height-layout['amountY']*mm,f'{cheque.amount:,.2f}')
    page.showPage();page.save();return buffer.getvalue()


def bank_document_pdf(title,company,bank,details,columns,rows):
    output=BytesIO();styles=getSampleStyleSheet()
    doc=SimpleDocTemplate(output,pagesize=A4,rightMargin=18*mm,leftMargin=18*mm,topMargin=18*mm,bottomMargin=18*mm)
    para=lambda text:Paragraph(escape(str(text)),styles['BodyText'])
    story=[Paragraph(escape(title),styles['Title']),Paragraph(escape(company),styles['Heading2']),para(bank.ledger.name+' - '+bank.bank_name),para('Account ending '+bank.account_number[-4:] if bank.account_number else 'Account details not entered'),Spacer(1,5*mm)]
    for key,value in details:story.append(para(f'{key}: {value}'))
    story.append(Spacer(1,6*mm))
    table=Table([[para(value) for value in columns]]+[[para(value) for value in row] for row in rows],repeatRows=1,hAlign='LEFT',colWidths=[(A4[0]-36*mm)/len(columns)]*len(columns))
    table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#deedf8')),('VALIGN',(0,0),(-1,-1),'TOP'),('GRID',(0,0),(-1,-1),.4,colors.HexColor('#b8cad8')),('TOPPADDING',(0,0),(-1,-1),7),('BOTTOMPADDING',(0,0),(-1,-1),7)]))
    story.append(table)
    def footer(c,d):
        c.setFont('Helvetica',8);c.setFillColor(colors.HexColor('#536879'));c.drawString(18*mm,10*mm,'Generated from saved AccountERP records');c.drawRightString(A4[0]-18*mm,10*mm,'Page '+str(d.page))
    doc.build(story,onFirstPage=footer,onLaterPages=footer);return output.getvalue()


class BankDocuments(AccountingAPIView):
    @transaction.atomic
    def post(self,request):
        access(request.user,write=True)
        Book.objects.select_for_update().get()
        cheque=reference(BankCheque,request.data.get('cheque'),direction='outgoing',status='issued')
        require(not hasattr(cheque.journal.document,'reversal'),'This cheque voucher has been reversed.')
        result=cheque_pdf(cheque,Book.objects.get().currency)
        cheque.print_count+=1;cheque.save(update_fields=['print_count'])
        response=HttpResponse(result,content_type='application/pdf');response['Content-Disposition']=f'attachment; filename="cheque-{cheque.pk}.pdf"';return response

    def get(self,request):
        access(request.user)
        bank=reference(BankProfile,request.query_params.get('bank'));company=Book.objects.get()
        if request.query_params.get('kind')=='deposit':
            obj=reference(BankDeposit,request.query_params.get('id'),bank=bank,cancelled=False)
            details=[('Slip number',obj.number),('Date',obj.date),('Total',company.currency+' '+str(obj.amount)),('Notes',obj.notes)]
            rows=[[l.journal.document.number,str(l.journal.document.date),str(l.journal.debit-l.journal.credit)] for l in obj.lines.select_related('journal__document')]
            result=bank_document_pdf('DEPOSIT SLIP',company.company,bank,details,['Voucher','Date','Amount'],rows)
        else:
            require(request.query_params.get('kind')=='advice','Choose deposit slip or payment advice.')
            lines=list(JournalLine.objects.filter(document_id=request.query_params.get('id'),account=bank.ledger,credit__gt=0).select_related('document__party'))
            require(lines,'Select a payment from this bank.')
            doc=lines[0].document
            require(not hasattr(doc,'reversal'),'This payment has been reversed.')
            details=[('Voucher',doc.number),('Date',doc.date),('Payee',doc.party.name if doc.party else doc.notes),('Bank payment',company.currency+' '+str(sum((l.credit-l.debit for l in lines),ZERO))),('Notes',doc.notes)]
            rows=[[a.bill.number,str(a.bill.date),a.bill.currency+' '+str(a.amount)] for a in doc.allocations.select_related('bill')]
            if not rows:rows=[['On account / general payment',str(doc.date),company.currency+' '+str(sum((l.credit-l.debit for l in lines),ZERO))]]
            result=bank_document_pdf('PAYMENT ADVICE',company.company,bank,details,['Bill / reference','Date','Applied amount'],rows)
        response=HttpResponse(result,content_type='application/pdf');response['Content-Disposition']='attachment; filename="bank-document.pdf"';return response
