from django.urls import path
from . import funds, pay_hours, views

urlpatterns = [
    # ── Debts ──
    path('debts/',              views.DebtListCreateView.as_view(),              name='fp-debt-list'),
    path('insights/',           views.InsightsView.as_view(),                    name='fp-insights'),
    path('extra-paid/',         views.ExtraPaidView.as_view(),                   name='fp-extra-paid'),
    path('extra-paid/<int:pk>/', views.ExtraPaidView.as_view(),                  name='fp-extra-paid-one'),
    path('upcoming/',           views.UpcomingView.as_view(),                    name='fp-upcoming'),
    path('payday-plan/',       views.PaydayPlanView.as_view(),                  name='fp-payday-plan'),
    path('today-money/',       views.TodayMoneyView.as_view(),                  name='fp-today-money'),
    path('not-on-statement/',  views.NotOnStatementView.as_view(),              name='fp-not-on-statement'),
    path('usage-plan/',        views.UsagePlanView.as_view(),                   name='fp-usage-plan'),
    path('credit/',             views.CreditScoreView.as_view(),                 name='fp-credit'),
    path('before-payday/',      views.BeforePaydayView.as_view(),                name='fp-before-payday'),
    path('credit/<int:pk>/',    views.CreditScoreDetailView.as_view(),           name='fp-credit-detail'),
    path('debts/priority/',     views.DebtPriorityView.as_view(),                name='fp-debt-priority'),
    path('debts/history/',      views.DebtHistoryView.as_view(),                 name='fp-debt-history'),
    path('debts/<int:pk>/',     views.DebtDetailView.as_view(),                  name='fp-debt-detail'),

    # ── Recurring payments ──
    path('recurring/',          views.RecurringItemListCreateView.as_view(),     name='fp-recurring-list'),
    path('recurring/<int:pk>/', views.RecurringItemDetailView.as_view(),         name='fp-recurring-detail'),

    # ── Hourly pay: planned, expected and actual income ──
    path('pay-hours/',          pay_hours.PayHoursView.as_view(),                name='fp-pay-hours'),
    path('expected-income/',    pay_hours.ExpectedIncomeView.as_view(),          name='fp-expected-income'),

    # ── Emergency Fund ──
    path('emergency-fund/',     views.EmergencyFundView.as_view(),               name='fp-emergency-fund'),

    # ── Monthly Plans ──
    path('plans/',                    views.MonthlyPlanListCreateView.as_view(),      name='fp-plan-list'),
    path('plans/current/',            views.CurrentMonthPlanView.as_view(),           name='fp-plan-current'),
    path('plans/next/',               views.NextMonthPlanView.as_view(),              name='fp-plan-next'),
    path('plans/rollover/',           views.MonthlyRolloverView.as_view(),            name='fp-plan-rollover'),
    path('plans/generate-checklist/', views.GenerateChecklistView.as_view(),          name='fp-generate-checklist'),
    path('plans/<int:pk>/',           views.MonthlyPlanDetailView.as_view(),          name='fp-plan-detail'),

    # ── Investments ──
    path('savings-overview/',               views.SavingsOverviewView.as_view(),      name='fp-savings-overview'),
    path('investments/',                    views.InvestmentListCreateView.as_view(), name='fp-investment-list'),
    path('investments/<int:pk>/',           views.InvestmentDetailView.as_view(),     name='fp-investment-detail'),
    path('investments/<int:pk>/payments/',  views.InvestmentPaymentView.as_view(),    name='fp-investment-payments'),
    path('investments/<int:pk>/read/',      views.ReadPolicyDocumentsView.as_view(),  name='fp-investment-read'),
    path('investments/<int:pk>/payments/<int:payment_id>/', views.InvestmentPaymentView.as_view(),
         name='fp-investment-payment'),
    path('goals/',                          views.SavingsGoalListView.as_view(),      name='fp-goals'),
    path('goals/<int:pk>/',                 views.SavingsGoalDetailView.as_view(),    name='fp-goal-detail'),
    path('reminders/',                      views.RemindersView.as_view(),            name='fp-reminders'),
    path('recap/',                          views.RecapView.as_view(),                name='fp-recap'),
    path('budgets/',                        views.BudgetListView.as_view(),           name='fp-budgets'),
    path('budgets/<int:pk>/',               views.BudgetDetailView.as_view(),         name='fp-budget-detail'),
    path('cash-flow/',                      views.CashFlowView.as_view(),             name='fp-cash-flow'),
    path('compare-plans/',                  views.ComparePlansView.as_view(),         name='fp-compare-plans'),
    path('outlook/',                        views.OutlookView.as_view(),              name='fp-outlook'),
    path('net-worth/',                      views.NetWorthView.as_view(),             name='fp-net-worth'),
    path('forecast/',                       views.ForecastView.as_view(),             name='fp-forecast'),
    path('home-account/',                   views.HomeAccountView.as_view(),          name='fp-home-account'),
    path('shortfall/',                      views.ShortfallView.as_view(),            name='fp-shortfall'),
    path('shortfall/<int:pk>/',             views.ShortfallView.as_view(),            name='fp-shortfall-change'),
    path('premium-check/',                  views.PremiumCheckView.as_view(),         name='fp-premium-check'),
    path('invest-room/',                    views.InvestRoomView.as_view(),           name='fp-invest-room'),
    path('funds/',                          funds.FundsView.as_view(),                name='fp-funds'),
    path('funds/feed/',                     funds.FundFeedView.as_view(),             name='fp-funds-feed'),
    path('funds/<int:pk>/',                 funds.FundDetailView.as_view(),           name='fp-fund-detail'),

    # ── Checklist ──
    path('plans/<int:plan_id>/checklist/', views.ChecklistItemListCreateView.as_view(),  name='fp-checklist-list'),
    path('checklist/<int:pk>/',            views.ChecklistItemDetailView.as_view(),      name='fp-checklist-detail'),
    path('checklist/<int:pk>/toggle/',     views.ChecklistItemToggleView.as_view(),      name='fp-checklist-toggle'),
]

