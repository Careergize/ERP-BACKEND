"""Request-local accounting book scope; operational integration belongs to book 1."""
from contextvars import ContextVar
from django.db import models

_company = ContextVar('accounting_company', default=1)


def company_id():
    return _company.get()


def scoped_key(value):
    if value is None or company_id() == 1:
        return value
    prefix = f'{company_id()}:'
    return str(value) if str(value).startswith(prefix) else prefix + str(value)


def local_code(value):
    return str(value).split(':', 1)[-1]


class ScopedManager(models.Manager):
    def get_queryset(self):
        qs = super().get_queryset()
        name = self.model.__name__
        if name == 'Book':
            return qs.filter(pk=company_id())
        if name in {'JournalLine', 'DocumentLine', 'ValueMovement', 'CostAssignment'}:
            return qs.filter(document__company_id=company_id())
        if name == 'Allocation':
            return qs.filter(payment__company_id=company_id())
        return qs.filter(company_id=company_id())
