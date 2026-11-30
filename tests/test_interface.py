"""End-to-end checks through Streamlit's AppTest, on a temporary SQLite database."""
import os
import re
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch

from ai_tool_hub.access import digest
from ai_tool_hub.chat.assistant import Answer, Recommendation
from ai_tool_hub.constants import CATEGORIES, FIELDS, request_labels
from ai_tool_hub.storage import ALREADY_LICENSED, DUPLICATE_PENDING, DUPLICATE_TOOL_NAME, Store, now
from ai_tool_hub.ui.admin import gap_questions
from ai_tool_hub.ui.chat import SENT_NOTICE, WELCOME

try:
    import streamlit
    from streamlit.testing.v1 import AppTest
except ImportError:
    AppTest = None

ENTRYPOINT = str((Path(__file__).parent.parent / "app.py").resolve())
EMAIL = dict(host="mail.example.org", sender="app@example.org", recipient="owner@example.org",
             username="user", password="sample", app_url="https://demo.invalid")


def button(app, label):
    return next(item for item in app.button if item.label == label)


def card_titles(app):
    """The titles of the catalog's tool cards, in order: the bold name and any license badge."""
    return [item.value for item in app.markdown
            if re.fullmatch(r"\*\*(.+?)\*\*( :\w+-badge\[[^\]]*\])?", item.value)
            and item.value.split("**")[1] not in FIELDS.values()]


def tool_names(app):
    """The names on the catalog's tool cards, without the bold and the license badge."""
    return {re.sub(r" :\w+-badge\[[^\]]*\]$", "", title).strip("*") for title in card_titles(app)}


def open_details(app, tool):
    """Click the tool card's "Podrobnosti", which opens the tool in a dialog."""
    app.button(key="details_" + tool["id"]).click().run()


def pick_category(app, name):
    """Click the catalog tile of a category."""
    next(item for item in app.button if item.key.startswith("category_tile_")
         and item.label.startswith(f"**{name}**")).click().run()


def resolve_buttons(app):
    """The "Vyřízeno" buttons of the unanswered questions, in the order of the list."""
    return [item for item in app.button if item.label == "Vyřízeno"]


def widget(items, label):
    return next(item for item in items if item.label == label)


@unittest.skipIf(AppTest is None, "Install Streamlit to run interface checks")
class InterfaceCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        previous = os.getcwd()
        os.chdir(directory.name)
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, previous)
        environment = patch.dict(os.environ, {"DATABASE_URL": ""})
        environment.start()
        self.addCleanup(environment.stop)
        streamlit.cache_data.clear()  # database initialization is cached per process
        self.db = Store()
        self.db.init()

    def login(self, account, **secrets):
        app = AppTest.from_file(ENTRYPOINT)
        app.secrets["login_hashes"] = {account: digest("sample")}
        for key, value in secrets.items():
            app.secrets[key] = value
        app.run()
        app.text_input[0].input(account)
        app.text_input[1].input("sample")
        app.button[0].click().run()
        self.assertFalse(app.exception)
        return app

    def go(self, app, page):
        app.radio(key="navigation").set_value(page).run()
        self.assertFalse(app.exception)
        return app

    def texts(self, app):
        """Chat messages in order: questions are plain text, answers Markdown (shown unescaped)."""
        messages = []
        for message in app.chat_message:
            for item in message.children.values():
                if item.type == "text":
                    messages.append(item.value)
                elif item.type == "markdown":
                    messages.append(re.sub(r"\\(.)", r"\1", item.value.replace("  \n", "\n")))
        return messages or [item.value for item in app.text]


class LoginTest(InterfaceCase):
    def test_startup_with_previous_access_module_loaded(self):
        with patch.dict(sys.modules, {"access": ModuleType("access")}):
            app = self.login("applicant1")
        self.assertEqual(app.radio(key="navigation").value, "Katalog")

    def test_login_and_logout(self):
        app = AppTest.from_file(ENTRYPOINT)
        app.secrets["login_hashes"] = {"applicant1": digest("sample")}
        app.run()
        app.text_input[0].input("applicant1")
        app.text_input[1].input("wrong")
        app.button[0].click().run()
        self.assertEqual(app.error[0].value, "Nesprávné přihlašovací údaje.")
        app = self.login("applicant1")
        token = app.session_state["browser_token"]
        self.assertEqual(self.db.browser_session(token)["account"], "applicant1")
        button(app, "Odhlásit se").click().run()
        self.assertIsNone(self.db.browser_session(token))
        self.assertIn("Přihlásit se", [item.label for item in app.button])

    def test_navigation_by_role(self):
        expected = {
            "applicant1": ["Katalog", "Chat", "Moje dotazy", "Moje licence"],
            "manager1": ["Katalog", "Chat", "Moje dotazy", "Ke zpracování"],
            "admin": ["Administrace", "Katalog", "Chat", "Ke zpracování"],
        }
        for account, pages in expected.items():
            with self.subTest(account=account):
                app = self.login(account)
                self.assertEqual(app.radio(key="navigation").options, pages)
                for page in pages:
                    self.assertFalse(self.go(app, page).error, page)


