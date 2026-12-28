from rest_framework             import generics, status
from rest_framework.response    import Response
from rest_framework.views       import APIView
from rest_framework.permissions import IsAuthenticated
from django.db                  import transaction
from django.shortcuts           import get_object_or_404
from django.utils               import timezone
from decimal                    import Decimal

from .models import (
    Debt, EmergencyFund, MonthlyPlan, ChecklistItem, RecurringItem,
    Investment, InvestmentPayment,
)
from .serializers import (
    DebtSerializer, EmergencyFundSerializer, MonthlyPlanSerializer,
    ChecklistItemSerializer, RecurringItemSerializer,
    InvestmentSerializer, InvestmentPaymentSerializer,
)
from .services import (
    toggle_checklist_item, recalculate_avalanche_order,
    generate_checklist, rollover_month,
    get_or_create_current_plan, sync_current_month, delete_recurring_item,
    delete_debt, refresh_average_pay, preview_next_month,
)


# ─────────────────────────────────────────────
# DEBT VIEWS
# ─────────────────────────────────────────────

class DebtListCreateView(generics.ListCreateAPIView):
    serializer_class   = DebtSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Debt.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)
        recalculate_avalanche_order(self.request.user)
        sync_current_month(self.request.user)


MAX_URGENT = 3          # more than this and it's no longer highest-interest-first


class DebtPriorityView(APIView):
    """POST /api/fp/debts/priority/ {"order": [debt ids, first to pay off first]} sets the
    user's own order; {"order": null} goes back to highest interest first. The
    month's checklist (where the extra payment goes) follows."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .services import sync_current_month
        order = request.data.get("order")
        mine = Debt.objects.filter(user=request.user)
        if order is None:
            mine.update(priority=None)
        else:
            if not isinstance(order, list) or not all(isinstance(i, int) for i in order) or len(set(order)) != len(order):
                return Response({"error": "order must be a list of debt ids."}, status=status.HTTP_400_BAD_REQUEST)
            if len(order) > MAX_URGENT:
                return Response({"error": f"Up to {MAX_URGENT} urgent debts; the rest stay highest interest first."},
                                status=status.HTTP_400_BAD_REQUEST)
            if mine.filter(pk__in=order).count() != len(order):
                return Response({"error": "Debt not found."}, status=status.HTTP_404_NOT_FOUND)
            mine.update(priority=None)
            for rank, pk in enumerate(order, start=1):
                mine.filter(pk=pk).update(priority=rank)
        recalculate_avalanche_order(request.user)
        sync_current_month(request.user)
        return Response(DebtSerializer(mine.order_by("avalanche_order"), many=True).data)


class DebtDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = DebtSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Debt.objects.filter(user=self.request.user)

    def perform_update(self, serializer):
        serializer.save()
        recalculate_avalanche_order(self.request.user)
        sync_current_month(self.request.user)

    def perform_destroy(self, instance):
        delete_debt(instance)


# ─────────────────────────────────────────────
# RECURRING ITEM VIEWS
# Every change re-syncs this month's checklist so it reflects the
# recurring list straight away (ticked items are left alone).
# ─────────────────────────────────────────────

class RecurringItemListCreateView(generics.ListCreateAPIView):
    serializer_class   = RecurringItemSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return RecurringItem.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        item = serializer.save(user=self.request.user)
        refresh_average_pay(self.request.user, only=item)
        sync_current_month(self.request.user)


class RecurringItemDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = RecurringItemSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return RecurringItem.objects.filter(user=self.request.user)

    def perform_update(self, serializer):
        item = serializer.save()
        refresh_average_pay(self.request.user, only=item)
        sync_current_month(self.request.user)

    def perform_destroy(self, instance):
        delete_recurring_item(instance)


# ─────────────────────────────────────────────
# EMERGENCY FUND VIEWS
# ─────────────────────────────────────────────

# What can make up the emergency fund: deposits and investment accounts (a TFSA).
FUND_KINDS = ("rd", "fd", "portfolio")


class EmergencyFundView(APIView):
    permission_classes = [IsAuthenticated]

    def _out(self, user):
        from .investments import emergency_fund
        EmergencyFund.objects.get_or_create(user=user)
        fund, linked = emergency_fund(user)
        choices = [{"id": i.id, "name": i.name, "kind": i.kind, "currency": i.currency, "linked": i.in_emergency_fund}
                   for i in Investment.objects.filter(user=user, is_active=True, kind__in=FUND_KINDS)]
        from .investments import fund_forecast
        return {**EmergencyFundSerializer(fund).data, "linked": linked, "can_link": choices,
                "forecast": fund_forecast(user)}

    def get(self, request):
        return Response(self._out(request.user))

    def patch(self, request):
        fund, _ = EmergencyFund.objects.get_or_create(user=request.user)
        if "linked_ids" in request.data:
            # Which RDs/FDs/investment accounts make up the fund (any others are unlinked).
            try:
                ids = {int(i) for i in (request.data.get("linked_ids") or [])}
            except (TypeError, ValueError):
                return Response({"linked_ids": ["A list of investment ids."]}, status=status.HTTP_400_BAD_REQUEST)
            mine = Investment.objects.filter(user=request.user)
            mine.filter(id__in=ids, kind__in=FUND_KINDS).update(in_emergency_fund=True)
            mine.exclude(id__in=ids).update(in_emergency_fund=False)
            sync_current_month(request.user)
        data = {k: v for k, v in request.data.items() if k != "linked_ids"}
        from .investments import fund_is_linked
        if fund_is_linked(request.user):
            data.pop("current_balance", None)          # comes from the linked accounts
            data.pop("monthly_contribution", None)
        serializer = EmergencyFundSerializer(fund, data=data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        serializer.save()
        if "bonus_limit" in data:
            sync_current_month(request.user)
        return Response(self._out(request.user))


# ─────────────────────────────────────────────
# MONTHLY PLAN VIEWS
# ─────────────────────────────────────────────

class MonthlyPlanListCreateView(generics.ListCreateAPIView):
    serializer_class   = MonthlyPlanSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return MonthlyPlan.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class MonthlyPlanDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = MonthlyPlanSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return MonthlyPlan.objects.filter(user=self.request.user)


class CurrentMonthPlanView(APIView):
    """
    GET /api/fp/plans/current/
    Returns this month's plan. The first request of a new month creates it:
    interest is applied to debts and the checklist is built from the
    user's recurring items and debts. `rolled_over` is true on that request.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        plan, rolled_over = get_or_create_current_plan(request.user)
        data = MonthlyPlanSerializer(plan).data
        data["rolled_over"] = rolled_over
        return Response(data)


