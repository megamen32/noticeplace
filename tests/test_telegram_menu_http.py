from __future__ import annotations

import json
import unittest
from urllib.parse import parse_qs
from unittest.mock import MagicMock, patch

from notification_center.http_api import TelegramSender
from notification_center.telegram_interactions import TelegramActionCodec


class TelegramResolvedCardMenuTests(unittest.TestCase):
    def test_resolved_card_keeps_rule_and_mute_controls_without_ai_repair(self) -> None:
        incident_id = "inc_65a6d1eb7b094c0897332383d1084e42"
        codec = TelegramActionCodec("focused-test-callback-secret")
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = b'{"ok":true,"result":{"message_id":7,"chat":{"id":"42"}}}'
        sender = TelegramSender("test-token", "42", action_codec=codec,
                                severity_routes={"notify": {"chat_id": "42"}})
        payload = {"incident": {
            "id": incident_id,
            "project": "hermes",
            "recipient": "operator",
            "kind": "incident",
            "severity": "critical",
            "state": "resolved",
            "notifications_muted": False,
            "title": "Сервис восстановлен",
            "body": "Проверка подтвердила восстановление.",
        }}

        with patch("urllib.request.urlopen", return_value=response) as send:
            sender.send(payload)

        form = parse_qs(send.call_args.args[0].data.decode())
        keyboard = json.loads(form["reply_markup"][0])["inline_keyboard"]
        buttons = [button for row in keyboard for button in row]
        decoded = [codec.decode(button.get("callback_data", "")) for button in buttons]
        self.assertNotIn(("ai", incident_id), decoded)
        self.assertIn(("mute", incident_id), decoded)
        self.assertIn("https://notify.bezrabotnyi.com/admin/#/notification-rule/" + incident_id,
                      [button.get("url") for button in buttons])


if __name__ == "__main__":
    unittest.main()