class ChatTest(InterfaceCase):
    def test_answer_rating_feedback_and_history(self):
        app = self.go(self.login("applicant1", email=EMAIL), "Chat")
        with patch("ai_tool_hub.notifications.smtplib.SMTP_SSL") as smtp:
            app.chat_input[0].set_value("Jak se jmenujete?").run()
            sent = smtp.return_value.__enter__.return_value.send_message
            mail = sent.call_args.args[0]
            self.assertEqual(mail["Subject"], "AI Tool Hub · Dotaz v chatu")
            self.assertIn("Zpráva od uživatele:\nJak se jmenujete?", mail.get_content())
            self.assertIn("Odpověď chatu:\nJsem poradce AI Tool Hubu.", mail.get_content())
            self.assertIn("Jsem poradce AI Tool Hubu.", self.texts(app))
            self.assertFalse([item for item in app.button if item.label in ("Ano", "Ne")])  # no rating per answer
            button(app, "Odeslat dotaz").click().run()  # an empty message saves neither the vote nor feedback
            self.assertTrue(app.error)
            self.assertIsNone(self.db.rows("SELECT vote FROM activity WHERE kind = 'chat'")[0]["vote"])
            self.assertEqual(sent.call_count, 1)
            app.text_area[0].input("Chybí příklad.")
            button(app, "Odeslat dotaz").click().run()
            self.assertIn("Chybí příklad.", sent.call_args.args[0].get_content())
            self.assertEqual(app.success[0].value, SENT_NOTICE)
            self.assertEqual(sent.call_count, 2)
            self.assertEqual(self.db.rows("SELECT vote FROM activity WHERE kind = 'chat'")[0]["vote"], 0)
        button(app, "Nový rozhovor").click().run()
        self.assertEqual(self.texts(app), [WELCOME])  # only the welcome, which is not a stored answer
        self.assertFalse([item for item in app.text_area])  # no answer yet, so nothing to send
        self.assertFalse([item for item in app.button if item.label == "Nový rozhovor"])  # nothing to restart

        # A new conversation started with an unsent feedback form does not keep the old form.
        app.chat_input[0].set_value("Jak se jmenujete?").run()
        self.assertEqual(len(app.text_area), 1)
        self.assertNotIn(WELCOME, self.texts(app))
        button(app, "Nový rozhovor").click().run()
        self.assertFalse(app.text_area)
        self.assertEqual(self.texts(app), [WELCOME])

        # An example question is sent with a click.
        button(app, "Máme firemní licenci na Codex?").click().run()
        self.assertEqual(self.texts(app)[0], "Máme firemní licenci na Codex?")
        self.assertIn("Firemní licence pro Codex je evidována.", self.texts(app)[-1])
        self.assertFalse([item for item in app.button if item.label == "Napsat dotaz"])  # already in the chat
        self.go(app, "Katalog")
        button(app, "Napsat dotaz").click().run()
        self.assertEqual(app.radio(key="navigation").value, "Chat")
        self.go(app, "Moje dotazy")
        self.assertIn("Jak se jmenujete?", self.texts(app))

    def test_chat_email_masks_both_question_and_answer(self):
        from ai_tool_hub.chat.assistant import Answer

        app = self.go(self.login("applicant1", email=EMAIL), "Chat")
        answer = Answer(status="answered", answer="První řádek\nKontakt answer@example.com")
        with (patch("ai_tool_hub.chat.routing.ask", return_value=answer),
              patch("ai_tool_hub.notifications.smtplib.SMTP_SSL") as smtp):
            app.chat_input[0].set_value("Dotaz k nástroji od question@example.com").run()
            sent = smtp.return_value.__enter__.return_value.send_message
            body = sent.call_args.args[0].get_content()
        self.assertIn("Dotaz k nástroji od [e-mail]", body)
        self.assertIn("Odpověď chatu:\nPrvní řádek\nKontakt [e-mail]", body)
        self.assertNotIn("@example.com", body)


    def test_the_assistant_avatar_uses_the_brand_colour(self):
        app = self.go(self.login("applicant1"), "Chat")
        styles = [item.proto.body for item in app.get("html")]
        self.assertTrue(any("stChatMessageAvatarAssistant" in style and "#C9DD03" in style for style in styles))

    def test_the_question_shows_before_the_answer_is_ready(self):
        app = self.go(self.login("applicant1"), "Chat")
        seen = []

        def slow_answer(ctx, history, conversation, question):
            seen.append(question)  # the answer is still being made here

        # Stop at the moment the answer is being made: no answer yet, no rerun.
        with patch("ai_tool_hub.ui.chat.answer_question", side_effect=slow_answer), patch("ai_tool_hub.ui.chat.st.rerun"):
            app.chat_input[0].set_value("Který nástroj na video?").run()
        self.assertEqual(seen, ["Který nástroj na video?"])
        bubbles = list(app.chat_message)
        self.assertEqual([bubble.name for bubble in bubbles[-2:]], ["user", "assistant"])
        self.assertEqual([item.value for item in bubbles[-2].children.values() if item.type == "text"],
                         ["Který nástroj na video?"])

    def test_a_failed_call_keeps_the_question_and_shows_the_error_in_the_chat(self):
        app = self.go(self.login("applicant1", email=EMAIL), "Chat")
        with (patch("ai_tool_hub.chat.routing.ask", side_effect=ValueError("Model nevrátil použitelnou odpověď.")),
              patch("ai_tool_hub.notifications.smtplib.SMTP_SSL") as smtp):
            app.chat_input[0].set_value("Který nástroj na video?").run()
            body = smtp.return_value.__enter__.return_value.send_message.call_args.args[0].get_content()
        # The owner still gets the question, with a failure notice instead of the reply.
        self.assertIn("Který nástroj na video?\n\nOdpověď chatu:\nOdpověď se nepodařilo vytvořit.", body)
        self.assertFalse(app.exception)
        self.assertIn("Který nástroj na video?", self.texts(app))
        self.assertEqual([item.value for item in app.error], ["Model nevrátil použitelnou odpověď."])
        with patch("ai_tool_hub.chat.routing.ask", side_effect=RuntimeError("bug")):
            app.chat_input[0].set_value("A na obrázky?").run()
        self.assertIn("A na obrázky?", self.texts(app))
        self.assertIn("Odpověď se nepodařilo vytvořit. Zkuste dotaz znovu.", [item.value for item in app.error])
        with patch("ai_tool_hub.chat.routing.ask", return_value=Answer(status="answered", answer="Runway.")) as model:
            app.chat_input[0].set_value("A na hudbu?").run()
        history = model.call_args.args[2]
        self.assertEqual([m["content"] for m in history], ["Který nástroj na video?", "A na obrázky?"])
        self.assertEqual(self.db.rows("SELECT outcome FROM activity WHERE kind = 'chat' ORDER BY created_at")[0]
                         ["outcome"], "error")

    def test_license_requests_from_chat(self):
        pika = next(tool for tool in self.db.catalog() if tool["name"] == "Pika")
        self.db.save_tool("admin", {**pika, "pricing": "Neověřeno"}, pika["id"])
        app = self.go(self.login("applicant1"), "Chat")
        app.chat_input[0].set_value("prosím přístup k pika").run()
        self.assertTrue(any("zatím není v katalogu ověřen" in text for text in self.texts(app)))
        # Answers are escaped Markdown: no link, image or emphasis unless it is a catalog website.
        self.assertFalse([item for item in app.markdown if "Pika" in item.value and "](" in item.value])
        app.chat_input[0].set_value("prosím přístup k n8n").run()
        self.assertTrue(any("Na n8n má firma licenci" in text for text in self.texts(app)))
        app.chat_input[0].set_value("prosím přístup ke claude code").run()
        [item for item in app.button if item.label == "Zažádat o licenci"][-1].click().run()
        self.assertEqual(app.subheader[0].value, "Žádost o licenci · Claude Code")

    def test_daily_limit_answers_without_calling_the_model(self):
        app = self.go(self.login("applicant1", MODEL_DAILY_LIMIT_PER_USER=0), "Chat")
        with patch("ai_tool_hub.chat.routing.ask") as model:
            app.chat_input[0].set_value("Volejte 777 123 456: který nástroj na prezentace?").run()
            model.assert_not_called()
        self.assertTrue(any("limit dotazů" in text for text in self.texts(app)))
        row = self.db.rows("SELECT question, outcome, route, model_call FROM activity WHERE kind = 'chat'")[0]
        self.assertEqual((row["outcome"], row["route"], row["model_call"]), ("limit", "limit", 0))
        self.assertNotIn("777", row["question"])