class NextMonthPlanView(APIView):
    """GET /api/fp/plans/next/ - a look ahead at next month's payments; changes nothing."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(preview_next_month(request.user))


# ─────────────────────────────────────────────
# CHECKLIST VIEWS
# ─────────────────────────────────────────────

class ChecklistItemListCreateView(generics.ListCreateAPIView):
    serializer_class   = ChecklistItemSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        plan_id = self.kwargs.get('plan_id')
        return ChecklistItem.objects.filter(
            monthly_plan__user=self.request.user,
            monthly_plan__id=plan_id,
        )

    def perform_create(self, serializer):
        plan = get_object_or_404(
            MonthlyPlan,
            id=self.kwargs.get('plan_id'),
            user=self.request.user
        )
        serializer.save(monthly_plan=plan)


class ChecklistItemDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = ChecklistItemSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return ChecklistItem.objects.filter(
            monthly_plan__user=self.request.user
        )


class ChecklistItemToggleView(APIView):
    """
    POST /api/fp/checklist/<pk>/toggle/
    Toggles is_completed. Optional {amount}: what was actually paid (CAD).
    If item has a linked_debt and category is debt_min/debt_extra,
    reduces the debt balance by that amount (or the item's).
    If item is savings, adds to emergency fund.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        item = get_object_or_404(
            ChecklistItem,
            pk=pk,
            monthly_plan__user=request.user
        )

        paid = None
        if request.data.get("amount") not in (None, ""):
            try:
                paid = Decimal(str(request.data["amount"])).quantize(Decimal("0.01"))
            except ArithmeticError:
                return Response({"error": "amount must be a number."}, status=status.HTTP_400_BAD_REQUEST)
            if not paid.is_finite() or not Decimal("0") < paid < Decimal("100000000"):
                return Response({"error": "amount must be more than 0."}, status=status.HTTP_400_BAD_REQUEST)
        adjust = request.data.get("adjust_balance", True) is not False
        item, debt, fund = toggle_checklist_item(item, paid=paid, adjust=adjust)

        return Response({
            "item":         ChecklistItemSerializer(item).data,
            "debt_updated": DebtSerializer(debt).data if debt else None,
            "fund_updated": EmergencyFundSerializer(fund).data if fund else None,
        })


# ─────────────────────────────────────────────
# MONTHLY ROLLOVER
# ─────────────────────────────────────────────

class MonthlyRolloverView(APIView):
    """
    POST /api/fp/plans/rollover/
    Applies interest to all debts and generates
    next month's checklist from current month's items.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            new_plan, debts = rollover_month(request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "message":      f"Rolled over to {new_plan.year}-{new_plan.month:02d}",
            "plan":         MonthlyPlanSerializer(new_plan).data,
            "debts_updated": DebtSerializer(debts, many=True).data,
        }, status=status.HTTP_201_CREATED)


class GenerateChecklistView(APIView):
    """
    POST /api/fp/plans/generate-checklist/
    Re-syncs this month's checklist with the user's recurring items and
    debts. Manual and already-ticked items are kept.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            plan, created_items, top_debt = generate_checklist(request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "message":  f"Checklist synced — {len(created_items)} planned items.",
            "plan_id":  plan.id,
            "items":    ChecklistItemSerializer(created_items, many=True).data,
            "avalanche_target": DebtSerializer(top_debt).data if top_debt else None,
        }, status=status.HTTP_201_CREATED)


