from django.urls import path
from . import account_views, views

urlpatterns = [
    path('expenses/',          views.ExpenseListCreateView.as_view(),  name='expense-list'),
    path('expenses/<int:pk>/', views.ExpenseDetailView.as_view(),      name='expense-detail'),
    path('income/',            views.IncomeListCreateView.as_view(),   name='income-list'),
    path('categories/',        views.CategoryView.as_view(),           name='categories'),
    path('income/<int:pk>/',   views.IncomeDetailView.as_view(),       name='income-detail'),
    path('expenses/statements-only/', views.StatementsOnlyView.as_view(), name='expenses-statements-only'),
    path('expenses/bulk-delete/', views.BulkDeleteView.as_view(kind="expense"), name='expense-bulk-delete'),
    path('income/bulk-delete/',   views.BulkDeleteView.as_view(kind="income"),  name='income-bulk-delete'),
    path('statements/preview/', views.StatementPreviewView.as_view(),  name='statement-preview'),
    path('statements/import/',  views.StatementImportView.as_view(),   name='statement-import'),
    path('statements/accounts/',          account_views.AccountListView.as_view(),         name='account-list'),
    path('statements/accounts/available/', account_views.AvailableView.as_view(),         name='account-available'),
    path('statements/accounts/<int:pk>/', account_views.AccountDetailView.as_view(),       name='account-detail'),
    path('statements/accounts/<int:pk>/merge/', account_views.AccountMergeView.as_view(), name='account-merge'),
    path('statements/transactions/',      account_views.AccountTransactionsView.as_view(), name='account-transactions'),
    path('statements/transactions/<int:pk>/', account_views.TransactionDetailView.as_view(), name='account-transaction'),
    path('statements/review/',            account_views.ReviewView.as_view(),              name='statement-review'),
    path('statements/rules/',             account_views.RuleListView.as_view(),            name='rule-list'),
    path('statements/rules/<int:pk>/',    account_views.RuleDetailView.as_view(),          name='rule-detail'),
    path('statements/breakdown/',         account_views.StatementBreakdownView.as_view(),  name='statement-breakdown'),
    path('statements/cards/',             account_views.CardAnalysisView.as_view(),        name='card-analysis'),
    path('statements/summary/',           account_views.MonthlySummaryView.as_view(),      name='monthly-summary'),
    path('statements/recurring/',         account_views.RecurringChargesView.as_view(),    name='recurring-charges'),
    path('statements/<int:pk>/',          account_views.StatementDetailView.as_view(),     name='statement-detail'),
]