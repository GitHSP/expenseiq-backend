from types import SimpleNamespace as NS
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from financial_planner.access import PageAccess


class AuroraProTests(TestCase):
    """Aurora Pro: a stronger model, picked per message, only for users the admin allows."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="pro@example.test", username="pro", password="x-Test-12345")
        self.access = PageAccess.objects.create(user=self.user, pages=["dashboard", "aurora"])
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def chat(self, **extra):
        answer = NS(stop_reason="end_turn", content=[NS(type="text", text="Certainly.")])
        with mock.patch("assistant.views.anthropic.Anthropic") as A, \
             mock.patch("assistant.views.settings.ANTHROPIC_API_KEY", "k"), \
             mock.patch("assistant.views.settings.ANTHROPIC_MODEL", "everyday-model"):
            A.return_value.messages.create.return_value = answer
            res = self.client.post("/api/assistant/chat/", {"messages": [{"role": "user", "content": "plan my loan"}], **extra},
                                   format="json")
            model = A.return_value.messages.create.call_args.kwargs["model"] if A.return_value.messages.create.called else None
        return res, model

    @override_settings(AURORA_ADMIN_ONLY=True)
    def test_pro_is_not_for_other_users(self):
        res, model = self.chat(pro=True)
        self.assertEqual(res.status_code, 403)
        self.assertIsNone(model)
        self.assertFalse(self.client.get("/api/assistant/quick-questions/").data["pro_allowed"])

    @override_settings(AURORA_ADMIN_ONLY=True)
    def test_only_the_admin_has_aurora_for_now(self):
        self.access.pages = None                                   # "every page"
        self.access.save()
        from financial_planner.access import allowed_pages
        self.assertNotIn("aurora", allowed_pages(self.user))
        self.assertIn("dashboard", allowed_pages(self.user))
        res = self.client.post("/api/assistant/chat/", {"messages": [{"role": "user", "content": "hi"}]}, format="json")
        self.assertEqual(res.status_code, 403)

    @override_settings(AURORA_ADMIN_ONLY=True)
    def test_pro_uses_the_stronger_model_only_when_asked(self):
        self.user.is_staff = True                                  # the admin
        self.user.save()
        self.assertTrue(self.client.get("/api/assistant/quick-questions/").data["pro_allowed"])
        res, model = self.chat(pro=True)
        self.assertEqual(model, "claude-sonnet-5-5")
        self.assertTrue(res.data["pro"])
        res, model = self.chat()
        self.assertEqual(model, "everyday-model")
        self.assertNotIn("pro", res.data)


class ThinkingEffortTests(TestCase):
    def test_claude_5_models_think_hard_and_older_ones_get_nothing(self):
        from .views import thinking_effort
        self.assertEqual(thinking_effort("claude-haiku-5-5"), {"output_config": {"effort": "high"}})
        self.assertEqual(thinking_effort("claude-sonnet-5-5"), {"output_config": {"effort": "high"}})
        self.assertEqual(thinking_effort("claude-haiku-4-5"), {})
        self.assertEqual(thinking_effort(None), {})