# ─────────────────────────────────────────────
# INVESTMENTS  (insurance, chits, RDs) and net worth
# ─────────────────────────────────────────────

class SavingsOverviewView(APIView):
    """GET /api/fp/savings-overview/ — Planner → Savings: monthly contributions
    (emergency fund, RDs, chits, premiums) and insurance as long-term goals."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        from .investments import savings_overview
        return Response(savings_overview(request.user, local_now(request.user).date()))


class InvestmentListCreateView(generics.ListCreateAPIView):
    serializer_class   = InvestmentSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Investment.objects.filter(user=self.request.user).prefetch_related("payments")

    def perform_create(self, serializer):
        # A Planner payment is made for it unless one was picked or planner_payment is "none".
        from .investments import sync_planner_payment
        inv = serializer.save(user=self.request.user)
        sync_planner_payment(inv, create=self.request.data.get("planner_payment", "auto") == "auto"
                             and inv.recurring_item_id is None)
        sync_current_month(self.request.user)


class InvestmentDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = InvestmentSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Investment.objects.filter(user=self.request.user).prefetch_related("payments")

    def perform_update(self, serializer):
        # Its Planner payment follows the amount, currency, day and how often; closing it stops it.
        from .investments import sync_planner_payment
        keys = ("payment", "currency", "payment_frequency", "start_date", "is_active", "recurring_item_id")
        before = {k: getattr(serializer.instance, k) for k in keys}
        inv = serializer.save()
        create = self.request.data.get("planner_payment") == "auto" and inv.recurring_item_id is None
        # Only when what's paid changed (a chit's real instalment can differ; a notes edit leaves it).
        if create or any(getattr(inv, k) != v for k, v in before.items()):
            sync_planner_payment(inv, create=create)
        sync_current_month(self.request.user)

    def perform_destroy(self, instance):
        # The payment that paid it stops (kept, paused, in case it's wanted again).
        rec = instance.recurring_item
        instance.delete()
        if rec is not None and rec.is_active:
            rec.is_active = False
            rec.save(update_fields=["is_active", "updated_at"])
        sync_current_month(self.request.user)


class InvestmentPaymentView(APIView):
    """A chit's instalments: POST adds one, PATCH/DELETE change one.
    Each returns the whole investment so its figures refresh."""
    permission_classes = [IsAuthenticated]

    def _investment(self, request, pk):
        return get_object_or_404(Investment, pk=pk, user=request.user)

    def _done(self, request, inv):
        inv = Investment.objects.prefetch_related("payments").get(pk=inv.pk)
        return Response(InvestmentSerializer(inv, context={"request": request}).data)

    def post(self, request, pk):
        inv = self._investment(request, pk)
        s = InvestmentPaymentSerializer(data=request.data)
        if not s.is_valid():
            return Response(s.errors, status=status.HTTP_400_BAD_REQUEST)
        s.save(investment=inv)
        return self._done(request, inv)

    def patch(self, request, pk, payment_id):
        inv = self._investment(request, pk)
        s = InvestmentPaymentSerializer(get_object_or_404(InvestmentPayment, pk=payment_id, investment=inv),
                                        data=request.data, partial=True)
        if not s.is_valid():
            return Response(s.errors, status=status.HTTP_400_BAD_REQUEST)
        s.save()
        return self._done(request, inv)

    def delete(self, request, pk, payment_id):
        inv = self._investment(request, pk)
        get_object_or_404(InvestmentPayment, pk=payment_id, investment=inv).delete()
        return self._done(request, inv)


class SavingsGoalListView(generics.ListCreateAPIView):
    """GET/POST /api/fp/goals/ - the user's savings goals."""
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        from .serializers import SavingsGoalSerializer
        return SavingsGoalSerializer

    def get_queryset(self):
        from .models import SavingsGoal
        return SavingsGoal.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class SavingsGoalDetailView(generics.RetrieveUpdateDestroyAPIView):
    """PATCH /api/fp/goals/<id>/ {name?, target?, target_date?, saved?} or {add: 50} (money put aside; negative takes out)."""
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        from .serializers import SavingsGoalSerializer
        return SavingsGoalSerializer

    def get_queryset(self):
        from .models import SavingsGoal
        return SavingsGoal.objects.filter(user=self.request.user)

    def partial_update(self, request, *args, **kwargs):
        if "add" in request.data:
            goal = self.get_object()
            try:
                add = Decimal(str(request.data["add"])).quantize(Decimal("0.01"))
            except ArithmeticError:
                return Response({"error": "add must be an amount."}, status=status.HTTP_400_BAD_REQUEST)
            if not add.is_finite() or abs(add) >= Decimal("100000000"):
                return Response({"error": "add must be an amount."}, status=status.HTTP_400_BAD_REQUEST)
            goal.saved = max(goal.saved + add, Decimal("0.00"))
            goal.save(update_fields=["saved"])
            return Response(self.get_serializer(goal).data)
        return super().partial_update(request, *args, **kwargs)


