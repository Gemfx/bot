import unittest
from unittest.mock import patch
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cloud_bot


class TelegramMiniAppDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_serves_actions_for_the_resolved_bot_username(self):
        with patch.object(cloud_bot, "get_public_site_base_url", return_value="https://bot.example.com"), patch.object(
            cloud_bot, "TELEGRAM_BOT_USERNAME", "Shadowsmeinbot"
        ):
            response = await cloud_bot.serve_telegram_miniapp()

        self.assertEqual(response.status_code, 200)
        self.assertIn("Shadowsmeinbot", response.body.decode())
        for action in ("build", "myapps", "edit", "crypto", "social", "help"):
            self.assertIn(f'data-action="{action}"', response.body.decode())

    async def test_start_message_includes_web_app_button_and_builder_shortcut(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(effective_message=message)
        context = SimpleNamespace(args=[])
        with patch.object(cloud_bot, "get_public_site_base_url", return_value="https://bot.example.com"):
            await cloud_bot.tg_start(update, context)

        message.reply_text.assert_awaited_once()
        markup = message.reply_text.await_args.kwargs["reply_markup"]
        buttons = [button for row in markup.inline_keyboard for button in row]
        web_app_buttons = [button for button in buttons if button.web_app]
        self.assertEqual(len(web_app_buttons), 1)
        self.assertEqual(web_app_buttons[0].web_app.url, "https://bot.example.com/miniapp")
        self.assertTrue(any(button.callback_data == "miniapp:build" for button in buttons))


if __name__ == "__main__":
    unittest.main()
