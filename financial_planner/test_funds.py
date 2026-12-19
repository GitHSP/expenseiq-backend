from datetime import date, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .funds import FundPrices, WatchFund, figures

KEY = "k" * 24


def weekly(values, end=date(2026, 12, 11)):
    """Weekly closes ending on `end`, oldest first."""
    n = len(values)
    return {(end - timedelta(weeks=n - 1 - i)).isoformat(): v for i, v in enumerate(values)}


class FigureTests(TestCase):
    def test_steady_growth_is_low_risk_with_its_return(self):
        # 6 years of +0.1% a week, no swings.
        vals = [100 * 1.001 ** i for i in range(6 * 52 + 1)]
        f = figures(FundPrices(symbol="A", weekly=weekly(vals)))
        self.assertEqual(f["risk"], "low")
        self.assertAlmostEqual(f["return_1y"], (1.001 ** 52 - 1) * 100, delta=0.3)
        self.assertIsNotNone(f["return_5y"])
        self.assertEqual(f["worst_drop"], 0.0)

    def test_big_swings_are_high_risk_and_the_worst_drop_is_found(self):
        vals = [100 + (8 if i % 2 else -8) for i in range(60)] + [50, 60, 70]
        f = figures(FundPrices(symbol="B", weekly=weekly(vals)))
        self.assertEqual(f["risk"], "high")
        self.assertAlmostEqual(f["worst_drop"], (50 / 108 - 1) * 100, delta=0.1)
        self.assertIsNone(f["return_3y"])                        # not 3 years of history

    def test_too_little_history_gives_nothing(self):
        self.assertIsNone(figures(FundPrices(symbol="C", weekly=weekly([10] * 10))))


@override_settings(DEPLOY_KEY=KEY)
class WatchlistAndFeedTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="f@example.com", email="f@example.com", password="pw-12345678")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_add_fetch_and_see_the_figures(self):
        r = self.api.post("/api/fp/funds/", {"symbol": "xeqt.trt", "fee": "0.20"}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["funds"][0]["symbol"], "XEQT.TRT")
        self.assertIsNone(r.data["funds"][0]["figures"])           # no prices yet
        self.assertIn("not investment advice", r.data["note"])

        job = APIClient()
        self.assertEqual(job.get("/api/fp/funds/feed/").status_code, 404)              # no key: hidden
        due = job.get("/api/fp/funds/feed/", HTTP_X_DEPLOY_KEY=KEY).data["due"]
        self.assertEqual(due, [{"symbol": "XEQT.TRT", "need_name": True}])
        vals = [30 * 1.002 ** i for i in range(200)]
        r = job.post("/api/fp/funds/feed/", {"symbol": "XEQT.TRT", "adjusted": True, "name": "iShares Core Equity",
                                              "currency": "CAD", "weekly": weekly(vals)},
                     format="json", HTTP_X_DEPLOY_KEY=KEY)
        self.assertEqual(r.data["weeks"], 200)
        self.assertEqual(job.get("/api/fp/funds/feed/", HTTP_X_DEPLOY_KEY=KEY).data["due"], [])   # fresh now

        fund = self.api.get("/api/fp/funds/").data["funds"][0]
        self.assertEqual((fund["name"], fund["currency"], fund["fee"]), ("iShares Core Equity", "CAD", "0.20"))
        self.assertTrue(fund["adjusted"])
        self.assertEqual(fund["figures"]["risk"], "low")

        # A week later it's due again.
        FundPrices.objects.update(fetched_at=timezone.now() - timedelta(days=7))
        self.assertEqual(len(job.get("/api/fp/funds/feed/", HTTP_X_DEPLOY_KEY=KEY).data["due"]), 1)

    def test_bad_input_and_only_your_own_funds(self):
        self.assertEqual(self.api.post("/api/fp/funds/", {"symbol": "no spaces!"}, format="json").status_code, 400)
        self.assertEqual(self.api.post("/api/fp/funds/", {"symbol": "VTI", "fee": "abc"}, format="json").status_code, 400)
        other = get_user_model().objects.create_user(username="o@example.com", email="o@example.com", password="pw-12345678")
        theirs = WatchFund.objects.create(user=other, symbol="VTI")
        self.assertEqual(self.api.patch(f"/api/fp/funds/{theirs.id}/", {"fee": "0.03"}, format="json").status_code, 404)
        self.api.delete(f"/api/fp/funds/{theirs.id}/")
        self.assertTrue(WatchFund.objects.filter(pk=theirs.id).exists())
        self.assertEqual(self.api.get("/api/fp/funds/").data["funds"], [])

    def test_the_job_script_sends_prices_and_prints_no_symbols(self):
        import io
        import contextlib
        import scripts.fund_prices as job
        calls = []

        def fake_http(url, data=None, headers=None):
            calls.append((url, data))
            if "alphavantage" in url:
                if "WEEKLY_ADJUSTED" in url:
                    return {"Weekly Adjusted Time Series": {"2026-12-11": {"5. adjusted close": "43.37"}}}
                return {"bestMatches": [{"1. symbol": "SECRETSYM.TRT", "2. name": "Some Fund", "8. currency": "CAD"}]}
            if data is None:
                return {"due": [{"symbol": "SECRETSYM.TRT", "need_name": True}]}
            return {"ok": True}

        out = io.StringIO()
        with mock.patch.object(job, "_http", fake_http), mock.patch.object(job.time, "sleep"), \
                mock.patch.dict("os.environ", {"ALPHAVANTAGE_KEY": "x", "DEPLOY_KEY": KEY}), contextlib.redirect_stdout(out):
            self.assertEqual(job.main(), 0)
        sent = [d for u, d in calls if d is not None]
        self.assertEqual(sent[0]["weekly"], {"2026-12-11": "43.37"})
        self.assertEqual((sent[0]["name"], sent[0]["currency"]), ("Some Fund", "CAD"))
        self.assertNotIn("SECRETSYM", out.getvalue())
        self.assertIn("Updated 1", out.getvalue())


