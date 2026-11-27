from .sales_orders import SalesOrders, PurchaseOrders as SharedPurchaseOrders
from django.urls import path
from .dispatch_sales import DispatchSaleOptions
from .valuation_items import ValuationItems
from .detailed_profit_loss import DetailedProfitLoss
from .voucher_pdf import VoucherPDF
from .views import VoucherDelete
from .views import Bootstrap, Masters, Commands, ReceiptInvoices, Reports, ClosePeriod, PostingQueue, ImportMasters, PurchaseBills, CaptureSources, TaxMapping

from .features import Companies, CompanyMembers, Planning, Outstanding, ReturnOptions, VoucherDetail

from .stock_api import StockWorkspace

from .purchases import PurchaseWorkspace

from .mis import MIS

from .banking import Banking
from .bank_documents import BankDocuments

from .voucher_entry import VoucherEntry

urlpatterns = [path('purchase-orders/',SharedPurchaseOrders.as_view()),path('sales-orders/',SalesOrders.as_view()),path('voucher-entry/',VoucherEntry.as_view()),path('banking/',Banking.as_view()),path('banking/documents/',BankDocuments.as_view()),path('vouchers/<int:pk>/',VoucherDetail.as_view()),path('mis/',MIS.as_view()),path('purchase-workspace/',PurchaseWorkspace.as_view()),path('stock-workspace/',StockWorkspace.as_view()),path('return-options/',ReturnOptions.as_view()),path('companies/',Companies.as_view()),path('company-members/',CompanyMembers.as_view()),path('planning/',Planning.as_view()),path('outstanding/',Outstanding.as_view()),path('vouchers/<int:pk>/pdf/',VoucherPDF.as_view()),path('detailed-profit-loss/',DetailedProfitLoss.as_view()),path('valuation-items/',ValuationItems.as_view()),path('dispatch-options/',DispatchSaleOptions.as_view()),path('setup/',Bootstrap.as_view()),path('masters/<str:kind>/',Masters.as_view()),
    path('commands/',Commands.as_view()),path('receipt-invoices/',ReceiptInvoices.as_view()),path('reports/',Reports.as_view()),path('close-period/',ClosePeriod.as_view()),
    path('posting-queue/',PostingQueue.as_view()),path('import-parties/',ImportMasters.as_view()),
    path('purchase-bills/',PurchaseBills.as_view()),path('capture-sources/',CaptureSources.as_view()),path('tax-mapping/',TaxMapping.as_view())]