class ClarificationTest(InterfaceCase):
    def test_a_reply_that_picks_an_option_continues_the_earlier_question(self):
        app = self.go(self.login("applicant1"), "Chat")
        clarify = Answer(status="clarify", answer="Který Copilot myslíte?")
        with patch("ai_tool_hub.chat.routing.ask", return_value=clarify):
            app.chat_input[0].set_value("Máme copilot?").run()
        with patch("ai_tool_hub.chat.routing.ask", side_effect=AssertionError("no model call")):
            app.chat_input[0].set_value("GitHub").run()  # "Máme GitHub Copilot?" is answered from the catalog
        self.assertIn("Firemní licence pro GitHub Copilot", self.texts(app)[-1])
        with patch("ai_tool_hub.chat.routing.ask", return_value=Answer(status="answered", answer="Ano.")) as model:
            app.chat_input[0].set_value("GitHub").run()  # no clarification is pending any more
        self.assertEqual(model.call_args.args[3], "GitHub")


class RecommendationFollowUpTest(InterfaceCase):
    def test_a_pick_from_the_recommendation_and_a_bare_request_keep_the_tool(self):
        app = self.go(self.login("applicant1"), "Chat")
        canva, gamma = (next(t for t in self.db.catalog() if t["name"] == name) for name in ("Canva", "Gamma"))
        recommendation = Answer(status="answered", answer="Na tvorbu prezentací se hodí:\n- Canva\n- Gamma",
                                recommendations=[
                                    Recommendation(tool_id=canva["id"], reason="Má šablony prezentací"),
                                    Recommendation(tool_id=gamma["id"], reason="Vytvoří návrh z textu")])
        with patch("ai_tool_hub.chat.routing.ask", return_value=recommendation):
            app.chat_input[0].set_value("chci něco na prezentace").run()
        with patch("ai_tool_hub.chat.routing.ask", side_effect=AssertionError("no model call")):
            app.chat_input[0].set_value("tak canva").run()
            reply = self.texts(app)[-1]
            self.assertTrue(reply.startswith("Canva: Má šablony prezentací."))
            self.assertIn("omohu vám připravit žádost", reply)
            self.assertTrue([item for item in app.button if item.label == request_labels(canva).button])
            app.chat_input[0].set_value("chci licenci").run()  # the request is for the tool just picked
        self.assertIn("Na Canva má firma licenci. Pomohu vám připravit žádost", self.texts(app)[-1])

    def test_the_picked_tool_is_kept_when_its_answer_names_other_tools(self):
        app = self.go(self.login("applicant1"), "Chat")
        canva, gamma = (next(t for t in self.db.catalog() if t["name"] == name) for name in ("Canva", "Gamma"))
        recommendation = Answer(status="answered", answer="Na prezentace se hodí:",
                                recommendations=[
                                    Recommendation(tool_id=canva["id"], reason="Má jednodušší editor než Gamma"),
                                    Recommendation(tool_id=gamma["id"], reason="Vytvoří návrh z textu")])
        with patch("ai_tool_hub.chat.routing.ask", return_value=recommendation):
            app.chat_input[0].set_value("chci něco na prezentace").run()
        with patch("ai_tool_hub.chat.routing.ask", side_effect=AssertionError("no model call")):
            app.chat_input[0].set_value("tak Canva").run()
            app.chat_input[0].set_value("Chci licenci").run()
        self.assertIn("Na Canva má firma licenci.", self.texts(app)[-1])