class InsightsView(APIView):
    """GET /api/fp/insights/ - Analytics extras: 30-day cash flow forecast, interest and
    fees, subscriptions, category trends and habit cost (insights_more.py)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .insights_more import build
        return Response(build(request.user, timezone.localdate()))


class DebtHistoryView(APIView):
    """GET /api/fp/debts/history/ - each card's balance from its statements, and all cards together."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .debt_history import card_history
        return Response(card_history(request.user, timezone.localdate()))


class RemindersView(APIView):
    """GET /api/fp/reminders/?days=7 - payments due soon, cards near their limit,
    spending limits nearly used, statements not uploaded for a while."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .reminders import build_reminders
        try:
            days = min(max(int(request.query_params.get("days", 7)), 1), 31)
        except ValueError:
            days = 7
        return Response(build_reminders(request.user, days=days))


class RecapView(APIView):
    """GET /api/fp/recap/?month=YYYY-MM - how a month went: income and spending
    against the month before, planned payments against what was paid, limits."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from assistant.advisor import budget_status, monthly_review, plan_vs_actual
        from .outlook import last_full_month
        # By default the latest month every account's statements fully cover:
        # a half-uploaded month would look like most bills went unpaid.
        month = request.query_params.get("month") or last_full_month(request.user, timezone.localdate())
        review = monthly_review(request.user, month=month)
        if not review.get("ok"):
            return Response({"error": review.get("message")}, status=status.HTTP_400_BAD_REQUEST)
        ym = review["month"]
        plan = plan_vs_actual(request.user, month=ym)
        if plan.get("items"):
            # Bills only, once each: not pay, and not the "extra payment" line (it's what was left over).
            seen, items = set(), []
            for row in plan["items"]:
                key = (row["item"].strip().lower(), row["planned"])
                if row["category"] in ("income", "debt_extra") or key in seen:
                    continue
                seen.add(key)
                items.append(row)
            plan = {**plan, "items": items}
        from .debt_history import month_change
        return Response({"month": ym, "review": review, "plan": plan if plan.get("items") else None,
                         "cards": month_change(request.user, ym),
                         "budgets": budget_status(request.user, month=ym)["budgets"]})


