import json
from datetime import date, time
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from . import transit
from .models import Account, Expense, Statement, StatementTransaction, TransitTap

TODAY = date(2026, 12, 24)
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def row(when, day=None, kind="ride", agency="ttc", amount="3.30", place="FIRST STATION", discount="0"):
    return {"date": day, "time": when, "kind": kind, "agency": agency, "amount": amount, "place": place, "discount": discount}


class TransitTests(TestCase):
    def setUp(self):
        make = get_user_model().objects.create_user
        self.user = make(email="t@example.test", username="t", password="x-Test-12345")
        self.other = make(email="o@example.test", username="o", password="x-Test-12345")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        p = mock.patch("expenses.transit_views._today", return_value=TODAY)
        p.start()
        self.addCleanup(p.stop)

    def tap(self, day, at, kind="ride", agency="ttc", amount="3.30", user=None):
        return TransitTap.objects.create(user=user or self.user, date=day, time=time.fromisoformat(at), kind=kind,
                                         agency=agency, amount=D(amount), place="X")

    # ── reading ──
    def test_rows_as_copied_from_a_picture(self):
        def r(**kw):
            return transit._from_text({"date_heading": "", "title": "", "place": "", "agency": "", "amount": "", "discount": "", "time": "", **kw})
        a = r(date_heading="01 Dec 2026", title="Fare Payment", agency="Toronto Transit Commission", amount="$0.00",
              discount="$3.30", time="12:01 AM")
        self.assertEqual((a["date"], a["time"], a["kind"], a["agency"], a["amount"], a["discount"]),
                         ("2026-12-01", "00:01", "ride", "ttc", "0.00", "3.30"))
        self.assertEqual(r(title="Free Transfer", agency="Toronto Transit Commission", time="12:16 PM")["time"], "12:16")
        on = r(title="Tap On", agency="GO Transit", amount="$3.70", time="07:39 PM")
        self.assertEqual((on["date"], on["kind"], on["agency"], on["amount"]), (None, "tap_on", "go", "3.70"))
        self.assertEqual(r(title="Tap Off", agency="GO Transit", amount="+$1.00", time="08:00 PM")["amount"], "-1.00")
        load = r(title="Load Amount", place="PRESTO System", amount="+$20.00", time="12:01 AM")
        self.assertEqual((load["kind"], load["amount"]), ("load", "20.00"))
        self.assertIsNone(r(title="Tap On", amount="$3.70"))                       # cut off: no time

    def test_read_endpoint(self):
        answer = json.dumps({"screenshots": [{"rows": [{"date_heading": "01 Dec 2026", "title": "Fare Payment", "place": "A",
                             "agency": "Toronto Transit Commission", "amount": "$3.30", "discount": "", "time": "09:49 PM"}]}]})
        send = lambda data=PNG, n=1: self.api.post("/api/transit/read/", {"files": [SimpleUploadedFile(f"{i}.png", data) for i in range(n)]})
        with mock.patch("expenses.review_suggest.ai_available", return_value=False):
            self.assertEqual(send().status_code, 403)
        with mock.patch("expenses.review_suggest.ai_available", return_value=True), \
                mock.patch("expenses.transit._ask", return_value=answer) as ask:
            r = send()
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["shots"][0][0]["time"], "21:49")
            self.assertEqual(ask.call_args[0][0][0]["source"]["media_type"], "image/png")
            self.assertEqual(send(b"%PDF-1.4").status_code, 400)
            self.assertEqual(send(n=5).status_code, 400)
            self.assertEqual(send(n=2).status_code, 503)                            # one answer for two pictures
            ask.side_effect = RuntimeError("down")
            self.assertEqual(send().status_code, 503)
        self.assertFalse(TransitTap.objects.exists())

    # ── dates ──
    def test_a_missing_date_comes_from_the_overlap(self):
        a = [row("22:00", "2026-12-15"), row("19:39", "2026-12-15", "tap_on", "go", "3.70"), row("13:25", "2026-12-15", "tap_on", "go", "3.70")]
        b = [row("19:39", None, "tap_on", "go", "3.70"), row("13:25", None, "tap_on", "go", "3.70"), row("00:16", None, amount="0"),
             row("22:19", "2026-12-14")]
        c = [row("13:25", None, "tap_on", "go", "3.70"), row("00:16", None, amount="0"), row("00:05", None, amount="0")]  # only b helps
        days = transit.arrange(self.user, [c, b, a], TODAY)
        self.assertEqual([(d["date"], d["check"], len(d["rows"])) for d in days],
                         [("2026-12-15", False, 5), ("2026-12-14", False, 1)])

    def test_one_match_or_none_asks_the_user(self):
        a = [row("22:06", "2026-12-23"), row("17:41", "2026-12-23", "tap_on", "go", "3.70")]
        one = [row("22:06"), row("08:00")]                          # the same minute could be another day
        none = [row("07:07"), row("09:00", "2026-12-10")]
        days = transit.arrange(self.user, [a, one, none], TODAY)
        self.assertEqual(sorted((str(d["date"]), len(d["rows"])) for d in days if d["check"]), [("2026-12-23", 2), ("None", 1)])

    def test_never_an_older_day_than_the_heading_below(self):
        a = [row("22:06", "2026-12-05"), row("21:00", "2026-12-05")]
        b = [row("22:06"), row("21:00"), row("09:00", "2026-12-10")]
        self.assertEqual([d["date"] for d in transit.arrange(self.user, [a, b], TODAY) if d["check"]], [None])

    def test_saved_trips_help_and_are_marked(self):
        self.tap(date(2026, 12, 3), "22:04")
        self.tap(date(2026, 12, 3), "18:49")
        days = transit.arrange(self.user, [[row("22:04"), row("18:49"), row("09:08")]], TODAY)
        self.assertEqual((days[0]["date"], [r["already"] for r in days[0]["rows"]]), ("2026-12-03", [True, True, False]))

    # ── saving ──
    def test_save_skips_what_is_there_and_never_touches_expenses(self):
        rows = [row("09:00", "2026-12-01"), row("09:00", "2026-12-01"), row("21:00", "2026-12-01"),
                row("00:01", "2026-12-02", "load", "other", "20")]
        post = lambda rows: self.api.post("/api/transit/", {"rows": rows}, format="json")
        self.assertEqual(post(rows).json(), {"saved": 3})
        self.assertEqual(post(rows).json(), {"saved": 0})
        self.assertFalse(Expense.objects.exists())
        for bad in ([row("09:00")], [row("09:00", "2027-01-05")], [row("nope", "2026-12-01")], [{}], [], None, ["x"],
                    [row("09:00", "2026-12-01", amount="NaN")], [row("09:00", 5)]):
            self.assertEqual(post(bad).status_code, 400, bad)
        self.assertEqual(self.api.post("/api/transit/arrange/", {"shots": ["x"]}, format="json").status_code, 400)

    def test_only_your_own_trips(self):
        theirs = self.tap(date(2026, 12, 1), "09:00", user=self.other)
        self.assertEqual(self.api.get("/api/transit/").json()["months"], [])
        self.assertEqual(self.api.delete(f"/api/transit/{theirs.id}/").status_code, 404)
        mine = self.tap(date(2026, 12, 1), "09:00")
        self.assertEqual(self.api.delete(f"/api/transit/{mine.id}/").status_code, 204)
        self.assertEqual(TransitTap.objects.get().user, self.other)

    # ── the month ──
    def test_month_totals(self):
        d = date(2026, 12, 1)
        self.tap(d, "09:00")
        self.tap(d, "09:40", amount="0")
        self.tap(d, "17:00", "tap_on", "go", "3.70")
        self.tap(d, "17:20", "tap_off", "go", "0")
        self.tap(d, "18:00", "load", "other", "20")
        s = transit.summary(self.user, "2026-12", TODAY)
        self.assertEqual((s["spent"], s["loaded"], s["per_day"]), ("7.00", "20.00", "7.00"))
        self.assertEqual((s["ttc"]["paid"], s["ttc"]["free"], s["go"]["rides"], s["go"]["minutes"]), (1, 1, 1, 20))
        self.assertEqual(s["ttc_only"], {"trips": 2, "cost": "6.60"})
        self.assertEqual(len(s["by_day"][0]["taps"]), 4)

    def test_the_limit_and_when_it_is_reached(self):
        self.assertEqual([transit.ttc_cap(date(*x)) for x in ((2026, 8, 31), (2026, 9, 1), (2026, 12, 31), (2027, 1, 1))], [None, 47, 47, 40])
        for day in range(1, 11):
            for at in ("08:00", "12:00"):
                self.tap(date(2027, 1, day), at)
        lim = transit.summary(self.user, "2027-01", date(2027, 1, 11))["limit"]
        self.assertEqual((lim["trips"], lim["paid"], lim["left"], lim["cost"], lim["expected"], lim["reached_on"]),
                         (40, 20, 20, "132.00", 62, "2027-01-20"))
        self.assertIsNone(transit.summary(self.user, "2027-01", date(2027, 2, 3))["limit"]["expected"])   # over: no guess

    def test_just_missed_transfers(self):
        self.tap(date(2026, 11, 30), "22:03")
        self.tap(date(2026, 12, 1), "00:13")                                        # 10 minutes past 2 hours
        self.tap(date(2026, 12, 2), "18:40", "tap_on", "go", "3.70")
        self.tap(date(2026, 12, 2), "22:03")                                        # 23 minutes past 3 hours
        self.tap(date(2026, 12, 3), "09:00")                                        # hours later: a new trip
        s = transit.summary(self.user, "2026-12", TODAY)
        self.assertEqual([(m["date"], m["from"], m["minutes_late"]) for m in s["missed"]],
                         [("2026-12-01", "ttc", 10), ("2026-12-02", "go", 23)])
        self.assertEqual(s["missed_total"], "6.60")

    # ── statements ──
    def statement(self, *rows, n=1, end=30):
        acc, _ = Account.objects.get_or_create(user=self.user, name="Chequing", defaults={"kind": "chequing"})
        st = Statement.objects.create(user=self.user, account=acc, filename=f"{n}.pdf", period_start=date(2026, 11, 1),
                                      period_end=date(2026, 11, end))
        for d, text, amount, *kind in rows:
            StatementTransaction.objects.create(user=self.user, statement=st, account=acc, date=date(2026, 11, d), description=text,
                                                title=text.title(), amount=D(amount), kind=kind[0] if kind else "expense", category="Transport")

    def test_what_the_statements_paid(self):
        same = (5, "VISA DEBIT RETAIL PURCHASE PRESTO MOBI/AAA 1", "-20")
        self.statement((1, "VISA DEBIT RETAIL PURCHASE PRESTO MOBI/BBB 2", "-156"), same, (9, "PRESTO", "-3.30"), (9, "PRESTO", "-3.30"),
                       (12, "RETAIL PURCHASE PRESTO MOBI/CCC 3", "-10", "transfer"), (13, "PRESTO REFUND", "3.30"),
                       (14, "GO TRANSIT UNION", "-8.10"), (15, "PRESTONE AUTO PARTS", "-40"))
        self.statement(same, n=2, end=29)                                           # an overlapping statement
        self.tap(date(2026, 11, 4), "09:00", "load", "other", "20")
        self.tap(date(2026, 11, 28), "09:00", "load", "other", "30")
        s = transit.summary(self.user, None, TODAY)
        st = s["statements"]
        self.assertEqual((s["month"], len(st["charges"])), ("2026-11", 7))
        self.assertEqual((st["passes"], st["loads"], st["fares"], st["total"]), ("156.00", "30.00", "14.70", "197.40"))
        self.assertEqual((st["not_counted"], st["not_on_statement"], st["up_to"]), ("10.00", "30.00", "2026-11-30"))
        self.assertEqual(st["by_month"], [{"month": "2026-11", "total": "197.40"}])
        self.assertEqual(s["by_day"], [])                                           # charges aren't trips

    def test_statements_without_transit(self):
        self.statement((1, "GROCERIES", "-20"))
        self.assertIsNone(transit.summary(self.user, None, TODAY)["statements"])

    def test_empty_and_aurora(self):
        s = transit.summary(self.user, "bad", TODAY)
        self.assertEqual((s["month"], s["limit"], s["by_day"]), ("2026-12", None, []))
        self.tap(date(2026, 12, 1), "09:00")
        from assistant.tools import get_transit
        self.assertEqual({k: v for k, v in get_transit(self.user, month="2026-12").items() if k != "ok"},
                         self.api.get("/api/transit/?month=2026-12").json())