class SentQuestionTest(InterfaceCase):
    def test_a_sent_question_is_answered_on_ke_zpracovani_and_shown_in_moje_dotazy(self):
        email = {**EMAIL, "accounts": {"manager1": "manager1@example.org", "applicant1": "applicant1@example.org"}}
        app = self.go(self.login("applicant1", email=email), "Chat")
        with patch("ai_tool_hub.notifications.smtplib.SMTP_SSL") as smtp:
            app.chat_input[0].set_value("Jak se jmenujete?").run()
            app.text_area[0].input("Chci vědět víc o katalogu.")
            button(app, "Odeslat dotaz").click().run()
            sent = smtp.return_value.__enter__.return_value.send_message
            mails = {call.args[0]["Subject"]: call.args[0]["To"] for call in sent.call_args_list}
            self.assertEqual(mails["AI Tool Hub · Nový dotaz k zodpovězení"], "manager1@example.org")
            self.assertEqual(mails["AI Tool Hub · Dotaz k odpovědi chatu"], "owner@example.org")

        other = self.login("manager2")
        self.assertIn("Ke zpracování", other.radio(key="navigation").options)  # nothing waiting for manager2
        self.go(other, "Ke zpracování")
        self.assertIn("Žádný dotaz nečeká na odpověď.", [item.value for item in other.caption])

        manager = self.login("manager1", email=email)
        self.assertIn("Ke zpracování (1)", manager.radio(key="navigation").options)
        self.assertIn("Čeká na vás: 1 dotaz", [item.value for item in manager.sidebar.info])
        self.go(manager, "Ke zpracování")
        self.assertIn("#### Čekající na odpověď · 1", [item.value for item in manager.markdown])
        self.assertIn("Chci vědět víc o katalogu.", [item.value for item in manager.text])
        button(manager, "Odeslat odpověď").click().run()
        self.assertTrue(manager.error)  # an empty answer is refused
        manager.text_area[0].input("Katalog doplňujeme každou noc.")
        with patch("ai_tool_hub.notifications.smtplib.SMTP_SSL") as smtp:
            button(manager, "Odeslat odpověď").click().run()
            mail = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
            self.assertEqual((mail["Subject"], mail["To"]), ("AI Tool Hub · Odpověď na váš dotaz",
                                                             "applicant1@example.org"))
        self.assertIn("#### Čekající na odpověď · 0", [item.value for item in manager.markdown])
        self.assertIn("Zodpovězené · 1", [item.label for item in manager.expander])

        app = self.login("applicant1")
        self.assertIn("Moje dotazy (1)", app.radio(key="navigation").options)
        self.assertIn("Nová odpověď na váš dotaz: 1", [item.value for item in app.sidebar.info])
        self.go(app, "Moje dotazy")
        first = app.expander[0]
        self.assertTrue(first.label.startswith("Nová odpověď · ") and first.proto.expanded)
        answer = next(item.value for item in app.success)
        self.assertTrue(answer.startswith("**Odpověď** (Manažer 1 · "))
        self.assertIn("Katalog doplňujeme každou noc.", answer)
        app.run()
        self.assertTrue(app.expander[0].label.startswith("Zodpovězeno · "))  # seen once shown
        self.assertIn("Moje dotazy", app.radio(key="navigation").options)


    def test_the_administrator_sends_no_question(self):
        """The administrator answers sent questions and has no "Moje dotazy" for an answer."""
        app = self.go(self.login("admin"), "Chat")
        app.chat_input[0].set_value("Jak se jmenujete?").run()
        self.assertIn("Jsem poradce AI Tool Hubu.", self.texts(app))
        self.assertFalse(app.text_area)
        self.assertNotIn("Moje dotazy", app.radio(key="navigation").options)


class LicenseRequestTest(InterfaceCase):
    def test_dialogue_summary_decision_and_notices(self):
        applicant = self.go(self.login("applicant1"), "Katalog")
        pick_category(applicant, "Programování")
        self.assertEqual(tool_names(applicant),
                         {"Claude Code", "Codex", "Cursor", "GitHub Copilot", "Devin Desktop",
                          "Replit Agent", "Lovable", "Bolt.new", "v0", "Tabnine"})
        claude_code = next(tool for tool in self.db.catalog() if tool["name"] == "Claude Code")
        open_details(applicant, claude_code)
        applicant.button(key="apply" + claude_code["id"]).click().run()
        self.assertEqual(applicant.subheader[0].value, "Žádost o licenci · Claude Code")
        self.assertFalse(applicant.selectbox)  # the manager is assigned automatically
        self.assertIn("Na jaké činnosti nástroj potřebujete?", self.texts(applicant))
        button(applicant, "Pokračovat").click().run()
        self.assertTrue(applicant.error)  # activities and frequency are required
        widget(applicant.text_area, "Na jaké činnosti nástroj potřebujete?").input("Prezentace výsledků")
        widget(applicant.radio, "Jak často plánujete nástroj používat?").set_value("Denně")
        widget(applicant.text_input, "Máte odhad, kolik času by vám nástroj mohl ušetřit?").input("2 hodiny týdně")
        button(applicant, "Pokračovat").click().run()
        summary = next(text for text in self.texts(applicant) if text.startswith("Nástroj: Claude Code"))
        self.assertIn("Činnosti: Prezentace výsledků\nFrekvence používání: Denně", summary)
        self.assertIn("Žádost posoudí Manažer 1.", [item.value for item in applicant.caption])
        button(applicant, "Upravit odpovědi").click().run()
        self.assertEqual(widget(applicant.text_area, "Na jaké činnosti nástroj potřebujete?").value,
                         "Prezentace výsledků")
        button(applicant, "Pokračovat").click().run()
        button(applicant, "Odeslat žádost").click().run()
        self.assertEqual(applicant.success[0].value, "Žádost byla odeslána ke schválení.")
        open_details(applicant, claude_code)
        self.assertIn(DUPLICATE_PENDING, [item.value for item in applicant.caption])

        manager = self.login("manager1")
        self.assertIn("Ke zpracování (1)", manager.radio(key="navigation").options)
        self.go(manager, "Ke zpracování")
        self.assertIn("Žadatel 1", manager.expander[0].label)
        self.assertIn("#### Čekající na schválení · 1", [item.value for item in manager.markdown])
        self.assertTrue(any("Odhad úspory času: 2 hodiny týdně" in text for text in self.texts(manager)))
        request_id = self.db.own_requests("applicant1")[0]["id"]
        manager.button(key=request_id + "Zamítnuto").click().run()
        self.assertTrue(manager.error)  # a rejection needs a reason
        manager.text_input(key="decision_note_" + request_id).input("Použijte týmový účet.")
        manager.button(key=request_id + "Zamítnuto").click().run()
        row = self.db.own_requests("applicant1")[0]
        self.assertEqual((row["status"], row["decided_by"], row["decision_note"]),
                         ("Zamítnuto", "manager1", "Použijte týmový účet."))

        applicant.run()
        self.assertIn("Moje licence (1)", applicant.radio(key="navigation").options)
        self.go(applicant, "Moje licence")
        self.assertIn("Nové rozhodnutí", applicant.expander[0].label)
        sections = [item.value for item in applicant.markdown if item.value.startswith("####")]
        self.assertEqual(sections, ["#### Čekající na schválení · 0", "#### Zamítnuté · 1"])
        self.assertIn("Komentář: Použijte týmový účet.", self.texts(applicant))
        self.go(applicant, "Katalog")
        self.assertIn("Moje licence", applicant.radio(key="navigation").options)


    def test_the_waiting_section_is_shown_without_requests(self):
        for account, page in (("applicant1", "Moje licence"), ("manager1", "Ke zpracování")):
            with self.subTest(account=account):
                app = self.go(self.login(account), page)
                self.assertIn("#### Čekající na schválení · 0", [item.value for item in app.markdown])
                self.assertIn("Žádná žádost nečeká na rozhodnutí.", [item.value for item in app.caption])


