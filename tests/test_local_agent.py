import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import local_agent


class LocalAgentApprovalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pending = dict(local_agent.PENDING_SYSTEM_COMMANDS)
        local_agent.PENDING_SYSTEM_COMMANDS.clear()

    def tearDown(self):
        local_agent.PENDING_SYSTEM_COMMANDS.clear()
        local_agent.PENDING_SYSTEM_COMMANDS.update(self.pending)

    async def test_run_requests_approval_without_executing(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1001),
            effective_message=message,
        )
        context = SimpleNamespace(args=["Get-Process"])
        with patch.object(local_agent, "is_telegram_owner", return_value=True):
            await local_agent.pc_run(update, context)
        message.reply_text.assert_awaited_once()
        self.assertEqual(len(local_agent.PENDING_SYSTEM_COMMANDS), 1)
        self.assertIn("Get-Process", message.reply_text.await_args.args[0])
        self.assertIsNotNone(message.reply_text.await_args.kwargs.get("reply_markup"))

    async def test_non_owner_cannot_request_or_approve_commands(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=2002),
            effective_message=message,
        )
        with patch.object(local_agent, "is_telegram_owner", return_value=False):
            await local_agent.pc_run(update, SimpleNamespace(args=["Get-Process"]))
        message.reply_text.assert_awaited_once_with("⛔ Owner-only command.")
        self.assertFalse(local_agent.PENDING_SYSTEM_COMMANDS)

        answer = AsyncMock()
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=2002),
            data="sysapprove:missing",
            answer=answer,
        )
        callback_update = SimpleNamespace(callback_query=query)
        with patch.object(local_agent, "is_telegram_owner", return_value=False):
            await local_agent.pc_command_approval(callback_update, SimpleNamespace())
        answer.assert_awaited_once_with("Owner-only action.", show_alert=True)

    async def test_reject_discards_command_without_execution(self):
        token = "reject-me"
        local_agent.PENDING_SYSTEM_COMMANDS[token] = {
            "user_id": "1001",
            "command": "Remove-Item important.txt",
            "created_at": 1,
            "expires_at": 9999999999,
        }
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=1001),
            data=f"sysreject:{token}",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(callback_query=query)
        with patch.object(local_agent, "is_telegram_owner", return_value=True), patch.object(
            local_agent, "execute_system_command", new=AsyncMock()
        ) as execute:
            await local_agent.pc_command_approval(update, SimpleNamespace())
        execute.assert_not_awaited()
        self.assertNotIn(token, local_agent.PENDING_SYSTEM_COMMANDS)
        query.edit_message_text.assert_awaited_once()

    async def test_approval_executes_once_only_for_requesting_owner(self):
        token = "approve-me"
        local_agent.PENDING_SYSTEM_COMMANDS[token] = {
            "user_id": "1001",
            "command": "Get-Process",
            "created_at": 1,
            "expires_at": 9999999999,
        }
        message = SimpleNamespace(reply_text=AsyncMock())
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=1001),
            data=f"sysapprove:{token}",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=message,
        )
        update = SimpleNamespace(callback_query=query)
        with patch.object(local_agent, "is_telegram_owner", return_value=True), patch.object(
            local_agent, "execute_system_command", new=AsyncMock(return_value="process list")
        ) as execute:
            await local_agent.pc_command_approval(update, SimpleNamespace())
            await local_agent.pc_command_approval(update, SimpleNamespace())
        execute.assert_awaited_once_with("Get-Process")
        message.reply_text.assert_awaited_once()
        self.assertNotIn(token, local_agent.PENDING_SYSTEM_COMMANDS)

    def test_expired_approval_is_removed(self):
        local_agent.PENDING_SYSTEM_COMMANDS["expired"] = {
            "user_id": "1001",
            "command": "Get-Process",
            "created_at": 1,
            "expires_at": 5,
        }
        local_agent.prune_pending_system_commands(now=5)
        self.assertNotIn("expired", local_agent.PENDING_SYSTEM_COMMANDS)

    def test_main_starts_polling_synchronously(self):
        fake_app = MagicMock()
        fake_builder = MagicMock()
        fake_builder.token.return_value = fake_builder
        fake_builder.build.return_value = fake_app
        with patch.object(local_agent, "TELEGRAM_TOKEN", "test-token"), patch.object(
            local_agent, "ApplicationBuilder", return_value=fake_builder
        ):
            local_agent.main()
        fake_app.run_polling.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
