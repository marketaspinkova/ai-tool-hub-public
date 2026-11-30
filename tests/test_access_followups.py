"""Regression tests for contextual license requests from the chat."""
from unittest import TestCase
from unittest.mock import patch

from ai_tool_hub.chat.routing import respond


class AccessFollowupTests(TestCase):
    catalog = [
        {"id": "canva", "name": "Canva"},
        {"id": "github", "name": "GitHub Copilot"},
        {"id": "m365", "name": "Microsoft 365 Copilot"},
    ]

    def assert_request(self, question, target, history=(), **context):
        with patch("ai_tool_hub.chat.routing.ask") as ask:
            answer, route = respond(None, self.catalog, history, question, **context)
        ask.assert_not_called()
        self.assertEqual(route, "license_request")
        self.assertEqual(answer.requested_tool_id, target)

    def test_explicit_request_after_recommendation(self):
        self.assert_request("Tak chci Canvu", "canva",
                            recommended=[{"tool_id": "canva", "reason": "vhodná pro prezentace"}])

    def test_short_name_uses_options_from_previous_clarification(self):
        self.assert_request("Tak já chci GitHub", "github", choice_ids=["m365", "github"])

    def test_short_name_uses_tool_from_previous_reply(self):
        history = [{"role": "assistant", "content": "GitHub Copilot", "tool_id": "github"}]
        self.assert_request("Tak já chci GitHub", "github", history)

    def test_form_question_uses_the_selected_tool(self):
        history = [{"role": "assistant", "content": "Canva", "tool_id": "canva"}]
        self.assert_request("Kde najdu formulář?", "canva", history)

    def test_short_name_without_context_does_not_select_a_tool(self):
        with patch("ai_tool_hub.chat.routing.ask") as ask:
            ask.return_value.status = "clarify"
            _, route = respond(None, self.catalog, (), "Tak já chci GitHub")
        ask.assert_called_once()
        self.assertEqual(route, "model")

    def test_lead_in_words_are_filler_words(self):
        # "tak" and "já" are left out, so no example needs its own variant with them.
        self.assert_request("Já chci licenci na Canvu", "canva")
        self.assert_request("Tak prosím o licenci", None)
