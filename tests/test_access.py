"""Accounts, roles and email delivery."""
import unittest
from unittest.mock import patch

from ai_tool_hub.access import (ACCOUNT_LABELS, ADMIN, APPLICANTS, APPROVERS, CATALOG_EDITORS, MANAGERS, authenticate,
                    digest, manager_for)
from ai_tool_hub.notifications import send_email
from ai_tool_hub.ui import context

EMAIL = dict(sender="app@example.org", recipient="owner@example.org", app_url="https://demo.invalid",
             host="mail.example.org", username="user", password="secret",
             accounts={"manager1": "manager1@example.org"})


class AccessTest(unittest.TestCase):
    def test_roles(self):
        self.assertEqual(set(ACCOUNT_LABELS), APPLICANTS | MANAGERS | {ADMIN})
        self.assertTrue(APPLICANTS.isdisjoint(APPROVERS))
        self.assertEqual(APPROVERS, CATALOG_EDITORS)
        self.assertEqual((manager_for("applicant1"), manager_for("applicant2")), ("manager1", "manager2"))
        with self.assertRaises(PermissionError):
            manager_for(ADMIN)

    def test_authenticate(self):
        hashes = {"manager1": digest("random-secret")}
        self.assertTrue(authenticate("manager1", "random-secret", hashes))
        self.assertFalse(authenticate("manager1", "wrong", hashes))
        self.assertFalse(authenticate("manager1", "", {}))
        self.assertFalse(authenticate("intruder", "random-secret", {"intruder": digest("random-secret")}))


class EmailTest(unittest.TestCase):
    def sent_mail(self, call):
        with patch("ai_tool_hub.notifications.smtplib.SMTP_SSL") as smtp, \
                patch.object(context, "setting", return_value=EMAIL):
            status = call()
            client = smtp.return_value.__enter__.return_value
            return status, (client.send_message.call_args.args[0] if client.send_message.called else None)

    def test_disabled_without_settings_or_address(self):
        self.assertEqual(send_email({}, "owner@example.org", "Test", "Text"), "disabled")
        status, mail = self.sent_mail(lambda: context.email_account("applicant1", "Rozhodnutí", "Text"))
        self.assertEqual((status, mail), ("disabled", None))

    def test_owner_email_links_to_the_event(self):
        status, mail = self.sent_mail(lambda: context.email_owner("Dotaz v chatu", "event-1", "Ahoj", from_user=True))
        self.assertEqual((status, mail["To"]), ("sent", "owner@example.org"))
        self.assertIn("https://demo.invalid/?event=event-1", mail.get_content())
        self.assertIn("Zpráva od uživatele:\nAhoj", mail.get_content())
        _, mail = self.sent_mail(lambda: context.email_owner("Rozhodnutí o žádosti", "r", "Souhrn"))
        self.assertNotIn("Zpráva od uživatele", mail.get_content())

    def test_account_email(self):
        status, mail = self.sent_mail(lambda: context.email_account("manager1", "Nová žádost", "Souhrn"))
        self.assertEqual((status, mail["To"]), ("sent", "manager1@example.org"))
        self.assertNotIn("?event=", mail.get_content())


if __name__ == "__main__":
    unittest.main()
