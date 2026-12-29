"""Telegram incident card regressions carried over from an old worktree.

Both behaviours were already present on main when ported; these tests pin them.
"""
from __future__ import annotations

import json
import unittest
from urllib.parse import parse_qs
from unittest.mock import MagicMock, patch

from notification_center.http_api import TelegramSender
from notification_center.telegram_interactions import TelegramActionCodec

INCIDENT_ID = "inc_65a6d1eb7b094c0897332383d1084e42"


def _send(incident: dict) -> tuple[dict, TelegramActionCodec]:
    codec = TelegramActionCodec("focused-test-callback-secret")
    response = MagicMock()
    response.__enter__.return_value = response
    response.status = 200
    response.read.return_value = b'{"ok":true,"result":{"message_id":7,"chat":{"id":"42"}}}'
    sender = TelegramSender("test-token", "42", action_codec=codec,
                            severity_routes={"notify": {"chat_id": "42"}})
    base = {"id": INCIDENT_ID, "project": "hermes", "recipient": "operator", "kind": "incident",
            "severity": "critical", "state": "open", "notifications_muted": False, "title": "Disk"}
    with patch("urllib.request.urlopen", return_value=response) as send:
        sender.send({"incident": {**base, **incident}})
    return parse_qs(send.call_args.args[0].data.decode()), codec


class TelegramResolvedCardMenuTests(unittest.TestCase):
    def test_resolved_card_keeps_rule_and_mute_controls_without_ai_repair(self) -> None:
        form, codec = _send({"state": "resolved", "title": "Сервис восстановлен",
                             "body": "Проверка подтвердила восстановление."})
        keyboard = json.loads(form["reply_markup"][0])["inline_keyboard"]
        buttons = [button for row in keyboard for button in row]
        decoded = [codec.decode(button.get("callback_data", "")) for button in buttons]
        self.assertNotIn(("ai", INCIDENT_ID), decoded)
        self.assertIn(("mute", INCIDENT_ID), decoded)
        self.assertIn("https://notify.bezrabotnyi.com/admin/#/notification-rule/" + INCIDENT_ID,
                      [button.get("url") for button in buttons])


class TelegramIncidentBodyLineBreakTests(unittest.TestCase):
    def test_incident_body_line_breaks_survive_html_rendering(self) -> None:
        form, _ = _send({"body": "first line\nsecond line\n- item"})
        text = form["text"][0]
        self.assertIn("first line\nsecond line\n", text)
        self.assertNotIn("first line second line", text)


if __name__ == "__main__":
    unittest.main()