class OwnLicenseTest(InterfaceCase):
    def approve(self, applicant, tool_name):
        tool = next(tool for tool in self.db.catalog() if tool["name"] == tool_name)
        self.db.add_request(applicant, "r-" + tool_name, tool["id"], "Revize kódu", "Denně")
        self.db.decide("manager1", "r-" + tool_name, "Schváleno")
        return tool

    def test_chat_catalog_and_my_licences_know_an_approved_licence(self):
        codex = self.approve("applicant1", "Codex")
        cursor = next(tool for tool in self.db.catalog() if tool["name"] == "Cursor")
        self.db.add_request("applicant1", "r-cursor", cursor["id"], "Refaktoring", "Denně")
        app = self.go(self.login("applicant1"), "Chat")
        app.chat_input[0].set_value("prosím přístup ke codex").run()
        self.assertTrue(any("Licenci na Codex už máte přidělenou" in text for text in self.texts(app)))
        self.assertFalse([item for item in app.button if item.label == "Zažádat o licenci"])
        model = Answer(status="answered", answer="Na kód se hodí **Codex** nebo Cursor.")
        with patch("ai_tool_hub.chat.routing.ask", return_value=model):
            app.chat_input[0].set_value("Který nástroj je nejlepší na programování?").run()
        reply = self.texts(app)[-1]
        self.assertIn("Licenci na Codex už máte přidělenou.", reply)
        self.assertIn("Vaše žádost o licenci na Cursor čeká na schválení.", reply)

        self.go(app, "Katalog")
        pick_category(app, "Programování")
        open_details(app, codex)
        self.assertIn(ALREADY_LICENSED,
                      [item.value for item in app.caption])
        self.assertFalse([item for item in app.button if item.key == "apply" + codex["id"]])
        self.go(app, "Moje licence")
        self.assertEqual(app.header[0].value, "Moje licence")
        self.assertTrue(any(text.startswith("Codex · schváleno") for text in self.texts(app)))
        self.assertFalse(any(text.startswith("Cursor · schváleno") for text in self.texts(app)))
        self.assertEqual([item.value for item in app.subheader], ["Moje žádosti"])

    def test_personal_status_is_not_sent_to_the_model(self):
        self.approve("applicant1", "Codex")
        app = self.go(self.login("applicant1"), "Chat")
        app.chat_input[0].set_value("prosím přístup ke codex").run()  # personal status, without the model
        with patch("ai_tool_hub.chat.routing.ask", return_value=Answer(status="answered", answer="Codex píše kód.")):
            app.chat_input[0].set_value("Co umí Codex?").run()
        self.assertIn("už máte přidělenou", self.texts(app)[-1])
        with patch("ai_tool_hub.chat.routing.ask", return_value=Answer(status="answered", answer="Ano.")) as model:
            app.chat_input[0].set_value("A umí i testy?").run()
        history = model.call_args.args[2]
        self.assertEqual([m["content"] for m in history if m["role"] == "assistant"],
                         ["Žádost o licenci.", "Codex píše kód."])
        self.assertFalse([m for m in history if "přiděl" in m["content"] or "čeká" in m["content"]])

    def test_a_stale_request_button_and_form_respect_a_new_approval(self):
        app = self.go(self.login("applicant1"), "Chat")
        app.chat_input[0].set_value("prosím přístup ke claude code").run()
        self.assertTrue([item for item in app.button if item.label == "Zažádat o licenci"])
        [item for item in app.button if item.label == "Zažádat o licenci"][-1].click().run()
        self.assertEqual(app.subheader[0].value, "Žádost o licenci · Claude Code")
        self.approve("applicant1", "Claude Code")  # approved meanwhile, e.g. from another session
        app.run()
        self.assertIn("Licenci na tento nástroj už máte přidělenou.", app.info[0].value)
        self.assertFalse([item for item in app.subheader if item.value.startswith("Žádost o licenci")])
        self.go(app, "Chat")
        self.assertFalse([item for item in app.button if item.label == "Zažádat o licenci"])

    def test_other_applicants_and_unrelated_answers_get_no_note(self):
        self.approve("applicant1", "Codex")
        app = self.go(self.login("applicant2"), "Chat")
        with patch("ai_tool_hub.chat.routing.ask", return_value=Answer(status="answered", answer="Codex umí kód.")):
            app.chat_input[0].set_value("Co umí Codex?").run()
        self.assertEqual(self.texts(app)[-1], "Codex umí kód.")
        self.go(app, "Moje licence")
        self.assertIn("Zatím nemáte žádnou přidělenou licenci.", app.info[0].value)