class BudgetListView(APIView):
    """GET/POST /api/fp/budgets/ - monthly spending limits by category, with this month's use."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from assistant.advisor import budget_status
        return Response(budget_status(request.user, month=request.query_params.get("month")))

    def post(self, request):
        from assistant.personal import set_budget
        from expenses.categories import usable
        category = str(request.data.get("category") or "")
        if category not in usable(request.user):
            return Response({"error": "Pick a category."}, status=status.HTTP_400_BAD_REQUEST)
        out = set_budget(request.user, label=category, category=category, monthly_limit=request.data.get("monthly_limit"))
        if not out["ok"]:
            return Response({"error": out["message"]}, status=status.HTTP_400_BAD_REQUEST)
        return Response(out, status=status.HTTP_201_CREATED)


class BudgetDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk):
        from expenses.models import SpendingBudget
        get_object_or_404(SpendingBudget, pk=pk, user=request.user).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CashFlowView(APIView):
    """GET /api/fp/cash-flow/?days=60&balance=1200[&from=&to=] - the bank balance day by day.
    balance (today's, in CAD) is optional; else the latest statements' balance."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .cashflow import build_cashflow
        from datetime import date, timedelta
        try:
            days = min(max(int(request.query_params.get("days", 60)), 7), 180)
        except ValueError:
            days = 60
        try:
            balance = Decimal(request.query_params["balance"]).quantize(Decimal("0.01"))
            if not balance.is_finite() or abs(balance) >= 10 ** 10:
                balance = None
        except (KeyError, ArithmeticError):
            balance = None
        start = end = None
        try:
            if request.query_params.get("from"):
                start = date.fromisoformat(request.query_params["from"])
            if request.query_params.get("to"):
                end = date.fromisoformat(request.query_params["to"])
        except ValueError:
            start = end = None
        today = timezone.localdate()
        if end and (end - today).days > 366:
            end = today + timedelta(days=366)
        try:
            keep = Decimal(request.query_params["keep"]).quantize(Decimal("0.01"))
            if not keep.is_finite() or keep < 0 or keep >= 10 ** 9:
                keep = None
        except (KeyError, ArithmeticError):
            keep = None
        return Response(build_cashflow(request.user, days=days, balance=balance, start=start, end=end, keep=keep))


class ComparePlansView(APIView):
    """GET /api/fp/compare-plans/?debts=1,2 - when each way of paying the cards
    finishes the debts. Only looks: nothing is switched."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .double_path import compare
        chosen = {int(x) for x in request.query_params.get("debts", "").split(",") if x.strip().isdigit()}
        return Response(compare(request.user, timezone.localdate(), chosen or None))


class OutlookView(APIView):
    """GET /api/fp/outlook/?target_months=36&budget=800&debts=1,2 - debt-free dates,
    what a target date takes, and what could help next. budget (a month, in CAD,
    for all debts) and debts (which to look at) are optional."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .outlook import build_outlook
        try:
            target = min(max(int(request.query_params.get("target_months", 36)), 1), 600)
        except ValueError:
            target = 36
        try:
            budget = float(request.query_params["budget"])
            budget = budget if 0 <= budget < 10 ** 8 else None      # also drops nan and inf
        except (KeyError, ValueError):
            budget = None
        chosen = request.query_params.get("debts", "")
        debt_ids = {int(x) for x in chosen.split(",") if x.strip().isdigit()} or None

        def amount(key):
            try:
                v = float(request.query_params.get(key) or 0)
            except ValueError:
                return 0.0
            return v if 0 <= v < 10 ** 8 else 0.0           # also drops nan and inf
        try:                                               # a card usage target the user picked, 1-99%
            usage = int(request.query_params.get("usage") or 0)
        except ValueError:
            usage = 0
        return Response(build_outlook(request.user, target_months=target, budget=budget, debt_ids=debt_ids,
                                      whatif_extra=amount("whatif_extra"), whatif_lump=amount("whatif_lump"),
                                      usage_target=usage if 1 <= usage <= 99 else None))


class InvestRoomView(APIView):
    """What's safely free to invest each month, and what to weigh first (general info)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .invest_room import build_invest_room
        return Response(build_invest_room(request.user))


class ForecastView(APIView):
    """The next 12 months and 5 years, in Canada and the India account (forecast.py)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .forecast import build
        return Response(build(request.user))


class HomeAccountView(APIView):
    """The India account: PUT {name, balance, balance_date, od_used, od_limit, od_rate, transfer_mode,
    monthly_transfer, investments: [ids paying into it]} creates or updates it; DELETE removes it."""
    permission_classes = [IsAuthenticated]

    def put(self, request):
        from datetime import date as _date
        from decimal import Decimal as _D, InvalidOperation
        from .forecast import build
        from .models import HomeAccount
        acc = HomeAccount.objects.filter(user=request.user).first() or HomeAccount(user=request.user)
        d = request.data
        try:
            for f in ("balance", "od_limit", "od_rate", "od_used", "min_balance"):
                if f in d and d[f] not in (None, ""):
                    v = _D(str(d[f]))
                    if not v.is_finite() or abs(v) >= 10 ** 12 or (f != "balance" and v < 0):
                        raise ValueError(f)
                    setattr(acc, f, v)
            if "monthly_transfer" in d:
                v = d["monthly_transfer"]
                acc.monthly_transfer = None if v in (None, "") else _D(str(v))
                if acc.monthly_transfer is not None and (acc.monthly_transfer < 0 or not acc.monthly_transfer.is_finite()):
                    raise ValueError("monthly_transfer")
            if "od_against" in d:
                from .models import Investment
                v = d["od_against"]
                acc.od_against = (Investment.objects.filter(user=request.user, pk=int(v)).first()
                                  if v not in (None, "") and str(v).isdigit() else None)
            if d.get("account_type") in dict(HomeAccount.ACCOUNT_TYPES):
                acc.account_type = d["account_type"]
            if d.get("transfer_mode") in ("match", "fixed"):
                acc.transfer_mode = d["transfer_mode"]
            if d.get("name"):
                acc.name = str(d["name"]).strip()[:100] or acc.name
            if "balance_date" in d:
                acc.balance_date = _date.fromisoformat(d["balance_date"]) if d["balance_date"] else None
        except (InvalidOperation, ValueError, TypeError) as e:
            return Response({"error": f"Check the {str(e) or 'amounts'}: numbers only."}, status=status.HTTP_400_BAD_REQUEST)
        if acc.balance_date is None:
            from django.utils import timezone
            acc.balance_date = timezone.localdate()
        acc.save()
        if isinstance(d.get("investments"), list):
            from .models import Investment
            ids = [int(i) for i in d["investments"] if str(i).isdigit()]
            acc.investments.set(Investment.objects.filter(user=request.user, id__in=ids))
            if not acc.deposits_picked:
                acc.deposits_picked = True
                acc.save(update_fields=["deposits_picked"])
        return Response(build(request.user))

    def delete(self, request):
        from .forecast import build
        from .models import HomeAccount
        HomeAccount.objects.filter(user=request.user).delete()
        return Response(build(request.user))


class ShortfallView(APIView):
    """Will the bank balance go below zero in the next 45 days, and ways to cover it.
    GET ?left=&returned=&destination= tries a trip before it's booked.
    POST {month: "YYYY-MM", changes: [{kind, recurring_item_id?, day?}]} saves the picked ones."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from datetime import date as _date
        from .shortfall import check
        trip = None
        if request.query_params.get("left") and request.query_params.get("returned"):
            try:
                trip = (_date.fromisoformat(request.query_params["left"]), _date.fromisoformat(request.query_params["returned"]),
                        str(request.query_params.get("destination") or "")[:80])
            except ValueError:
                return Response({"error": "Dates must be YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(check(request.user, trip=trip))

    def post(self, request):
        from .shortfall import apply, check
        try:
            apply(request.user, request.data.get("month"), request.data.get("changes"))
        except (TypeError, ValueError):
            return Response({"error": "month must be YYYY-MM."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(check(request.user))

    def delete(self, request, pk):
        from .models import MonthChange
        from .shortfall import check
        MonthChange.objects.filter(user=request.user, pk=pk).delete()
        return Response(check(request.user))


class PremiumCheckView(APIView):
    """Were the premiums, instalments and deposits paid? Checked against the statements."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .premium_check import check
        return Response(check(request.user))


class NetWorthView(APIView):
    """What you own minus what you owe. Bank balances (CAD) are the ones typed in,
    else each chequing/savings account's newest statement; investments are in their
    own currency, so the app converts them for the total."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(net_worth(request.user))


def net_worth(user):
    """Banks, debts and investments (each in its own currency) and the trend."""
    from expenses.account_views import bank_balances
    from .investments import summarize
    banks = [{"id": acc.id, "name": acc.name, "currency": "CAD", "balance": str(b) if b is not None else None,
              "as_of": as_of.isoformat() if as_of else None} for acc, b, as_of in bank_balances(user)]
    debts = [{"id": d.id, "name": d.name, "currency": "CAD", "balance": str(d.current_balance)}
             for d in Debt.objects.filter(user=user, is_active=True, current_balance__gt=0)]
    investments = []
    for inv in Investment.objects.filter(user=user, is_active=True).prefetch_related("payments"):
        investments.append({"id": inv.id, "name": inv.name, "kind": inv.kind, "currency": inv.currency,
                            "worth": summarize(inv)["worth"]})
    from .networth import history
    trend = [{**h, "banks": str(h["banks"]), "debts": str(h["debts"])} for h in history(user)]
    return {"banks": banks, "debts": debts, "investments": investments, "history": trend}


class BeforePaydayView(APIView):
    """GET: what has to be paid before the next paycheque, and the bank's
    available money. end_of_month: no pay left this month."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from assistant.tools import get_before_payday
        return Response(get_before_payday(request.user))


class CreditScoreView(APIView):
    """GET: the latest score per bureau, history and the outlook as card usage
    comes down. POST {bureau, score, as_of}: a score read in Borrowell or
    Credit Karma (one per bureau per day; the same day replaces it)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .credit import summary
        from .day_views import local_now
        return Response(summary(request.user, local_now(request.user).date()))

    def post(self, request):
        from datetime import date as _date
        from .credit import BUREAUS, CreditScore
        bureau = request.data.get("bureau")
        if bureau not in dict(BUREAUS):
            return Response({"error": "bureau must be equifax or transunion."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            score = int(request.data.get("score"))
            as_of = _date.fromisoformat(str(request.data.get("as_of")))
        except (TypeError, ValueError):
            return Response({"error": "Give the score and the date it's from."}, status=status.HTTP_400_BAD_REQUEST)
        if not 300 <= score <= 900:
            return Response({"error": "Canadian scores are between 300 and 900."}, status=status.HTTP_400_BAD_REQUEST)
        CreditScore.objects.update_or_create(user=request.user, bureau=bureau, as_of=as_of, defaults={"score": score})
        return self.get(request)


class CreditScoreDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk):
        from .credit import CreditScore
        CreditScore.objects.filter(user=request.user, pk=pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class UsagePlanView(APIView):
    """GET: the cards against this month's usage target, and the plan.
    PUT {"targets": {"2026-12": 90, ...}}: set or change months (0 removes one).
    PUT {"step_down": {"start": 90, "step": 5, "months": 6}}: 90, 85, 80...
    PUT {"strategy": "avalanche" | "usage"}: how the Planner pays the cards.
    PUT {"rule": {"start": 90, "step": 3, "floor": 30}}: the plan as a rule that works out
    every month by itself (null clears it); months set by hand still override it.
    The month's checklist follows straight away."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        from .usage_plan import card_status, continue_plan
        today = local_now(request.user).date()
        if continue_plan(request.user, today):          # the plan runs until the cards are paid off
            from .services import sync_current_month
            sync_current_month(request.user)
        return Response(card_status(request.user, today))

    def put(self, request):
        from .day_views import local_now
        from .services import sync_current_month
        from .usage_plan import clear_rule, set_rule, set_strategy, set_targets, step_down
        targets, steps, strategy = (request.data.get(k) for k in ("targets", "step_down", "strategy"))
        has_rule = "rule" in request.data
        rule = request.data.get("rule")
        if targets is None and steps is None and strategy is None and not has_rule:
            return Response({"error": "Send targets, step_down, rule or strategy."}, status=status.HTTP_400_BAD_REQUEST)
        if rule is not None and not isinstance(rule, dict):
            return Response({"error": "rule must be {start, step, floor}."}, status=status.HTTP_400_BAD_REQUEST)
        if targets is not None and not isinstance(targets, dict):
            return Response({"error": "targets must be {month: percent}."}, status=status.HTTP_400_BAD_REQUEST)
        if steps is not None and not isinstance(steps, dict):
            return Response({"error": "step_down must be {start, step, months}."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            with transaction.atomic():
                if has_rule:                                   # first, so months sent with it override it
                    if rule is None:
                        clear_rule(request.user)
                    else:
                        set_rule(request.user, rule.get("start"), rule.get("step"), rule.get("floor", 30),
                                 today=local_now(request.user).date())
                if targets is not None:
                    set_targets(request.user, targets)
                if steps is not None:
                    step_down(request.user, steps.get("start"), steps.get("step"), steps.get("months", 6),
                              today=local_now(request.user).date())
                if strategy is not None:
                    set_strategy(request.user, strategy, today=local_now(request.user).date(),
                                 leftover=request.data.get("leftover_debt"), base=request.data.get("double_base"))
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        sync_current_month(request.user)
        return self.get(request)


class ReadPolicyDocumentsView(APIView):
    """POST {"documents": [ids]}: Aurora reads the policy's documents and
    streams back what she finds and the plan with it (not saved)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        from django.http import StreamingHttpResponse
        from .access import can_use
        from .doc_models import Document
        from .plan_reader import MAX_DOCS, read_stream
        if not can_use(request.user, "aurora"):
            return Response({"error": "Aurora isn't turned on for your account."}, status=status.HTTP_403_FORBIDDEN)
        inv = get_object_or_404(Investment, pk=pk, user=request.user, kind="insurance")
        ids = request.data.get("documents")
        if not isinstance(ids, list) or not ids or len(ids) > MAX_DOCS or not all(isinstance(i, int) for i in ids):
            return Response({"error": f"Pick 1 to {MAX_DOCS} documents."}, status=status.HTTP_400_BAD_REQUEST)
        docs = list(Document.objects.filter(user=request.user, id__in=ids))
        if len(docs) != len(set(ids)):
            return Response({"error": "Document not found."}, status=status.HTTP_404_NOT_FOUND)
        res = StreamingHttpResponse(read_stream(inv, docs), content_type="application/x-ndjson")
        res["Cache-Control"] = "no-cache"
        res["X-Accel-Buffering"] = "no"           # pass each line on as it comes
        return res


class UpcomingView(APIView):
    """GET: every payment and paycheque from today to the end of the month, in date
    order, with the bank balance after each one (the Upcoming screen)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        from .upcoming import build_upcoming
        return Response(build_upcoming(request.user, local_now(request.user).date()))


class PaydayPlanView(APIView):
    """GET: what the coming paycheque (or the money until the next one) is for: bills,
    savings, what to hold for later, and what's safe to spend."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        from .payday_plan import payday_plan
        return Response(payday_plan(request.user, local_now(request.user).date()))


class TodayMoneyView(APIView):
    """GET: the Dashboard's "Today" block: safe to spend now, the next payday, the
    first day the bank goes below zero (if it does), and how full each card is."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        from .today_money import today_money
        return Response(today_money(request.user, local_now(request.user).date()))


class NotOnStatementView(APIView):
    """GET: this month's Planner payments ticked after the newest chequing statement
    (the Dashboard takes them off "Left this month" until the statement arrives)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        from .not_on_statement import ticked_not_on_statement
        return Response(ticked_not_on_statement(request.user, local_now(request.user).date()))


class ExtraPaidView(APIView):
    """GET: this month card by card (planned, paid, extra, on the statements) and this year's extra.
    POST {debt_id, amount, paid_on?, note?}: paid extra outside the plan (the balance comes down).
    DELETE /<id>/: remove one (the amount goes back on the balance)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .day_views import local_now
        from .extra_paid import extra_summary
        return Response(extra_summary(request.user, local_now(request.user).date()))

    def post(self, request):
        from datetime import date as _date
        from .day_views import local_now
        from .extra_paid import record_extra
        from .models import Debt
        debt = Debt.objects.filter(user=request.user, pk=request.data.get("debt_id")).first()
        if not debt:
            return Response({"error": "Pick one of your debts."}, status=status.HTTP_400_BAD_REQUEST)
        today = local_now(request.user).date()
        try:
            paid_on = _date.fromisoformat(str(request.data.get("paid_on") or today.isoformat())[:10])
            if paid_on > today:
                raise ValueError("The date can't be in the future.")
            record_extra(request.user, debt, request.data.get("amount"), paid_on, str(request.data.get("note") or ""))
        except (ValueError, ArithmeticError, TypeError) as e:
            msg = str(e) if isinstance(e, ValueError) and str(e) and "Invalid" not in str(e) else "Give an amount like 100."
            return Response({"error": msg}, status=status.HTTP_400_BAD_REQUEST)
        return self.get(request)

    def delete(self, request, pk=None):
        from .extra_paid import undo_extra
        if not pk or not undo_extra(request.user, pk):
            return Response({"error": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return self.get(request)
