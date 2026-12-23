from django.test import SimpleTestCase

from .tools import MUTATING_TOOLS, TOOL_HANDLERS, TOOL_SCHEMAS, set_theme


class ThemeTests(SimpleTestCase):
    """Asking Aurora for dark or light mode."""

    def test_dark_and_light_only(self):
        self.assertIn("set_theme", TOOL_HANDLERS)
        self.assertIn("set_theme", MUTATING_TOOLS)                 # the app switches from the actions
        self.assertIn("set_theme", {t["name"] for t in TOOL_SCHEMAS})
        self.assertEqual(set_theme(None, theme="dark", _ctx={}), {"ok": True, "message": "Switched to dark mode."})
        self.assertTrue(set_theme(None, theme="light")["ok"])
        self.assertFalse(set_theme(None, theme="blue")["ok"])
        self.assertFalse(set_theme(None)["ok"])