class LicensedFirstTest(InterfaceCase):
    def test_badges_order_and_request_wording(self):
        codex = next(tool for tool in self.db.catalog() if tool["name"] == "Codex")
        self.db.add_request("applicant1", "r1", codex["id"], "Revize kódu", "Denně")
        self.db.decide("manager1", "r1", "Schváleno")
        app = self.go(self.login("applicant1"), "Katalog")
        pick_category(app, "Programování")
        labels = card_titles(app)
        self.assertEqual(labels[:4], ["**Codex** :blue-badge[Máte přístup]",
                                      "**Claude Code** :green-badge[Firemní licence]",
                                      "**Cursor** :green-badge[Firemní licence]",
                                      "**GitHub Copilot** :green-badge[Firemní licence]"])
        self.assertEqual(labels[4:], sorted(labels[4:]))  # the rest keeps alphabetical order
        self.assertFalse([label for label in labels[4:] if "badge" in label])
        tools = {tool["name"]: tool for tool in self.db.catalog()}
        for name, label, hint in (("Cursor", "Zažádat o licenci", "Firma licenci má, stačí přidělit přístup."),
                                  ("Tabnine", "Zažádat o nákup licence", "Licence se musí nejdřív zakoupit.")):
            open_details(app, tools[name])
            self.assertEqual(app.button(key="apply" + tools[name]["id"]).label, label)
            self.assertIn(hint, [item.value for item in app.caption])
        open_details(app, codex)
        self.assertNotIn("apply" + codex["id"], [item.key for item in app.button])

        open_details(app, tools["Tabnine"])
        app.button(key="apply" + tools["Tabnine"]["id"]).click().run()
        self.assertEqual(app.subheader[0].value, "Žádost o nákup licence · Tabnine")
        self.db.add_request("applicant1", "r2", tools["Tabnine"]["id"], "Doplňování kódu", "Denně")
        manager = self.go(self.login("manager1"), "Ke zpracování")
        self.assertTrue(manager.expander[0].label.startswith("Žádost o nákup licence: Tabnine · Žadatel 1"))

    def test_catalog_text_cannot_style_labels(self):
        tool = next(tool for tool in self.db.catalog() if tool["name"] == "Tabnine")
        name = "Tab [nine](https://example.invalid) :red[x]"
        escaped = r"Tab \[nine\]\(https\://example.invalid\) \:red\[x\]"
        self.db.save_tool("admin", {**tool, "name": name, "price": "**[levně](https://example.invalid)**",
                                    "description": "![img](https://example.invalid/x.png) <popis>"}, tool["id"])
        app = self.go(self.login("applicant1"), "Katalog")
        pick_category(app, "Programování")
        self.assertIn(f"**{escaped}**", card_titles(app))
        open_details(app, tool)
        details = next(item.proto.body for item in app.get("html") if 'class="tool-details-table"' in item.proto.body)
        self.assertIn("![img](https://example.invalid/x.png) &lt;popis&gt;", details)
        self.assertNotIn("<a ", details)  # no link: the website is text with a copy button
        self.assertEqual([item.value for item in app.code], ["https://www.tabnine.com"])
        self.assertTrue(any(">Oficiální web</div>" in item.proto.body for item in app.get("html")))
        app.button(key="apply" + tool["id"]).click().run()
        self.assertEqual(app.subheader[0].value, "Žádost o nákup licence · " + escaped)
        self.db.add_request("applicant1", "r1", tool["id"], "Doplňování kódu", "Denně")
        manager = self.go(self.login("manager1"), "Ke zpracování")
        self.assertIn(r"Cena: \*\*\[levně\]\(https\://example.invalid\)\*\*",
                      " ".join(item.value for item in manager.caption))


class ReviewRunsTest(InterfaceCase):
    def test_the_administrator_sees_nightly_review_runs_with_their_report(self):
        report = "Noční kontrola katalogu\n\nUpravené nástroje:\n- Gemini · popis: Nový popis.\n" \
                 "  Zdroje: https://gemini.google.com\nOdmítnuté návrhy:\n- Neexistuje · popis: nástroj není v katalogu"
        self.db.write("INSERT INTO activity (id, created_at, kind, account, answer, outcome) "
                      "VALUES ('run1', ?, 'catalog_review', 'catalog-review', ?, 'applied')", (now(), report))
        app = self.go(self.login("admin"), "Administrace")
        self.assertIn("Noční kontrola katalogu", [item.value for item in app.subheader])
        self.assertTrue(any(item.label.endswith("UTC · Uloženo · změn: 1") for item in app.expander))
        self.assertIn(report, [item.value for item in app.text])


class ConversationRowsTest(InterfaceCase):
    def test_a_conversation_is_one_row_with_the_message_next_to_its_answer(self):
        for question, outcome, route in (("Jak se jmenujete?", "answered", "small_talk"),
                                         ("Kolik stojí Gamma?", "missing", "model")):
            event = self.db.start_chat("applicant1", "c1", question)
            self.db.finish_chat(event, outcome, "Odpověď.", route)
        self.db.save_feedback("applicant1", event, "Potřebuju cenu.")
        other = self.db.start_chat("applicant2", "c2", "Co je Codex?")
        self.db.finish_chat(other, "answered", "Programovací agent.", "model")
        admin = self.login("admin")
        self.assertEqual({item.label: item.value for item in admin.metric}["Dotazy"], "3")  # questions, not rows
        self.assertIn("Zobrazit rozhovory (2)", [item.label for item in admin.expander])
        cells = [item.value for item in admin.markdown]
        self.assertEqual(cells.count("Žadatel 1"), 1)  # the conversation is one row
        self.assertLess(cells.index("**Jak se jmenujete?**"), cells.index("**Kolik stojí Gamma?**"))  # in order
        self.assertEqual([item.value for item in admin.warning], ["**Nepomohlo:** Potřebuju cenu\\."])