class SuggestListingTests(TestCase):
    def test_a_symbol_without_its_ending_gets_a_suggestion(self):
        import contextlib
        import io
        import scripts.fund_prices as job
        sent = []

        def fake_http(url, data=None, headers=None):
            if "alphavantage" in url:
                if "SYMBOL_SEARCH" in url:
                    return {"bestMatches": [{"1. symbol": "ABC.TRT", "4. region": "Toronto"},
                                            {"1. symbol": "ABCD", "4. region": "United States"}]}
                return {}                                          # no weekly prices
            if data is None:
                return {"due": [{"symbol": "ABC", "need_name": True}]}
            sent.append(data)
            return {"ok": True}

        with mock.patch.object(job, "_http", fake_http), mock.patch.object(job.time, "sleep"), \
                mock.patch.dict("os.environ", {"ALPHAVANTAGE_KEY": "x", "DEPLOY_KEY": KEY}), \
                contextlib.redirect_stdout(io.StringIO()):
            job.main()
        self.assertIn("Did you mean ABC.TRT (Toronto)?", sent[0]["error"])
        self.assertNotIn("ABCD", sent[0]["error"])


@override_settings(DEPLOY_KEY=KEY)
class HoldingsTests(TestCase):
    """An investment account's holdings: their prices come in with the job, and the
    account shows each one's figures, payout yield and share of the value."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="h@example.com", email="h@example.com", password="pw-12345678")
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_holdings_are_fetched_and_shown_with_their_yield(self):
        from decimal import Decimal
        res = self.api.post("/api/fp/investments/", {
            "kind": "portfolio", "name": "Test account", "currency": "CAD", "start_date": "2026-01-02",
            "payment": "60", "payment_frequency": "biweekly", "account_type": "tfsa",
            "current_value": "1000", "current_value_date": date.today().isoformat(),   # no deposits since "recurring_item": None,
            "holdings": [{"symbol": "sav.trt", "target": 60}, {"symbol": "BND.TRT", "target": 40}]}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["holdings"][0]["symbol"], "SAV.TRT")

        # The price job is asked for both, with no screener entry needed.
        due = self.api.get("/api/fp/funds/feed/", HTTP_X_DEPLOY_KEY=KEY).data["due"]
        self.assertEqual({d["symbol"] for d in due}, {"SAV.TRT", "BND.TRT"})

        # A savings ETF at $50 paying $0.125 a month: 3% a year.
        divs = {(date(2026, 12, 11) - timedelta(days=30 * i)).isoformat(): 0.125 for i in range(12)}
        self.api.post("/api/fp/funds/feed/", {"symbol": "SAV.TRT", "weekly": weekly([50 + i * 0.03 for i in range(60)]),
                                              "adjusted": True, "dividends": divs, "last_close": 50},
                      format="json", HTTP_X_DEPLOY_KEY=KEY)
        inv = self.api.get(f"/api/fp/investments/{res.data['id']}/").data
        rows = {r["symbol"]: r for r in inv["summary"]["holdings"]["rows"]}
        self.assertEqual(rows["SAV.TRT"]["amount"], 600.0)                  # 60% of the $1,000 balance
        self.assertEqual(rows["SAV.TRT"]["figures"]["yield_recent"], 3.0)
        self.assertEqual(rows["SAV.TRT"]["figures"]["yield_12m"], 3.0)
        self.assertIsNone(rows["BND.TRT"]["figures"])                       # no prices yet
        self.assertEqual(inv["summary"]["holdings"]["average"]["yield"], 3.0)
        self.assertEqual(inv["summary"]["holdings"]["total_target"], 100.0)

    def test_bad_holdings_are_refused(self):
        base = {"kind": "portfolio", "name": "X", "currency": "CAD", "start_date": "2026-01-02", "payment": "60"}
        for holdings in ([{"symbol": "A", "target": 70}, {"symbol": "B", "target": 40}],
                         [{"symbol": "A", "target": 10}, {"symbol": "a", "target": 10}],
                         [{"symbol": "bad sym!", "target": 10}]):
            res = self.api.post("/api/fp/investments/", {**base, "holdings": holdings}, format="json")
            self.assertEqual(res.status_code, 400, holdings)

    def test_the_job_sends_payouts(self):
        import contextlib
        import io
        import scripts.fund_prices as job
        sent = []

        def fake_http(url, data=None, headers=None):
            if "alphavantage" in url:
                return {"Weekly Adjusted Time Series": {
                    "2026-12-11": {"4. close": "50.01", "5. adjusted close": "50.01", "7. dividend amount": "0.0000"},
                    "2026-12-04": {"4. close": "50.00", "5. adjusted close": "49.90", "7. dividend amount": "0.1250"}}}
            if data is None:
                return {"due": [{"symbol": "SAV.TRT", "need_name": False}]}
            sent.append(data)
            return {"ok": True}

        with mock.patch.object(job, "_http", fake_http), mock.patch.object(job.time, "sleep"), \
                mock.patch.dict("os.environ", {"ALPHAVANTAGE_KEY": "x", "DEPLOY_KEY": KEY}), \
                contextlib.redirect_stdout(io.StringIO()):
            job.main()
        self.assertEqual(sent[0]["dividends"], {"2026-12-04": "0.1250"})
        self.assertEqual(sent[0]["last_close"], 50.01)
