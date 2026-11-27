"""Receipt valuation from the exact saved movement, never a current price list."""
from decimal import Decimal, InvalidOperation
import re
from rest_framework.exceptions import ValidationError
from .scope import company_id
from .services import money


def recorded_cost(movement):
    pricing=movement.get('receiptPricing')
    if movement.get('type')!='IN' or not isinstance(pricing,dict):return {}
    try:
        def positive(value):
            if isinstance(value,bool):raise ValueError
            n=Decimal(str(value))
            if not n.is_finite() or n<=0:raise ValueError
            return n
        qty=positive(movement.get('quantity'));price=positive(pricing.get('unitPrice'))
        unit=str(movement.get('unit','')).strip().casefold()
        currency=pricing.get('currency','')
        if not isinstance(currency,str) or not re.fullmatch('[A-Z]{3}',currency):return {}
        if pricing.get('priceBasis')=='kg':
            if unit=='kg':weight=qty
            elif unit=='ctn':
                cartons=positive(pricing.get('cartons'));per_carton=positive(pricing.get('kgPerCarton'))
                if cartons!=qty or cartons!=cartons.to_integral_value():return {}
                weight=qty*per_carton
            else:return {}
            if unit=='kg' and 'cartons' in pricing:
                if positive(pricing['cartons'])*positive(pricing.get('kgPerCarton'))!=qty:return {}
        else:
            # Legacy carton prices require explicit carton quantity in carton units.
            if pricing.get('priceBasis') not in (None,'ctn') or unit!='ctn':return {}
            if positive(pricing.get('cartons'))!=qty:return {}
            weight=qty
        value=money(price*weight)
        if value<=0:return {}
        return {'value':str(value),'currency':currency,'receiptCostSource':'Saved Stock IN receipt pricing'}
    except (InvalidOperation,ValueError,TypeError,ValidationError):return {}


def resolve_receipt_cost(source,payload):
    """Fill only absent costs when source identity still exactly matches."""
    if company_id()!=1 or payload.get('kind')!='stock-receipt' or payload.get('value') not in (None,'') or not source.startswith('finished-movement:'):return dict(payload)
    from erp.models import SharedEntry
    entry=SharedEntry.objects.filter(pk='inventory-ledger').first()
    content=entry.content if entry and isinstance(entry.content,dict) else {}
    movement=next((m for m in content.get('movements',[]) if m.get('id')==source[len('finished-movement:'):]),None)
    if not movement:return dict(payload)
    try:
        matches=(payload.get('item')=='finished:'+str(movement.get('productId')) and payload.get('date')==movement.get('date') and str(payload.get('unit')).strip().casefold()==str(movement.get('unit')).strip().casefold() and Decimal(str(payload.get('quantity')))==Decimal(str(movement.get('quantity'))))
    except (InvalidOperation,ValueError,TypeError):matches=False
    if not matches:return dict(payload)
    cost=recorded_cost(movement)
    if cost and payload.get('currency') not in (None,'',cost['currency']):return dict(payload)
    return {**payload,**cost}


def readable_error(error):
    if isinstance(error,dict):return '; '.join(f'{key}: {readable_error(value)}' for key,value in error.items())
    if isinstance(error,(list,tuple)):return ' '.join(readable_error(value) for value in error)
    return str(error)