class AdministrationTest(InterfaceCase):
    def test_activity_gaps_and_catalog_editor(self):
        catalog_ids = {tool["name"]: tool["id"] for tool in self.db.catalog()}
        event = self.db.start_chat("applicant1", "c1", "Kolik stojí Codex?")
        self.db.finish_chat(event, "missing", "Katalog cenu Codexu neuvádí.", "model")
        for name in ("Codex", "Gamma"):
            gap = {"tool_id": catalog_ids[name], "missing_fields": ["price"], "attributes": {"price": "do 20 USD"}}
            self.db.log_gaps(f"Kolik stojí {name}?", "missing", [gap], event if name == "Codex" else None)
            self.db.log_gaps("Jaký nástroj vybrat?", "unclear", [gap])
        self.db.add_request("applicant2", "r1", catalog_ids["Codex"], "Správa projektu", "Několikrát týdně")
        admin = self.login("admin")
        self.assertEqual([item.value for item in admin.subheader],
                         ["Žádosti", "Dotazy v chatu", "Nezodpovězené dotazy", "Noční kontrola katalogu"])
        self.assertFalse([item for item in admin.selectbox if item.label == "Typ události"])
        metrics = {item.label: item.value for item in admin.metric}
        self.assertEqual({key: metrics[key] for key in ("Žádosti", "Čeká", "Dotazy", "Nepomohlo", "Otevřené",
                                                        "Údaj chybí", "Nejasný záměr")},
                         {"Žádosti": "1", "Čeká": "1", "Dotazy": "1", "Nepomohlo": "0", "Otevřené": "4",
                          "Údaj chybí": "2", "Nejasný záměr": "2"})
        folded = {item.label: item.proto.expanded for item in admin.expander if item.label.startswith("Zobrazit")}
        self.assertEqual(folded, {"Zobrazit žádosti (1)": False, "Zobrazit rozhovory (1)": False,
                                  "Zobrazit dotazy (4)": False})
        cells = [item.value for item in admin.markdown]
        for header in ("**Vytvořeno (UTC)**", "**Účet**", "**Rozhovor**",
                       "**Nástroj**", "**Žadatel**", "**Rozhodnutí**", "**Komentář**"):
            self.assertIn(header, cells)  # every list in the same column format
        for left_out in ("**Volání modelu**", "**Typ události**", "**ID události**", "**Doručení upozornění**",
                         "**Zdůvodnění**"):
            self.assertNotIn(left_out, cells)
        self.assertTrue(any(item.value.endswith(" · Údaj chybí · Jazykový model") for item in admin.caption))
        self.assertFalse(admin.segmented_control)  # no filters, one list by time
        self.assertFalse([item for item in admin.selectbox if item.label == "Nástroj"])
        groups = [item for item in admin.expander if item.label.startswith(("Cena", "Ostatní"))]
        self.assertFalse(groups)
        self.assertNotIn("Skupina vyřízena", [item.label for item in admin.button])
        self.assertEqual(len(resolve_buttons(admin)), 4)  # Codex, Gamma and "Jaký nástroj vybrat?" twice

        # The chatbot's answer, the reason, the missing field and the facts in the row.
        cells = [item.value for item in admin.markdown]
        self.assertIn("Katalog cenu Codexu neuvádí\\.", cells)  # shown as written, Markdown escaped
        self.assertIn("Údaj v katalogu chybí", cells)
        self.assertIn("Cena", cells)
        self.assertIn("cena: do 20 USD", cells)  # the facts from the question, not their JSON
        codex_gap = self.db.rows("SELECT id FROM gaps WHERE question = 'Kolik stojí Codex?'")[0]["id"]
        admin.button(key="resolve_gap_" + codex_gap).click().run()
        self.assertEqual({row["question"] for row in self.db.open_gaps()},
                         {"Kolik stojí Gamma?", "Jaký nástroj vybrat?"})

        # A question about several fields or tools is one row: it is listed once and resolved at once.
        event = self.db.start_chat("applicant2", "c2", "Má Gamma API a kolik stojí?")
        self.db.finish_chat(event, "missing", "Katalog to u Gammy neuvádí.", "model")
        self.db.log_gaps("Má Gamma API a kolik stojí?", "missing",
                         [{"tool_id": catalog_ids["Gamma"], "missing_fields": ["description", "price"]}], event)
        admin.run()
        self.assertEqual(len(resolve_buttons(admin)), 4)  # one more row, not one per missing field
        self.assertIn("Popis, Cena", [item.value for item in admin.markdown])  # in catalog order
        resolve_buttons(admin)[0].click().run()  # the newest question first
        self.assertNotIn("Má Gamma API a kolik stojí?", {row["question"] for row in self.db.open_gaps()})
        self.assertEqual(len(resolve_buttons(admin)), 3)

        # A gap without a tool, or for a tool the question does not name, shows no missing field, also
        # next to a gap for the named tool.
        for with_named in (False, True):
            with self.subTest(with_named=with_named):
                event = self.db.start_chat("applicant2", f"c-{with_named}", "Jak se Gamma hodí na školení?")
                self.db.finish_chat(event, "missing", "Katalog to neuvádí.", "model")
                items = [{"missing_fields": ["price"]}, {"tool_id": catalog_ids["Codex"], "missing_fields": ["limits"]}]
                if with_named:
                    items.append({"tool_id": catalog_ids["Gamma"], "missing_fields": ["tips"]})
                self.db.log_gaps("Jak se Gamma hodí na školení?", "missing", items, event)
                row = next(row for row in gap_questions(self.db.open_gaps(), self.db.catalog())
                           if row["question"] == "Jak se Gamma hodí na školení?")
                self.assertEqual((row["tool"], row["field"]), ("Gamma", "Tipy") if with_named else ("Neurčeno", ""))
                self.db.resolve_gaps(row["ids"])

        self.go(admin, "Ke zpracování")
        admin.button(key="r1Schváleno").click().run()
        self.assertEqual(self.db.managed_requests("admin")[0]["decided_by"], "admin")
        self.go(admin, "Katalog")
        self.assertNotIn("Zažádat o licenci", [item.label for item in admin.button])


