"""Return an actionable service error while accounting schema is not deployed."""
from functools import lru_cache

from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from rest_framework.exceptions import APIException
from rest_framework.views import APIView


class AccountingSchemaRequired(APIException):
    status_code = 503
    default_code = 'accounting_migrations_required'


@lru_cache(maxsize=1)
def required_accounting_migrations():
    return frozenset(name for app, name in MigrationLoader(None).graph.leaf_nodes('accounting'))


class AccountingAPIView(APIView):
    def dispatch(self, request, *args, **kwargs):
        from .scope import _company
        raw = request.headers.get('X-Accounting-Company', '1')
        selected = int(raw) if raw.isdigit() and 0 < int(raw) <= 2147483647 else 0
        token = _company.set(selected)
        try:
            return super().dispatch(request, *args, **kwargs)
        finally:
            _company.reset(token)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Check access before disclosing service setup status. Import here avoids
        # a views/base-class cycle and preserves the existing role policy.
        from .scope import _company, company_id
        from .views import access
        from .models import Book
        token=_company.set(1)
        try: self.check_access(request)
        finally: _company.reset(token)
        applied = set(MigrationRecorder.Migration.objects.filter(app='accounting').values_list('name', flat=True))
        if not required_accounting_migrations() <= applied:
            raise AccountingSchemaRequired(
                'Accounting database update required. On the backend server, run '
                '`python manage.py migrate accounting`, then restart the backend service and retry. '
                'Use the same environment and database as the running backend.'
            )
        from rest_framework.exceptions import ValidationError
        if company_id()!=1 and not Book.objects.exists():raise ValidationError('Select an existing company.')
        self.check_access(request)

    def check_access(self, request):
        from .views import access
        access(request.user)