from . import access_views, citizen_views, day_views, deploy_views, doc_views, fx, india, well, widget

urlpatterns += [
    path("day/", day_views.DayView.as_view(), name="day"),
    path("day/profile/", day_views.ProfileView.as_view(), name="day-profile"),
    path("day/week/", day_views.WeekView.as_view(), name="day-week"),
    path("day/goals/", day_views.GoalListView.as_view(), name="day-goals"),
    path("day/goals/<int:pk>/", day_views.GoalDetailView.as_view(), name="day-goal"),
    path("day/tasks/", day_views.TaskListView.as_view(), name="day-tasks"),
    path("day/tasks/<int:pk>/", day_views.TaskDetailView.as_view(), name="day-task"),
    path("day/plan/", day_views.PlanView.as_view(), name="day-plan"),
    path("day/slots/", day_views.SlotView.as_view(), name="day-slots"),
    path("day/slots/<int:pk>/", day_views.SlotView.as_view(), name="day-slot"),
    path("day/smoke/", day_views.SmokeView.as_view(), name="day-smoke"),
    path("india-transfers/", india.IndiaTransfersView.as_view(), name="india-transfers"),
    path("india-transfers/sent/", india.IndiaTransferSentView.as_view(), name="india-transfers-sent"),
    path("refresh-rates/", fx.RefreshRatesView.as_view(), name="refresh-rates"),
    path("rates/", fx.RatesView.as_view(), name="rates"),
    path("well/", well.WellView.as_view(), name="well"),
    path("well/tick/", well.WellTickView.as_view(), name="well-tick"),
    path("well/checkin/", well.WellCheckinView.as_view(), name="well-checkin"),
    path("backup/", day_views.BackupView.as_view(), name="fp-backup"),
    path("documents/", doc_views.DocumentListView.as_view(), name="fp-documents"),
    path("widget/", widget.WidgetView.as_view(), name="fp-widget"),
    path("widget/key/", widget.WidgetKeyView.as_view(), name="fp-widget-key"),
    path("admin/users/", access_views.AdminUsersView.as_view(), name="fp-admin-users"),
    path("admin/users/<int:pk>/", access_views.AdminUserView.as_view(), name="fp-admin-user"),
    path("documents/<int:pk>/", doc_views.DocumentDetailView.as_view(), name="fp-document"),
    path("day/cron/", day_views.CronView.as_view(), name="day-cron"),
    path("deploy/", deploy_views.DeployView.as_view(), name="deploy"),
    path("citizen/", citizen_views.CitizenView.as_view(), name="citizen"),
    path("citizen/<str:kind>/", citizen_views.CitizenListView.as_view(), name="citizen-list"),
    path("citizen/<str:kind>/<int:pk>/", citizen_views.CitizenDetailView.as_view(), name="citizen-row"),
]