class CatalogViewTest(InterfaceCase):
    def test_price_is_for_managers_and_empty_fields_are_hidden(self):
        codex = next(tool for tool in self.db.catalog() if tool["name"] == "Codex")
        self.db.save_tool("admin", {**codex, "price": "20 USD za uživatele měsíčně", "tips": ""}, codex["id"])
        for account, sees_price in (("applicant1", False), ("manager1", True)):
            with self.subTest(account=account):
                app = self.go(self.login(account), "Katalog")
                widget(app.text_input, "Vyhledat v katalogu").input("Codex").run()
                open_details(app, codex)
                details = next(item.proto.body for item in app.get("html")
                               if 'class="tool-details-table"' in item.proto.body)
                self.assertEqual(">Cena</th>" in details, sees_price)
                self.assertIn(">Omezení</th>", details)
                self.assertNotIn(">Tipy</th>", details)
                self.assertIn(">Kategorie</th><td>AI asistenti | Programování</td>", details)
                self.assertNotIn(">Další kategorie</th>", details)

    def test_filter_for_tools_with_a_company_licence(self):
        app = self.go(self.login("applicant1"), "Katalog")
        pick_category(app, "Programování")
        widget(app.checkbox, "Jen nástroje s firemní licencí").check().run()
        self.assertEqual(tool_names(app), {"Claude Code", "Codex", "Cursor", "GitHub Copilot"})
        pick_category(app, "Programování")  # a second click shows all categories again
        licensed = {tool["name"] for tool in self.db.catalog() if tool["company_license"] == "Ano"}
        self.assertEqual(tool_names(app), licensed)
        widget(app.checkbox, "Jen nástroje s firemní licencí").uncheck().run()
        self.assertEqual(len(card_titles(app)), len(self.db.catalog()))  # "Vše", selected again
        self.assertEqual(next(item for item in app.button if item.key == "category_tile_all").proto.type, "primary")
        self.assertIn("**Programování**  \n10 nástrojů", [item.label for item in app.button])
        self.assertIn("**AI asistenti**  \n14 nástrojů", [item.label for item in app.button])  # with further ones
        self.assertIn("**Vše**  \n75 nástrojů", [item.label for item in app.button])
        self.assertEqual(next(item for item in app.button if item.key == "category_tile_0").icon,
                         ":material/smart_toy:")
        pick_category(app, "AI asistenti")
        self.assertTrue({"Claude", "Codex", "Cursor", "Perplexity"} <= tool_names(app))

    def test_approvers_see_licence_facts_next_to_the_request(self):
        codex = next(tool for tool in self.db.catalog() if tool["name"] == "Codex")
        self.db.save_tool("admin", {**codex, "price": "20 USD", "company_license": "Ano"}, codex["id"])
        self.db.add_request("applicant1", "r1", codex["id"], "Revize kódu", "Denně")
        manager = self.go(self.login("manager1"), "Ke zpracování")
        self.assertIn("Licenční model: Placený tarif · Firemní licence: Ano · Cena: 20 USD",
                      [item.value for item in manager.caption])
        applicant = self.go(self.login("applicant1"), "Moje licence")
        self.assertFalse(any("Cena:" in item.value for item in applicant.caption))


class CatalogEditingTest(InterfaceCase):
    def test_editors_add_and_edit_tools_in_the_catalog(self):
        def field(app, kind, label, form):
            return next(item for item in getattr(app, kind) if item.label == label and item.form_id.endswith(form))

        manager = self.go(self.login("manager1"), "Katalog")
        self.assertEqual(manager.expander[0].label, "Přidat nástroj")
        license_field = field(manager, "selectbox", "Firemní licence", "new")
        self.assertEqual(set(license_field.options), {"Ano", "Ne"})
        self.assertEqual(license_field.value, "Ne")
        field(manager, "text_input", "Název", "new").input("Testovací nástroj")
        field(manager, "button", "Uložit", "new").click().run()
        added = next(tool for tool in self.db.catalog() if tool["name"] == "Testovací nástroj")
        add_form = manager.session_state["catalog_add_form"]
        self.assertEqual(field(manager, "text_input", "Název", add_form).value, "")  # a fresh form

        widget(manager.text_input, "Vyhledat v katalogu").input("Testovací nástroj").run()
        open_details(manager, added)
        manager.button(key="edit" + added["id"]).click().run()  # the form replaces the details in the dialog
        self.assertEqual(field(manager, "text_input", "Název", added["id"]).value, "Testovací nástroj")
        field(manager, "text_input", "Název", added["id"]).input("Upravený nástroj")
        field(manager, "button", "Zrušit úpravy", added["id"]).click().run()
        self.assertEqual(next(t for t in self.db.catalog() if t["id"] == added["id"])["name"], "Testovací nástroj")
        self.assertNotIn("Zrušit úpravy", [item.label for item in manager.button])  # the dialog is closed

        open_details(manager, added)
        manager.button(key="edit" + added["id"]).click().run()
        # A failed save shows its reason in the form and keeps the values for the correction.
        for name, message in (("", "Vyplňte název."), ("Codex", DUPLICATE_TOOL_NAME)):
            field(manager, "text_input", "Název", added["id"]).input(name)
            field(manager, "text_area", "Omezení", added["id"]).input("Jen krátká videa.")
            field(manager, "button", "Uložit", added["id"]).click().run()
            self.assertEqual([item.value for item in manager.error], [message])
            self.assertEqual(field(manager, "text_area", "Omezení", added["id"]).value, "Jen krátká videa.")
        field(manager, "text_input", "Název", added["id"]).input("Upravený nástroj")
        field(manager, "selectbox", "Firemní licence", added["id"]).set_value("Ano")
        self.assertEqual(field(manager, "selectbox", "Kategorie", added["id"]).options, list(CATEGORIES))
        field(manager, "selectbox", "Kategorie", added["id"]).set_value("Video")
        field(manager, "text_area", "Omezení", added["id"]).input("Jen krátká videa.")
        field(manager, "multiselect", "Další kategorie", added["id"]).set_value(["Prezentace", "AI asistenti"])
        field(manager, "button", "Uložit", added["id"]).click().run()
        saved = next(t for t in self.db.catalog() if t["id"] == added["id"])
        self.assertEqual((saved["name"], saved["company_license"], saved["category"], saved["limits"],
                          saved["other_categories"]),
                         ("Upravený nástroj", "Ano", "Video", "Jen krátká videa.", "AI asistenti; Prezentace"))
        self.assertNotIn("Zrušit úpravy", [item.label for item in manager.button])

    def test_applicants_cannot_edit(self):
        applicant = self.go(self.login("applicant1"), "Katalog")
        self.assertNotIn("Přidat nástroj", [item.label for item in applicant.expander])
        self.assertNotIn("Upravit", [item.label for item in applicant.button])


if __name__ == "__main__":
    unittest.main()
