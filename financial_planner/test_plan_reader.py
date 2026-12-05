import json
import shutil
import tempfile
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from . import documents as store
from .access import PageAccess
from .doc_models import Document
from .models import Investment
from .plan_reader import merge
from .redact import redact
from .test_policy_plan import PLAN

REPLY = """> Reading the yearly statement, Jan 2022 to Dec 2022.
> Fund went from 400.50 to 900.00.
```json
{"values": [{"date": "2022-06-30", "fund": 650}, {"date": "2022-12-31", "fund": 900}],
 "years": [{"from": "2022-01-01", "to": "2022-12-31", "premiums": 600, "charges": 200, "tax": 12,
            "growth": 111.5, "fund_start": 400.5, "fund_end": 900}]}
```"""


STATEMENT_TEXT = """--- page 1 ---
Policy Owner(s):   JANE QUINTANILLA
                   12 Maple Crescent
                   Springfield, ON  K1A 0B1
Policy Number: 77123456          Phone: (416) 555-0199
Total Fund Value as of January 1, 2022     $  400.50
Total Premiums Paid                          600.00
Total Fund Value as of December 31, 2022   $  900.00
"""


class FakeStream:
    def __init__(self, text):
        self.text_stream = [text[i:i + 40] for i in range(0, len(text), 40)]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class PlanReaderTests(TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.patch = override_settings(DOCS_DIR=self.dir)
        self.patch.enable()
        self.user = get_user_model().objects.create_user(email="r@example.test", username="r", password="x-Test-12345")
        PageAccess.objects.create(user=self.user, pages=None)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.inv = Investment.objects.create(user=self.user, kind="insurance", name="UL", provider="Insurer",
                                             currency="CAD", start_date=date(2021, 1, 1), payment=Decimal("50"),
                                             plan=PLAN)
        raw = b"%PDF-1.4\n% statement\n"
        self.doc = Document.objects.create(user=self.user, name="2022.pdf", kind="statement", investment=self.inv,
                                           content_type="application/pdf", size=len(raw), sha256="x",
                                           stored_as=store.save(raw))

    def tearDown(self):
        self.patch.disable()
        shutil.rmtree(self.dir, ignore_errors=True)

    def read(self, reply=REPLY, **body):
        with mock.patch("financial_planner.plan_reader.anthropic.Anthropic") as client,                 mock.patch("financial_planner.plan_reader.pdf_text", return_value=STATEMENT_TEXT):
            client.return_value.messages.stream.return_value = FakeStream(reply)
            res = self.client.post(f"/api/fp/investments/{self.inv.id}/read/", body or {"documents": [self.doc.id]},
                                   format="json")
            lines = [json.loads(x) for x in b"".join(res.streaming_content).decode().splitlines()] \
                if res.status_code == 200 else res.data
            return res, lines, client

    def test_merge_adds_values_and_years_and_keeps_the_plan(self):
        out = merge(PLAN, {"values": [{"date": "2021-12-31", "fund": 401}], "years": [], "face": 1})
        self.assertEqual(out["face"], PLAN["face"])                          # a set-up plan keeps its own
        self.assertEqual([v["fund"] for v in out["values"]], [300, 401])    # same date: the newer reading

    def test_reading_streams_and_returns_the_plan_unsaved(self):
        res, events, client = self.read()
        self.assertEqual(res.status_code, 200)
        kinds = [e["t"] for e in events]
        self.assertIn("text", kinds)
        self.assertEqual(kinds[-1], "done", events[-1])
        done = events[-1]
        self.assertEqual(done["summary"]["values_added"], 2)
        self.assertEqual(done["summary"]["years_added"][0]["from"], "2022-01-01")
        self.assertEqual(done["plan"]["values"][-1], {"date": "2022-12-31", "fund": 900.0})
        # The PDF went to Aurora; nothing was saved.
        sent = client.return_value.messages.stream.call_args.kwargs["messages"][0]["content"]
        # Only the text went, with the personal details blanked.
        self.assertEqual([c["type"] for c in sent], ["text", "text"])
        for secret in ("QUINTANILLA", "JANE", "Maple", "K1A 0B1", "77123456", "555-0199"):
            self.assertNotIn(secret, sent[0]["text"])
        self.assertIn("600.00", sent[0]["text"])
        self.assertTrue(any(e["t"] == "step" and e["text"].startswith("Hid your details") for e in events))
        self.inv.refresh_from_db()
        self.assertEqual(len(self.inv.plan["values"]), 2)

    def test_bad_reply_and_access(self):
        _, events, _ = self.read(reply="> nothing useful")
        self.assertEqual(events[-1]["t"], "error")
        other = get_user_model().objects.create_user(email="o@example.test", username="o", password="x-Test-12345")
        PageAccess.objects.create(user=other, pages=None)
        self.client.force_authenticate(other)
        res, _, _ = self.read()
        self.assertEqual(res.status_code, 404)                              # not their policy
        self.client.force_authenticate(self.user)
        PageAccess.objects.filter(user=self.user).update(pages=["investments"])
        res, _, _ = self.read()
        self.assertEqual(res.status_code, 403)                              # Aurora is off for them


class RedactTests(TestCase):
    def test_names_numbers_and_addresses_go_amounts_stay(self):
        user = get_user_model().objects.create_user(email="jq@example.test", username="jq", password="x-Test-12345",
                                                    first_name="Jane", last_name="Quintanilla")
        text = "\n".join([
            "Designed for: Jane Quintanilla, Male, Age 30",
            "ROBERTO QUINTANILLA      Brother          50%",
            "Life Insured   JANE QUINTANILLA",
            "Contract #: AB-99812  Date of Birth: May 4, 1996  SIN 123-456-789",
            "Email jane.q@mail.test  Apt 4, 55 King Street W, Toronto M5V 2T6",
            "Surrender Value as of Oct 16, 2026     1,234.56   100000.00   the surrender value",
        ])
        out, counts = redact(text, user)
        for secret in ("Jane", "QUINTANILLA", "ROBERTO", "AB-99812", "1996", "123-456-789", "jane.q", "King Street", "M5V 2T6"):
            self.assertNotIn(secret, out)
        for kept in ("Surrender Value", "1,234.56", "100000.00", "Oct 16, 2026", "Brother", "50%"):
            self.assertIn(kept, out)
        self.assertGreaterEqual(counts["name"], 5)
