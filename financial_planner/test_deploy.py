import os
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase
from rest_framework.test import APIClient

KEY = "d" * 32


class DeployTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        p = mock.patch("financial_planner.deploy_views.LOG", Path(self.dir.name) / "deploy.log")
        p.start()
        self.addCleanup(p.stop)

    def test_hidden_without_the_key(self):
        with mock.patch.dict(os.environ, {"DEPLOY_KEY": KEY}):
            self.assertEqual(self.api.post("/api/fp/deploy/").status_code, 404)
            self.assertEqual(self.api.get("/api/fp/deploy/", HTTP_X_DEPLOY_KEY="wrong").status_code, 404)
        with mock.patch.dict(os.environ, {"DEPLOY_KEY": ""}):
            self.assertEqual(self.api.post("/api/fp/deploy/", HTTP_X_DEPLOY_KEY="").status_code, 404)

    def test_starts_once_and_reports_only_the_outcome(self):
        from financial_planner import deploy_views
        with mock.patch.dict(os.environ, {"DEPLOY_KEY": KEY}), \
                mock.patch("financial_planner.deploy_views.subprocess.Popen") as popen:
            r = self.api.post("/api/fp/deploy/", HTTP_X_DEPLOY_KEY=KEY)
            self.assertEqual(r.status_code, 202)
            self.assertEqual(popen.call_args_list[0][0][0][:2], ["bash", "-c"])
            self.assertEqual(self.api.post("/api/fp/deploy/", HTTP_X_DEPLOY_KEY=KEY).status_code, 409)   # still running
            deploy_views.LOG.write_text("Already up to date.\nuser 3: 4 rows fixed\n  Applying financial_planner.0037_x... OK\n"
                                        "Deployed. Site reloaded.\nEXIT 0\n", encoding="utf-8")
            out = self.api.get("/api/fp/deploy/", HTTP_X_DEPLOY_KEY=KEY).json()
        self.assertEqual((out["running"], out["exit"]), (False, 0))
        self.assertEqual(out["lines"], ["Applying financial_planner.0037_x... OK", "Deployed. Site reloaded.", "EXIT 0"])
