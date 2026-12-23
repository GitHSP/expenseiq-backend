from datetime import date, datetime, timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import RecurringItem
from .pay_hours import HourlyPay, PayWeek, load, pays_in
from .schedule import payments
from .services import preview_next_month

TODAY = date(2026, 12, 23)


class PayHoursTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="ph@example.test", username="ph", password="x-Test-12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        # Paydays Jan 1, 15, 29. Pay covers up to 5 days before: Dec 14-20 and 21-27 for Jan 1.
        self.pay = RecurringItem.objects.create(user=self.user, label="Pay", amount=D("1600"), category="income",
                                                frequency="biweekly", anchor_date=date(2026, 12, 18), average_from="ACME")
        RecurringItem.objects.create(user=self.user, label="Rent", amount=D("1000"), due_day=1, category="fixed_expense")
        for p in (mock.patch("django.utils.timezone.localdate", return_value=TODAY),
                  mock.patch("financial_planner.day_views.local_now", return_value=datetime(2026, 12, 23, 9, 0))):
            p.start()
            self.addCleanup(p.stop)

    def put(self, **body):
        return self.api.put("/api/fp/pay-hours/", {"item": self.pay.id, **body}, format="json")

    def setup_hours(self, source="expected", **weeks):
        return self.put(setup={"net_per_hour": "20", "pay_delay_days": 5, "overtime_after": ""}, source=source,
                        weeks=weeks.get("weeks") or {"2026-12-14": 30, "2026-12-21": 32})

    def income(self):
        return {e["date"]: e["amount"] for e in payments(self.user, date(2027, 1, 31), TODAY) if e["income"]}

    def test_planned_stays_as_it_was_until_expected_is_chosen(self):
        before = self.income()
        r = self.setup_hours(source="planned")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.income(), before)
        pay = next(p for p in r.data["items"][0]["pays"] if p["payday"] == "2027-01-01")
        self.assertEqual((pay["planned"], pay["expected"], pay["all_entered"]), ("1600.00", "1240.00", True))
        self.assertEqual([w["start"] for w in pay["weeks"]], ["2026-12-14", "2026-12-21"])

    def test_expected_reaches_the_plan_and_the_schedule(self):
        planned = D(preview_next_month(self.user, TODAY)["income_total"])
        self.setup_hours()
        self.assertEqual(self.income()[date(2027, 1, 1)], D("1240.00"))
        self.assertEqual(self.income()[date(2027, 1, 15)], D("1600.00"))          # no hours: the usual pay
        self.assertEqual(D(preview_next_month(self.user, TODAY)["income_total"]), planned - 360)
        self.pay.refresh_from_db()
        self.assertEqual(self.pay.amount, D("1600"))                             # the item is never changed
        self.put(source="planned")
        self.assertEqual(self.income()[date(2027, 1, 1)], D("1600"))             # and back; hours are kept
        self.assertEqual(PayWeek.objects.count(), 2)

    def test_one_week_typed_in_overtime_and_no_hours(self):
        self.put(setup={"net_per_hour": "20", "pay_delay_days": 5, "overtime_after": 40}, source="expected",
                 weeks={"2026-12-14": 44})
        self.assertEqual(self.income()[date(2027, 1, 1)], D("1720.00"))          # 40x20 + 4x30, and half the usual pay
        self.put(weeks={"2026-12-14": 0, "2026-12-21": 0})
        self.assertNotIn(D("1600"), [self.income().get(date(2027, 1, 1))])
        self.assertEqual(self.income()[date(2027, 1, 1)], D("0.00"))
        self.put(weeks={"2026-12-14": None, "2026-12-21": None})
        self.assertEqual(self.income()[date(2027, 1, 1)], D("1600"))

    def test_a_payday_moved_by_a_holiday_keeps_the_hours(self):
        self.setup_hours()
        RecurringItem.objects.filter(pk=self.pay.pk).update(anchor_date=date(2026, 12, 17))
        self.pay.refresh_from_db()
        pays = dict(pays_in(self.pay, 2026, 12, load(self.user)[self.pay.id]))
        self.assertEqual(pays[date(2026, 12, 31)], D("1240.00"))
        self.put(weeks={"2026-12-13": 10})                                       # replaces that week, not a second one
        self.assertEqual(PayWeek.objects.count(), 2)

    def test_time_off_is_not_taken_twice(self):
        from .away import TRYING
        from .citizen_models import Trip
        self.setup_hours()
        trip = (date(2026, 12, 21), date(2026, 12, 27), "Away")
        token = TRYING.set((trip,))
        try:
            self.assertEqual(self.income()[date(2027, 1, 1)], D("600.00"))       # trying a trip out: that week goes
        finally:
            TRYING.reset(token)
        Trip.objects.create(user=self.user, left=trip[0], returned=trip[1], destination="Away")
        self.assertEqual(self.income()[date(2027, 1, 1)], D("1240.00"))          # the hours typed in win
        self.put(weeks={"2026-12-21": None})
        self.assertEqual(self.income()[date(2027, 1, 1)], D("600.00"))           # not typed in: cut for the days away

    def test_actual_from_statements_for_past_months(self):
        from expenses.models import Account, Statement, StatementTransaction
        from expenses.models import Income
        acc = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        st = Statement.objects.create(user=self.user, account=acc, period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))
        for d, amt in ((date(2026, 11, 6), "1500"), (date(2026, 11, 20), "1450.50")):
            inc = Income.objects.create(user=self.user, title="ACME", amount=D(amt), date=d)
            StatementTransaction.objects.create(user=self.user, account=acc, statement=st, date=d, amount=D(amt), title="ACME",
                                                description="PAYROLL ACME", kind="income", income=inc)
        r = self.setup_hours(weeks={"2026-11-02": 35, "2026-11-09": 35})
        nov = next(m for m in r.data["months"] if m["month"] == "2026-11")
        self.assertEqual((nov["when"], nov["planned"], nov["expected"], nov["actual"]),
                         ("past", "3200.00", "3000.00", "2950.50"))
        nxt = next(m for m in r.data["months"] if m["month"] == "2027-01")
        self.assertIsNone(nxt["actual"])

    def test_deposit_beside_its_payday(self):
        from expenses.models import Account, Statement, StatementTransaction
        acc = Account.objects.create(user=self.user, name="Chequing", kind="chequing")
        st = Statement.objects.create(user=self.user, account=acc, period_start=date(2026, 12, 1), period_end=date(2026, 12, 20))
        StatementTransaction.objects.create(user=self.user, account=acc, statement=st, date=date(2026, 12, 17), amount=D("1555"),
                                            title="ACME", description="PAYROLL ACME", kind="income")
        pays = {p["payday"]: p["actual"] for p in self.api.get("/api/fp/pay-hours/").data["items"][0]["pays"]}
        self.assertEqual(D(pays["2026-12-18"]), D("1555"))
        self.assertIsNone(pays["2026-12-04"])

    def test_shifts_from_my_day(self):
        from .day_models import WorkWeek
        WorkWeek.objects.create(user=self.user, week_start=date(2026, 12, 21),
                                days={"0": [["09:00", "17:00"]], "4": [["20:00", "02:30"]]})
        r = self.setup_hours()
        pay = next(p for p in r.data["items"][0]["pays"] if p["payday"] == "2027-01-01")
        self.assertEqual([w["my_day_hours"] for w in pay["weeks"]], [None, 14.5])

    def test_bad_input_and_someone_elses_income(self):
        self.assertEqual(self.put(weeks={"2026-12-14": 30}).status_code, 400)     # no take-home rate yet
        self.assertEqual(self.put(setup={"net_per_hour": "abc"}).status_code, 400)
        self.setup_hours()
        for body in ({"weeks": {"2026-12-14": 200}}, {"weeks": {"x": 3}}, {"source": "actual"}, {"weeks": {"2026-12-14": "NaN"}}):
            self.assertEqual(self.put(**body).status_code, 400, body)
        self.assertEqual(PayWeek.objects.count(), 2)
        other = get_user_model().objects.create_user(email="o@example.test", username="o", password="x-Test-12345")
        api = APIClient()
        api.force_authenticate(other)
        self.assertEqual(api.put("/api/fp/pay-hours/", {"item": self.pay.id, "setup": {"net_per_hour": 1}}, format="json").status_code, 400)
        self.assertEqual(api.get("/api/fp/pay-hours/").data["items"], [])

    def test_aurora_and_the_recurring_list(self):
        from assistant.advisor_income import planned_income_rows
        from assistant.tools import get_pay_hours, set_pay_hours
        self.assertFalse(set_pay_hours(self.user, weeks=[{"week_of": "2026-12-23", "hours": 32}])["ok"])
        self.setup_hours(source="planned")
        r = set_pay_hours(self.user, weeks=[{"week_of": "2026-12-23", "hours": 20}])
        self.assertTrue(r["ok"], r)
        self.assertEqual(PayWeek.objects.get(week_start=date(2026, 12, 21)).hours, D("20"))
        self.assertEqual(HourlyPay.objects.get().source, "planned")
        self.assertEqual(get_pay_hours(self.user)["items"][0]["setup"]["source"], "planned")
        set_pay_hours(self.user, source="expected")
        self.assertEqual(planned_income_rows(self.user, 2027, 1)[0]["amount"], D("4200.00"))     # 1000 + 1600 + 1600
        item = next(i for i in self.api.get("/api/fp/recurring/").data if i["label"] == "Pay")
        self.assertEqual(item["expected_this_month"], "3200.00")
        self.assertEqual(item["amount"], "1600.00")
