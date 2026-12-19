import unittest
from unittest.mock import patch

import cloud_bot


class MiniAppSafetyTests(unittest.TestCase):
    def test_owner_check_rejects_unknown_user(self):
        self.assertFalse(cloud_bot.is_telegram_owner("unlisted-user"))

    def test_owner_check_accepts_configured_owner(self):
        cloud_bot.TELEGRAM_OWNER_IDS.add("test-owner")
        try:
            self.assertTrue(cloud_bot.is_telegram_owner("test-owner"))
        finally:
            cloud_bot.TELEGRAM_OWNER_IDS.discard("test-owner")

    def test_invalid_site_ids_are_rejected_before_storage_access(self):
        with patch.object(cloud_bot, "supabase_storage_request") as storage:
            for site_id in ("../escape", "bad/id", "", "a" * 101):
                with self.subTest(site_id=site_id):
                    with self.assertRaises(ValueError):
                        cloud_bot.download_site_from_supabase(site_id)
            storage.assert_not_called()

    def test_renderer_escapes_custom_content_and_preserves_controls(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "portfolio",
            "title": '<script>alert("x")</script>',
            "headline": '<img src=x onerror=alert(1)>',
            "primary_cta": '<b>Contact</b>',
            "items": ["Design", "Development"],
        })
        self.assertNotIn('<script>alert("x")</script>', html)
        self.assertNotIn('<img src=x onerror=alert(1)>', html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&lt;img", html)
        self.assertIn("Design", html)
        self.assertIn("Development", html)

    def test_invalid_custom_theme_colour_falls_back_safely(self):
        html = cloud_bot.render_interactive_webapp({
            "type": "store",
            "theme_hex": "red; background:url(javascript:alert(1))",
        })
        self.assertIn("--accent:#10b981", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
