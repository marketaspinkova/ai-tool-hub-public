"""Fixed answers, masking and the model call, without a database."""
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ai_tool_hub.chat.answer_text import NO_ANSWER, RECOMMENDATION_FALLBACK
from ai_tool_hub.chat.assistant import Answer, ModelLimitReached, ask
from ai_tool_hub.chat.catalog_context import PARTIAL_INDEX_NOTE
from ai_tool_hub.data_files import read_json, read_tsv
from ai_tool_hub.constants import LICENSE_AVAILABLE, LICENSE_UNAVAILABLE, UNVERIFIED
from ai_tool_hub.chat.model_client import BUSY, DAILY_LIMIT, WAITING_IN_QUEUE
from ai_tool_hub.privacy import redact
from ai_tool_hub.chat.routing import clarification, continued_question, respond
from ai_tool_hub.language.text_matching import (ambiguous_mentions, ambiguous_names, lemma_text, lemmas, named_tools, normalize,
                                       tool_aliases)

CATALOG = [dict(id="uuid-codex", name="Codex", category="Programování", description="Kód.", pricing="Placený tarif",
                company_license=LICENSE_AVAILABLE, price="", tips="", limits=""),
           dict(id="uuid-claude-code", name="Claude Code", category="Programování", description="Repozitář.",
                pricing=UNVERIFIED, company_license=LICENSE_UNAVAILABLE, price="", tips="", limits=""),
           dict(id="uuid-claude", name="Claude", category="Text", description="Asistent.", pricing="Freemium",
                company_license=LICENSE_UNAVAILABLE, price="", tips="", limits="")]
MODEL_CONFIG = {"MODEL_API_KEY": "test", "MODEL_ID": "demo", "MODEL_BASE_URL": "https://example.invalid"}


def model_reply(**reply):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}]}).encode())


class TextMatchingTest(unittest.TestCase):
    def test_normalize_and_named_tools(self):
        self.assertEqual(normalize("  Máme   FIREMNÍ licenci na Codex?! "), "mame firemni licenci na codex")
        self.assertEqual([t["name"] for t in named_tools("Co dělá Claude Code?", CATALOG)], ["Claude Code"])
        self.assertEqual({t["name"] for t in named_tools("Claude a Claude Code", CATALOG)}, {"Claude", "Claude Code"})
        self.assertEqual(named_tools("Codexový tip", CATALOG), [])


    def test_czech_case_endings_of_tool_names(self):
        tools = [{"id": name, "name": name} for name in
                 ("Cursor", "Codex", "Claude", "Claude Code", "Canva", "Ollama", "Grok", "Make", "Pika", "v0")]
        for question, expected in [
            ("Jaký je rozdíl mezi Cursorem a Codexem?", {"Cursor", "Codex"}),
            ("Máme licenci na Codexu?", {"Codex"}),
            ("Pracuji s Claudem", {"Claude"}),
            ("Co dělá Claude Code?", {"Claude Code"}),
            ("Je lepší Canvou, nebo Ollamou?", {"Canva", "Ollama"}),
            ("Grokovi nevěřím", {"Grok"}),
            ("Koláč s mákem", set()),
            ("Pik je barva karet", set()),
            ("Návrh ve v0", {"v0"}),
        ]:
            with self.subTest(question=question):
                self.assertEqual({tool["name"] for tool in named_tools(question, tools)}, expected)

    def test_czech_forms_and_inflected_brand_names(self):
        self.assertEqual(lemma_text("prezentacemi"), lemma_text("prezentace"))
        tools = [{"id": "gamma", "name": "Gamma"}]
        for question in ("Co víš o Gammě?", "Jak využiju Gammu?", "Umíš pracovat s Gammou?"):
            with self.subTest(question=question):
                self.assertEqual(named_tools(question, tools), tools)


class SynonymFilesTest(unittest.TestCase):
    def test_tool_synonyms_name_catalog_tools(self):
        catalog_names = {normalize(tool["name"]) for tool in read_json("catalog/catalog_seed.json")}
        for name, aliases in read_tsv("vocabulary/tool_synonyms.tsv"):
            with self.subTest(tool=name):
                self.assertIn(normalize(name), catalog_names, "not a catalog name")
                self.assertTrue(aliases, "a line needs at least one other name")
                keys = [normalize(alias) for alias in aliases]
                self.assertEqual(len(keys), len(set(keys)), "a name is repeated on the line")
                for alias in aliases:
                    self.assertNotIn(normalize(alias), catalog_names - {normalize(name)},
                                     f"{alias} is another tool's catalog name")

    def test_each_keyword_form_belongs_to_one_keyword(self):
        seen = {}
        for keyword, forms in read_tsv("vocabulary/keyword_synonyms.tsv"):
            self.assertTrue(forms, f"{keyword} needs at least one other form")
            for form in (keyword, *forms):
                self.assertNotIn(" ", form.strip(), f"{form}: keyword entries are single words")
                self.assertEqual(seen.setdefault(normalize(form), keyword), keyword, f"{form} is in two lines")

    def test_a_name_on_several_lines_is_ambiguous_in_line_order(self):
        self.assertEqual(ambiguous_names()["copilot"],
                         ("Microsoft 365 Copilot", "GitHub Copilot", "Microsoft Copilot Studio"))
        self.assertNotIn("copilot", {alias.casefold() for aliases in tool_aliases().values() for alias in aliases})

    def test_ambiguous_mentions(self):
        tools = [{"id": "m365", "name": "Microsoft 365 Copilot"}, {"id": "gh", "name": "GitHub Copilot"},
                 {"id": "studio", "name": "Microsoft Copilot Studio"}]
        for question, ambiguous in [("Máme licenci na Copilot?", True), ("Prosím o přístup ke Copilotu", True),
                                    ("Máme GitHub Copilot?", False), ("Copilot Studio pro agenty", False),
                                    ("Shrnutí v M365 Copilot", False), ("Kopie souboru", False)]:
            with self.subTest(question=question):
                mentions = ambiguous_mentions(question, tools)
                self.assertEqual(bool(mentions), ambiguous)
                if ambiguous:
                    self.assertEqual([tool["id"] for tool in mentions[0][1]], ["m365", "gh", "studio"])

    def test_keyword_file_lists_only_what_the_dictionary_misses(self):
        from simplemma import lemmatize

        def lemma(word):
            return normalize(lemmatize(word.casefold(), lang="cs"))

        for keyword, forms in read_tsv("vocabulary/keyword_synonyms.tsv"):
            covered = {lemma(keyword), normalize(keyword)}
            for form in forms:
                with self.subTest(form=form):
                    self.assertNotIn(lemma(form), covered, "the Czech dictionary already covers this form")
                covered |= {lemma(form), normalize(form)}

    def test_synonyms_are_used_for_matching(self):
        tools = [{"id": "studio", "name": "Microsoft Copilot Studio"}, {"id": "gh", "name": "GitHub Copilot"},
                 {"id": "m365", "name": "Microsoft 365 Copilot"}]
        self.assertEqual(named_tools("Máme licenci na Copilot Studio?", tools), tools[:1])
        self.assertEqual(named_tools("Co umí Copilot CLI?", tools), tools[1:2])
        self.assertEqual(named_tools("Co umí Copilot?", tools), [])  # ambiguous on purpose
        self.assertEqual(lemma_text("slidy na poradu"), lemma_text("prezentace na schůzka"))
        # Inflected forms come from the dictionary, without listing them in the file.
        for form, keyword in [("obrázků", "obrázek"), ("obrázcích", "fotka"), ("videí", "klip"),
                              ("kódu", "programování"), ("porady", "schůzka"), ("prezentací", "slidy")]:
            self.assertEqual(lemma_text(form), lemma_text(keyword), form)

    def test_comments_blank_lines_and_spacing_are_ignored(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "synonyms.tsv"
            path.write_text("# comment\n\nVideo\t klip \t\tklipy\n", encoding="utf-8")
            self.assertEqual(read_tsv(path), [("Video", ["klip", "klipy"])])


class PrivacyTest(unittest.TestCase):
    def test_masks_contacts_identifiers_and_secrets(self):
        masked = redact("mail a@b.com, klíč gsk_123, tel. +420 777 123 456, RČ 855101/1234, "
                        "účet 19-2000145399/0800, IBAN CZ65 0800 0000 1920 0014 5399, karta 4111 1111 1111 1111")
        for secret in ("a@b.com", "gsk_123", "777", "855101", "2000145399", "CZ65", "4111"):
            self.assertNotIn(secret, masked)

    def test_keeps_ordinary_numbers(self):
        kept = "Ušetří 2 hodiny týdně, 1000 Kč, od 11/2026, verze 3.5, 26. 11. 2026"
        self.assertEqual(redact(kept), kept)


class RoutingTest(unittest.TestCase):
    def test_answers_without_the_model(self):
        with patch("ai_tool_hub.chat.routing.ask") as model:
            self.assertEqual(respond({}, CATALOG, [], "Dobrý den!")[1], "small_talk")
            answer, route = respond({}, CATALOG, [], "MAME PODNIKOVOU LICENCI NA CODEX?")
            self.assertEqual((route, answer.answer), ("company_license", "Firemní licence pro Codex je evidována."))
            answer, _ = respond({}, [{**CATALOG[0], "company_license": LICENSE_UNAVAILABLE}], [],
                                "Máme firemní licenci na Codex?")
            self.assertEqual(answer.answer, "Firemní licence pro Codex není evidována.")
            answer, _ = respond({}, CATALOG, [], "Máme firemní licenci na Claude Code?")
            self.assertEqual((answer.status, answer.answer),
                             ("answered", "Firemní licence pro Claude Code není evidována."))
            for question, tool_id in (("Prosím o licenci na Codex", "uuid-codex"), ("Chci přístup", None)):
                answer, route = respond({}, CATALOG, [], question)
                self.assertEqual((route, answer.requested_tool_id), ("license_request", tool_id))
            model.assert_not_called()

    def test_example_questions_fit_other_forms_synonyms_and_text_without_diacritics(self):
        cases = [("Chci Codex", "license_request", "uuid-codex"),
                 ("Potřebuju přístup ke Codexu", "license_request", "uuid-codex"),
                 ("Chtěla bych licenci", "license_request", None),
                 ("chci pristup k codexu", "license_request", "uuid-codex"),
                 ("Prosím přístup ke Claude Code", "license_request", "uuid-claude-code"),
                 ("Máme Codex?", "company_license", None),
                 ("mame firemni licenci na codex", "company_license", None),
                 ("Má Claudem firemní licenci?", "company_license", None)]
        with patch("ai_tool_hub.chat.routing.ask") as model:
            for question, route, tool_id in cases:
                with self.subTest(question):
                    answer, actual = respond({}, CATALOG, [], question)
                    self.assertEqual(actual, route)
                    if route == "license_request":
                        self.assertEqual(answer.requested_tool_id, tool_id)
            model.assert_not_called()
        answer, _ = respond({}, CATALOG, [], "Má Claudem firemní licenci?")
        self.assertEqual(answer.answer, "Firemní licence pro Claude není evidována.")

    def test_model_names_mean_the_provider_assistant(self):
        answer, route = respond({}, CATALOG, [], "Máme Opus?")
        self.assertEqual((route, answer.answer), ("company_license", "Firemní licence pro Claude není evidována. "
                                                  "Zda licence zahrnuje model Opus, katalog neeviduje."))
        answer, _ = respond({}, CATALOG, [], "Máme Claude?")  # the product itself needs no note
        self.assertEqual(answer.answer, "Firemní licence pro Claude není evidována.")
        catalog = [*CATALOG, {**CATALOG[2], "id": "uuid-deepseek", "name": "DeepSeek"}]
        self.assertEqual([tool["name"] for tool in named_tools("Umí DeepSeek-V4.1 a Opusem psát kód?", catalog)],
                         ["Claude", "DeepSeek"])
        self.assertEqual(named_tools("Napiš haiku o jaru", catalog), [])

    def test_a_choice_continues_the_question_that_asked_for_it(self):
        catalog = [{**CATALOG[0], "id": "m365", "name": "Microsoft 365 Copilot"},
                   {**CATALOG[0], "id": "github", "name": "GitHub Copilot"},
                   {**CATALOG[0], "id": "studio", "name": "Microsoft Copilot Studio"}]
        choice = clarification("Co umí Copilotu?", Answer(status="clarify", answer="Který?"), catalog)
        self.assertEqual(choice["tool_ids"], ["m365", "github", "studio"])
        self.assertIsNone(clarification("Co umí Copilot?", Answer(status="answered", answer="x"), catalog))
        for reply, expected in (("GitHub", "Co umí GitHub Copilot?"), ("Studio", "Co umí Microsoft Copilot Studio?"),
                                ("Microsoft", "Microsoft"), ("A co umí Gamma?", "A co umí Gamma?")):
            with self.subTest(reply):
                self.assertEqual(continued_question(reply, choice, catalog), expected)
        self.assertEqual(continued_question("GitHub", None, catalog), "GitHub")

    def test_follow_ups_keep_the_tool_of_the_conversation(self):
        recommended = [{"tool_id": "uuid-codex", "reason": "Píše kód"},
                       {"tool_id": "uuid-claude", "reason": "Píše texty"}]
        with patch("ai_tool_hub.chat.routing.ask", side_effect=AssertionError("no model call")):
            for question in ("tak codex", "A co Codex?", "Codex"):
                with self.subTest(question):
                    answer, route = respond({}, CATALOG, [], question, recommended=recommended)
                    self.assertEqual((route, answer.answer, answer.requested_tool_id),
                                     ("recommended_tool", "Codex: Píše kód.", "uuid-codex"))
            history = [{"role": "user", "content": "chci něco na kód"},
                       {"role": "assistant", "content": "Hodí se Codex a Claude Code."},
                       {"role": "user", "content": "tak codex"},
                       {"role": "assistant", "content": "Codex: Píše kód."}]
            answer, _ = respond({}, CATALOG, history, "Chci licenci")
            self.assertEqual(answer.requested_tool_id, "uuid-codex")
            answer, _ = respond({}, CATALOG, history[:2], "Chci licenci")  # the last message names two tools
            self.assertIsNone(answer.requested_tool_id)
            # The answer to a pick may name other tools; its tool_id keeps the chosen one.
            picked = [*history[:2], {"role": "user", "content": "tak codex"},
                      {"role": "assistant", "content": "Codex: Píše kód lépe než Claude.",
                       "tool_id": "uuid-codex"}]
            self.assertEqual(respond({}, CATALOG, picked, "Chci licenci")[0].requested_tool_id, "uuid-codex")
        with patch("ai_tool_hub.chat.routing.ask", return_value=Answer(status="answered", answer="x")):
            # A new question about a recommended tool, a refusal, or a tool that was not recommended.
            for question in ("Jak se v Codexu píšou testy?", "Kolik stojí Codex?", "Nechci Codex",
                             "tak claude code"):
                with self.subTest(question):
                    self.assertEqual(respond({}, CATALOG, [], question, recommended=recommended)[1], "model")

    def test_a_slot_without_a_known_tool_and_other_persons_reach_the_model(self):
        with patch("ai_tool_hub.chat.routing.ask", return_value=Answer(status="answered", answer="x")):
            for question in ("Chci licenci na Neznámý", "Máme Neznámý?", "Jak se jmenuje?", "Chci napsat článek"):
                with self.subTest(question):
                    self.assertEqual(respond({}, CATALOG, [], question)[1], "model")

    def test_other_questions_reach_the_model_with_history(self):
        history = [{"role": "user", "content": "Máme licenci na Codex?"}]
        with patch("ai_tool_hub.chat.routing.ask", return_value=Answer(status="answered", answer="OK")) as model:
            self.assertEqual(respond({}, CATALOG, history, "A co Claude?")[1], "model")
            model.assert_called_once_with({}, CATALOG, history, "A co Claude?", None)

    def test_daily_limit_is_checked_only_before_a_model_call(self):
        def blocked():
            raise ModelLimitReached

        with patch("ai_tool_hub.chat.routing.ask") as model:
            with self.assertRaises(ModelLimitReached):
                respond({}, CATALOG, [], "Který nástroj je nejlepší na prezentace?", before_model=blocked)
            respond({}, CATALOG, [], "Máme firemní licenci na Codex?", before_model=blocked)
            model.assert_not_called()


class ModelCallTest(unittest.TestCase):
    def test_groq_gpt_oss_uses_a_closed_schema_for_recommendations(self):
        config = {**MODEL_CONFIG, "MODEL_BASE_URL": "https://api.groq.com/openai/v1"}
        catalog = [{key: value for key, value in tool.items() if key != "price"} for tool in CATALOG]
        for model in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
            with self.subTest(model=model), patch("ai_tool_hub.chat.model_client.urlopen") as call:
                call.return_value = model_reply(status="answered", answer="Pro prezentace doporučuji Canvu.",
                                                requested_tool_id=None, gaps=[])
                answer = ask({**config, "MODEL_ID": model}, catalog, [],
                             "Který nástroj je nejlepší na generování prezentací?")
                body = json.loads(call.call_args.args[0].data)
                response_format = body["response_format"]
                self.assertEqual(response_format["type"], "json_schema")
                self.assertIs(response_format["json_schema"]["strict"], True)
                schema = response_format["json_schema"]["schema"]
                gap = schema["$defs"]["Gap"]
                attributes = gap["properties"]["attributes"]
                for obj in (schema, gap, attributes, schema["$defs"]["Recommendation"]):
                    self.assertIs(obj["additionalProperties"], False)
                    self.assertEqual(set(obj["required"]), set(obj["properties"]))
                    self.assertTrue(all("default" not in prop for prop in obj["properties"].values()))
                fields = json.loads(body["messages"][1]["content"])["gap_fields"]
                self.assertEqual(list(attributes["properties"]), fields)
                self.assertEqual(attributes["properties"]["name"]["anyOf"],
                                 [{"type": "string"}, {"type": "null"}])
                self.assertNotIn("price", attributes["properties"])
                self.assertEqual(gap["properties"]["missing_fields"]["items"], {"type": "string", "enum": fields})
                self.assertEqual((answer.status, answer.answer), ("clarify", RECOMMENDATION_FALLBACK))

    def test_other_provider_model_combinations_keep_json_object_mode(self):
        for url, model in (("https://openrouter.ai/api/v1", "openai/gpt-oss-120b"),
                           ("https://api.groq.com/openai/v1", "another-model")):
            with self.subTest(url=url, model=model), patch("ai_tool_hub.chat.model_client.urlopen") as call:
                call.return_value = model_reply(status="answered", answer="OK")
                ask({**MODEL_CONFIG, "MODEL_BASE_URL": url, "MODEL_ID": model}, CATALOG, [], "Co umí Codex?")
                body = json.loads(call.call_args.args[0].data)
                self.assertEqual(body["response_format"], {"type": "json_object"})
                self.assertIn("Return only JSON matching this schema:", body["messages"][0]["content"])

    def test_compact_catalog_and_short_ids(self):
        reply = model_reply(status="missing", answer="Cena není uvedena.", requested_tool_id="1",
                            gaps=[{"tool_id": "2", "missing_fields": ["price", "invented"]}, {"tool_id": "99"}])
        with patch("ai_tool_hub.chat.model_client.urlopen", return_value=reply) as call:
            result = ask(MODEL_CONFIG, CATALOG, [], "Kolik stojí Claude Code?")
        sent = json.loads(json.loads(call.call_args.args[0].data)["messages"][1]["content"])["catalog"]
        rows = [dict(zip(sent["columns"], row)) for row in sent["rows"]]
        self.assertEqual([row["id"] for row in rows], ["1", "2", "3"])
        self.assertEqual((rows[0]["company_license"], rows[1]["company_license"]), (LICENSE_AVAILABLE, LICENSE_UNAVAILABLE))
        self.assertEqual(result.requested_tool_id, "uuid-codex")
        self.assertEqual([gap.tool_id for gap in result.gaps], ["uuid-claude-code", None])
        self.assertEqual(result.gaps[0].missing_fields, ["price"])

    def test_the_model_gets_only_the_fields_it_is_given(self):
        catalog = [{key: value for key, value in tool.items() if key != "price"} for tool in CATALOG]
        reply = model_reply(status="missing", answer="Cenu neznám.", gaps=[{"tool_id": "1", "missing_fields": ["price"]}])
        with patch("ai_tool_hub.chat.model_client.urlopen", return_value=reply) as call:
            result = ask(MODEL_CONFIG, catalog, [], "Kolik stojí Codex?")
        sent = json.loads(json.loads(call.call_args.args[0].data)["messages"][1]["content"])
        self.assertNotIn("price", sent["catalog"]["columns"])
        self.assertNotIn("price", sent["gap_fields"])
        self.assertEqual(result.gaps[0].missing_fields, [])

    def test_large_catalog_sends_relevant_rows_within_budget(self):
        filler = [{**CATALOG[0], "id": f"filler-{i}", "name": f"Tool {i}",
                   "category": "Programování", "description": "Dlouhý popis. " * 300}
                  for i in range(75)]
        gamma = {**CATALOG[0], "id": "gamma", "name": "Gamma", "category": "Prezentace",
                 "description": "Tvorba prezentací."}
        for question, history in [
            ("Který nástroj pomůže s prezentacemi?", []),
            ("Co víš o Gammě?", []),
            ("Co se hodí na presentace?", []),
            ("A jaké má omezení?", [{"role": "user", "content": "Co umí Gamma?"}]),
        ]:
            with self.subTest(question=question), patch("ai_tool_hub.chat.model_client.urlopen") as call:
                call.return_value = model_reply(status="answered", answer="Gamma", requested_tool_id="76")
                result = ask(MODEL_CONFIG, [*filler, gamma], history, question)
                data = json.loads(json.loads(call.call_args.args[0].data)["messages"][1]["content"])
                rows = data["catalog"]["rows"]
                self.assertEqual([row[1] for row in rows], ["Gamma"])
                self.assertLessEqual(len(json.dumps(rows, ensure_ascii=False)), 7500)
                self.assertEqual(result.requested_tool_id, "gamma")

    def large_catalog(self, filler_text="Dlouhý popis. "):
        filler = [{**CATALOG[0], "id": f"filler-{i}", "name": f"Tool {i}", "category": "Programování",
                   "description": filler_text * 300, "company_license": LICENSE_UNAVAILABLE}
                  for i in range(75)]
        licensed = {**CATALOG[0], "id": "licensed", "name": "Licencovaný", "category": "Text",
                    "description": "Asistent.", "company_license": LICENSE_AVAILABLE}
        gamma = {**CATALOG[0], "id": "gamma", "name": "Gamma", "category": "Prezentace",
                 "description": "Tvorba prezentací.", "company_license": LICENSE_UNAVAILABLE}
        return [*filler, licensed, gamma]

    def sent(self, catalog, question, history=(), **reply):
        with patch("ai_tool_hub.chat.model_client.urlopen") as call:
            call.return_value = model_reply(status="answered", answer="OK", **reply)
            result = ask(MODEL_CONFIG, catalog, list(history), question)
        self.last_payload = json.loads(json.loads(call.call_args.args[0].data)["messages"][1]["content"])
        return self.last_payload["catalog"], result

    def test_large_catalog_sends_an_index_of_every_tool(self):
        catalog = self.large_catalog()
        sent, result = self.sent(catalog, "Na které nástroje máme firemní licenci?", requested_tool_id="76")
        self.assertEqual(sent["index_columns"], ["id", "name", "category", "pricing", "company_license"])
        self.assertEqual(len(sent["index"]), len(catalog))
        self.assertEqual([row[1] for row in sent["index"] if row[4] == LICENSE_AVAILABLE], ["Licencovaný"])
        self.assertLessEqual(len(json.dumps(sent["index"], ensure_ascii=False)), 9000)
        # A tool known only from the index can still be the requested tool.
        self.assertEqual(result.requested_tool_id, "licensed")
        self.assertIs(sent["index_complete"], True)
        self.assertNotIn(PARTIAL_INDEX_NOTE, result.answer)

    def test_index_over_budget_is_marked_partial(self):
        catalog = self.large_catalog()
        hidden = {**CATALOG[0], "id": "hidden", "name": "Licencovaný nástroj za hranicí",
                  "category": "Text", "description": "Asistent.", "company_license": LICENSE_AVAILABLE}
        long_names = [{**tool, "name": tool["name"] + " s velmi dlouhým názvem " * 4} for tool in catalog]
        catalog = [*long_names, hidden]
        sent, result = self.sent(catalog, "Na které nástroje máme firemní licenci?",
                                 gaps=[{"tool_id": str(len(catalog)), "missing_fields": ["price"]}],
                                 requested_tool_id=str(len(catalog)))
        given = {row[0] for row in sent["index"]} | {row[0] for row in sent["rows"]}
        self.assertNotIn(str(len(catalog)), given)  # the matching tool falls beyond the cutoff
        self.assertEqual((sent["index_complete"], sent["index_total"]), (False, len(catalog)))
        self.assertLessEqual(len(json.dumps(sent["index"], ensure_ascii=False)), 9000)
        self.assertTrue(result.answer.endswith(PARTIAL_INDEX_NOTE))
        # IDs of tools the model was not given are dropped.
        self.assertIsNone(result.requested_tool_id)
        self.assertEqual([gap.tool_id for gap in result.gaps], [None])

    def test_small_catalog_is_sent_whole_without_an_index(self):
        sent, _ = self.sent(CATALOG, "Které nástroje jsou zdarma?")
        self.assertEqual(len(sent["rows"]), len(CATALOG))
        self.assertNotIn("index", sent)

    def test_ambiguous_copilot_asks_with_every_option_in_context(self):
        copilots = [{**CATALOG[0], "id": tool_id, "name": name, "description": "Asistent."}
                    for tool_id, name in (("gh", "GitHub Copilot"), ("m365", "Microsoft 365 Copilot"),
                                          ("studio", "Microsoft Copilot Studio"))]
        for catalog in ([*CATALOG, *copilots], [*self.large_catalog(), *copilots]):
            with self.subTest(size=len(catalog)):
                ids = {str(number): tool["id"] for number, tool in enumerate(catalog, 1)}
                sent, _ = self.sent(catalog, "Máme licenci na Copilot?")
                payload = self.last_payload
                self.assertEqual([ids[option] for option in payload["ambiguous"][0]["options"]],
                                 ["m365", "gh", "studio"])
                self.assertTrue({"GitHub Copilot", "Microsoft 365 Copilot", "Microsoft Copilot Studio"}
                                <= {row[1] for row in sent["rows"]})
        self.sent([*CATALOG, *copilots], "Máme GitHub Copilot?")
        self.assertNotIn("ambiguous", self.last_payload)

    def test_common_words_do_not_select_details(self):
        catalog = self.large_catalog(filler_text="Užitečný nástroj pro tým. ")
        sent, _ = self.sent(catalog, "Který nástroj pomůže týmu s prezentacemi?")
        self.assertEqual([row[1] for row in sent["rows"]], ["Gamma"])

    def test_errors_become_czech_messages(self):
        with self.assertRaisesRegex(ValueError, "MODEL_API_KEY"):
            ask({**MODEL_CONFIG, "MODEL_API_KEY": ""}, CATALOG, [], "?")
        with patch("ai_tool_hub.chat.model_client.urlopen", return_value=io.BytesIO(b"{}")):
            with self.assertRaisesRegex(ValueError, "použitelnou odpověď"):
                ask(MODEL_CONFIG, CATALOG, [], "?")


    def test_invalid_success_responses_log_only_diagnostic_metadata(self):
        config = {**MODEL_CONFIG, "MODEL_BASE_URL": "https://api.groq.com/openai/v1",
                  "MODEL_ID": "openai/gpt-oss-120b"}
        question = "Chci licenci k internímu nástroji"
        private_text = "private model output"
        cases = [
            ("missing_content", None),
            ("invalid_json", private_text),
            ("empty_answer", json.dumps({"status": "license_request", "answer": ""})),
            ("invalid_schema", json.dumps({"status": "unknown", "answer": private_text})),
        ]
        for reason, content in cases:
            with self.subTest(reason=reason):
                payload = {"choices": [{"message": {"content": content}}], "x_groq": {"id": "req_body123"}}
                response = io.BytesIO(json.dumps(payload).encode())
                response.headers = {"x-request-id": "req_header123"} if reason == "missing_content" else {}
                request_id = "req_header123" if response.headers else "req_body123"
                with patch("ai_tool_hub.chat.model_client.urlopen", return_value=response) as call:
                    with self.assertLogs("ai_tool_hub.chat.model_client", level="WARNING") as logs:
                        with self.assertRaisesRegex(ValueError, "použitelnou odpověď"):
                            ask(config, CATALOG, [], question)
                self.assertEqual(call.call_count, 1)
                self.assertEqual(len(logs.output), 1)
                self.assertIn(f"provider=Groq reason={reason} request_id={request_id}", logs.output[0])
                self.assertNotIn(private_text, logs.output[0])
                self.assertNotIn(question, logs.output[0])

    @staticmethod
    def http_error(code, body):
        from urllib.error import HTTPError
        return HTTPError("https://example.invalid", code, "error", {}, io.BytesIO(json.dumps(body).encode()))

    def test_invalid_json_from_the_model_is_recovered_or_retried(self):
        valid = json.dumps({"status": "answered", "answer": "Canva."})
        failed = lambda generated: self.http_error(400, {"error": {
            "code": "json_validate_failed", "type": "invalid_request_error", "failed_generation": generated}})
        with patch("ai_tool_hub.chat.model_client.urlopen", side_effect=[failed(valid)]) as call:
            self.assertEqual(ask(MODEL_CONFIG, CATALOG, [], "Co je nejlepší na prezentace?").answer,
                             RECOMMENDATION_FALLBACK)
        self.assertEqual(call.call_count, 1)  # the generated JSON fits the schema: no second call
        with patch("ai_tool_hub.chat.model_client.urlopen",
                   side_effect=[failed('{"status": "answered", "answer": "Can'), model_reply(status="answered", answer="Gamma.")]) as call:
            self.assertEqual(ask(MODEL_CONFIG, CATALOG, [], "Co je nejlepší na prezentace?").answer,
                             RECOMMENDATION_FALLBACK)
        self.assertEqual(call.call_count, 2)
        with patch("ai_tool_hub.chat.model_client.urlopen", side_effect=[failed(""), failed("")]) as call:
            with self.assertRaisesRegex(ValueError, "platném formátu"):
                ask(MODEL_CONFIG, CATALOG, [], "Co je nejlepší na prezentace?")
        self.assertEqual(call.call_count, 2)

    def test_other_http_400_errors_name_their_code(self):
        error = self.http_error(400, {"error": {"code": "context_length_exceeded", "message": "too long"}})
        config = {**MODEL_CONFIG, "MODEL_BASE_URL": "https://api.groq.com/openai/v1"}
        with patch("ai_tool_hub.chat.model_client.urlopen", side_effect=[error]) as call:
            with self.assertRaisesRegex(ValueError, r"Groq: HTTP 400 \(context_length_exceeded\)"):
                ask(config, CATALOG, [], "?")
        self.assertEqual(call.call_count, 1)


class CatalogListTest(unittest.TestCase):
    """Catalog-wide list questions are answered from the catalog, with no model call."""

    @staticmethod
    def tool(name, category="Programování", pricing="Placený tarif", company_license=LICENSE_UNAVAILABLE,
             other_categories=""):
        return dict(id=name, name=name, category=category, other_categories=other_categories, description="",
                    pricing=pricing, company_license=company_license, price="", tips="", limits="")

    def respond(self, catalog, question, history=()):
        before_model = unittest.mock.Mock()
        with patch("ai_tool_hub.chat.model_client.urlopen") as call:
            call.return_value = model_reply(status="answered", answer="Model")
            answer, route = respond(MODEL_CONFIG, catalog, history, question, before_model=before_model)
        return answer, route, call.called or before_model.called

    def test_licence_list_is_complete_for_a_catalog_of_any_size(self):
        catalog = [self.tool(f"Nástroj s dlouhým názvem číslo {i}") for i in range(400)]
        catalog.append(self.tool("Poslední licencovaný", company_license=LICENSE_AVAILABLE))
        answer, route, model = self.respond(catalog, "Na které nástroje máme firemní licenci?")
        self.assertEqual((route, model), ("catalog_list", False))
        self.assertEqual(answer.answer, "Nástroje s firemní licencí v katalogu (1):\n- Poslední licencovaný (Programování)")

    def test_free_tools_list_freemium_separately(self):
        catalog = [self.tool("Zdarma", pricing="Bezplatný"), self.tool("Napůl", pricing="Freemium"),
                   self.tool("Placený"), self.tool("Neznámý", pricing=UNVERIFIED)]
        answer, route, _ = self.respond(catalog, "Které nástroje jsou zdarma?")
        self.assertEqual(route, "catalog_list")
        self.assertEqual(answer.answer.split("\n"), [
            "Nástroje v katalogu, zdarma (1):", "- Zdarma (Programování)", "",
            "Nástroje v katalogu, s bezplatnou verzí i placenými tarify (Freemium) (1):", "- Napůl (Programování)",
            "", "U 1 nástrojů není licenční model ověřen."])

    def test_category_and_licence_combine(self):
        catalog = [self.tool("Kodér", company_license=LICENSE_AVAILABLE),
                   self.tool("Malíř", category="Obrázky a design", company_license=LICENSE_AVAILABLE),
                   self.tool("Druhý kodér")]
        for question in ("Které nástroje na programování máme s licencí?", "Jaké licencované nástroje máme na kód?"):
            with self.subTest(question):
                answer, route, _ = self.respond(catalog, question)
                self.assertEqual(answer.answer, "Nástroje s firemní licencí v kategorii Programování (1):\n- Kodér")
        answer, _, _ = self.respond(catalog, "Které nástroje máte na obrázky?")
        self.assertIn("- Malíř", answer.answer)
        answer, _, _ = self.respond(catalog, "Které nástroje na grafiku jsou zdarma?")
        self.assertEqual(answer.answer, "V katalogu není žádný takový nástroj "
                                        "(nástroje v kategorii obrázky a design, zdarma).")

    def test_other_questions_go_to_the_model(self):
        catalog = [self.tool("Kodér", company_license=LICENSE_AVAILABLE)]
        for question in ("Jaký nástroj je nejlepší na video?", "Které nástroje nemáme licencované?",
                         "Které nástroje jsou zdarma nebo placené?", "Které nástroje máme na video a hudbu?",
                         "Které nástroje doporučíte na prezentace?", "Máme firemní licenci na Kodér?",
                         "Nástroje na video", "A které z nich jsou zdarma?", "Které nástroje jsou neplacené?",
                         "Které nástroje nejsou placené?", "Které nástroje jsou zdarma a umí export do PDF?"):
            with self.subTest(question):
                _, route, called = self.respond(catalog, question)
                self.assertNotEqual(route, "catalog_list")

    def test_templates_use_keyword_synonyms_and_skip_politeness(self):
        catalog = [self.tool("Gamma", category="Prezentace", pricing="Freemium")]
        for question in ("Prosím, které nástroje jsou zdarma?", "Které nástroje jsou bezplatné?",
                         "Které nástroje na slajdy jsou zadarmo?"):
            with self.subTest(question=question):
                answer, route, called = self.respond(catalog, question)
                self.assertEqual((route, called), ("catalog_list", False))
                self.assertIn("Gamma", answer.answer)

    def test_negation_survives_an_affirmative_dictionary_lemma(self):
        with patch("ai_tool_hub.language.text_matching.lemmatize", return_value="placený"):
            self.assertEqual(lemmas("neplacený"), ("neplaceny",))
        with patch("ai_tool_hub.language.text_matching.lemmatize", return_value="vhodný"):
            self.assertEqual(lemmas("nejvhodnější"), ("vhodny",))  # a superlative is not a negation

    def test_elliptical_follow_up_reaches_the_model_with_history(self):
        catalog = [self.tool("VideoTool", category="Video"), self.tool("OtherTool", pricing="Bezplatný")]
        history = [{"role": "user", "content": "Jaké nástroje máte na video?"},
                   {"role": "assistant", "content": "VideoTool"}]
        with patch("ai_tool_hub.chat.routing.ask", return_value=Answer(status="answered", answer="Model")) as call:
            _, route = respond(MODEL_CONFIG, catalog, history, "A které jsou zdarma?")
        self.assertEqual(route, "model")
        call.assert_called_once_with(MODEL_CONFIG, catalog, history, "A které jsou zdarma?", None)

    def test_common_phrasings_and_partial_category_names(self):
        catalog = [self.tool("Kodér", company_license=LICENSE_AVAILABLE, other_categories="AI asistenti"),
                   self.tool("Lokál", category="Jazykové modely", pricing="Bezplatný"),
                   self.tool("Textař", category="Psaní, marketing a překlad")]
        cases = {"Na které nástroje máme licenci?": "- Kodér (Programování)",
                 "Které nástroje máme s licencí?": "- Kodér (Programování)",
                 "Které nástroje na programování máme s firemní licencí?": "- Kodér",
                 "Jaké máte nástroje na jazykové modely?": "- Lokál",
                 "Které nástroje máte na marketing?": "- Textař",
                 "Jaké máte nástroje na AI asistenty?": "- Kodér",  # a further category lists the tool too
                 "Které nástroje patří do kategorie AI asistenti?": "- Kodér"}
        for question, line in cases.items():
            with self.subTest(question):
                answer, route, called = self.respond(catalog, question)
                self.assertEqual((route, called), ("catalog_list", False))
                self.assertIn(line, answer.answer.split("\n"))


class PlainTextTest(unittest.TestCase):
    def test_markdown_from_the_model_becomes_plain_text(self):
        from ai_tool_hub.chat.answer_text import plain_text
        self.assertEqual(plain_text("## Doporučení\nNejlepší je **Canva**.\n* rychlá\n  • levná\nC++ a 2*3"),
                         "Doporučení\nNejlepší je Canva.\n- rychlá\n  - levná\nC++ a 2*3")

    def test_model_answers_are_cleaned(self):
        with patch("ai_tool_hub.chat.model_client.urlopen") as call:
            call.return_value = model_reply(status="answered", answer="**Codex** pomáhá s kódem.")
            result = ask(MODEL_CONFIG, CATALOG, [], "Co umí Codex?")
        self.assertEqual(result.answer, "Codex pomáhá s kódem.")


class LicensedFirstAnswerTest(unittest.TestCase):
    def test_list_answers_put_licensed_tools_first(self):
        tool = CatalogListTest.tool
        catalog = [tool("Bez licence", category="Prezentace"), tool("S licencí", category="Prezentace",
                   company_license=LICENSE_AVAILABLE), tool("Jiný", category="Prezentace")]
        answer, route = respond(MODEL_CONFIG, catalog, [], "Jaké nástroje máte na prezentace?")
        self.assertEqual(route, "catalog_list")
        self.assertEqual(answer.answer, "Nástroje v kategorii Prezentace (3):\nS firemní licencí:\n- S licencí\n"
                                        "Ostatní:\n- Bez licence\n- Jiný")

class RecommendationTest(unittest.TestCase):
    CATALOG = [dict(id=f"uuid-{name}", name=name, category="Prezentace", description=f"{name} dělá prezentace.",
                    pricing=pricing, company_license=license, price="", tips=f"Tip k {name}.",
                    limits=f"Omezení {name}.")
               for name, pricing, license in (("Beautiful.ai", "Placený tarif", LICENSE_UNAVAILABLE),
                                              ("Canva", "Placený tarif", LICENSE_AVAILABLE),
                                              ("Gamma", "Freemium", LICENSE_UNAVAILABLE))]
    QUESTION = "Který nástroj je nejlepší na generování prezentací?"

    def ask(self, question=QUESTION, **reply):
        with patch("ai_tool_hub.chat.model_client.urlopen") as call:
            call.return_value = model_reply(**{"status": "answered", **reply})
            result = ask(MODEL_CONFIG, self.CATALOG, [], question)
        return result, json.loads(json.loads(call.call_args.args[0].data)["messages"][1]["content"])

    def test_the_app_composes_recommendations_instead_of_catalog_rows(self):
        dump = "- Canva\n  Název: Canva\n  Kategorie: Prezentace\n  Tipy: Tip k Canva."
        result, _ = self.ask(answer=dump, recommendations=[
            {"tool_id": "3", "reason": "Vytvoří **prezentaci** z osnovy."},
            {"tool_id": "2", "reason": "Navrhne snímky podle firemní šablony."},
            {"tool_id": "2", "reason": "Duplicita."}, {"tool_id": "99", "reason": "Neznámý nástroj."},
            {"tool_id": "1", "reason": ""}])
        self.assertEqual(result.answer.split("\n"), [
            "Doporučuji tyto nástroje:",
            "- Canva (máme firemní licenci): Navrhne snímky podle firemní šablony.",
            "- Gamma (Freemium): Vytvoří prezentaci z osnovy.",
            "Firemní licence je k dispozici pro: Canva. Stačí zažádat o licenci."])
        self.assertNotIn("Kategorie:", result.answer)
        result, _ = self.ask(answer="Na generování prezentací se hodí:",  # a short intro from the model stays
                             recommendations=[{"tool_id": "1", "reason": "Rozvrhne snímky automaticky."}])
        self.assertEqual(result.answer.split("\n"), ["Na generování prezentací se hodí:",
                                                     "- Beautiful.ai (Placený tarif): Rozvrhne snímky automaticky."])

    def test_recommendation_can_report_no_catalog_match(self):
        question = "Který nástroj je nejlepší na tvorbu animovaného návodu k vázání uzlů?"
        catalog = [*self.CATALOG, dict(self.CATALOG[0], id="uuid-test", name="Testovací nástroj",
                                     description="TESTOVACÍ ZÁZNAM.")]
        no_match = "Katalog neuvádí nástroj pro tvorbu animovaného návodu k vázání uzlů."
        for status, answer, expected_status, expected in (
            ("missing", no_match, "missing", no_match),
            ("answered", "Testovací nástroj vytváří animované návody k vázání uzlů.",
             "clarify", RECOMMENDATION_FALLBACK),
        ):
            with self.subTest(status=status), patch("ai_tool_hub.chat.model_client.urlopen") as call:
                call.return_value = model_reply(status=status, answer=answer, recommendations=[])
                result = ask(MODEL_CONFIG, catalog, [], question)
            self.assertEqual((result.status, result.answer), (expected_status, expected))
            self.assertEqual(result.recommendations, [])

    def test_answers_without_recommendations_are_unchanged(self):
        result, _ = self.ask("Co umí Gamma?", answer="Gamma vytváří prezentace z osnovy.")
        self.assertEqual(result.answer, "Gamma vytváří prezentace z osnovy.")

    def test_recommendation_questions_get_no_tips_or_limits(self):
        _, sent = self.ask(answer="OK")
        self.assertEqual(sent["catalog"]["columns"], ["id", "name", "category", "description", "pricing",
                                                      "company_license", "price"])
        self.assertNotIn("Tip k Canva.", json.dumps(sent, ensure_ascii=False))
        _, sent = self.ask("Jaká omezení má Gamma?", answer="OK")
        self.assertIn("limits", sent["catalog"]["columns"])
        self.assertIn("limits", sent["gap_fields"])


    def test_requested_limits_stay_available_and_reach_the_answer(self):
        question = "Který nástroj je nejlepší na prezentace a jaká má omezení?"
        result, sent = self.ask(question, answer="Na prezentace doporučuji:", recommendations=[
            {"tool_id": "2", "reason": "Navrhne snímky podle šablony", "details": "Omezení: export do PowerPointu může změnit formátování."}])
        self.assertIn("limits", sent["catalog"]["columns"])
        self.assertNotIn("tips", sent["catalog"]["columns"])
        self.assertIn("Omezení Canva.", json.dumps(sent, ensure_ascii=False))
        self.assertIn("- Canva (máme firemní licenci): Navrhne snímky podle šablony. "
                      "Omezení: export do PowerPointu může změnit formátování.", result.answer.split("\n"))

    def test_no_usable_recommendation_never_shows_catalog_rows(self):
        dump = "- Canva\n  Název: Canva\n  Kategorie: Prezentace\n  Tipy: Tip k Canva."
        for recommendations in ([], [{"tool_id": "99", "reason": "Neznámý."}], [{"tool_id": "2", "reason": " "}]):
            with self.subTest(recommendations=recommendations):
                result, _ = self.ask(answer=dump, recommendations=recommendations)
                self.assertEqual((result.status, result.answer), ("clarify", RECOMMENDATION_FALLBACK))
        result, _ = self.ask(answer="Ano, Canvu.", recommendations=[{"tool_id": "99", "reason": "Neznámý."}])
        self.assertEqual(result.answer, RECOMMENDATION_FALLBACK)  # the model meant to recommend

class CatalogRowsTest(unittest.TestCase):
    CATALOG = RecommendationTest.CATALOG

    def ask(self, question, answer, **reply):
        with patch("ai_tool_hub.chat.model_client.urlopen") as call:
            call.return_value = model_reply(**{"status": "answered", "answer": answer, **reply})
            return ask(MODEL_CONFIG, self.CATALOG, [], question)

    def test_inline_rows_after_a_real_answer_are_removed(self):
        answer = ("Canva je vhodná pro tisk, pokud exportujete do PDF. Název: Canva; Kategorie: Prezentace; "
                  "Popis: Online nástroj.; Cenový tarif: Placený tarif; Firemní licence: Ano; Tipy: – ; Omezení: – .")
        for reply in (answer, "Canva je vhodná pro tisk, pokud exportujete do PDF."):
            result = self.ask("Je Canva vhodná pro tisk?", reply)
            self.assertEqual((result.status, result.answer),
                             ("answered", "Canva je vhodná pro tisk, pokud exportujete do PDF."))

    def test_rows_on_one_line_are_removed_whatever_separates_the_fields(self):
        for separator in (" | ", "  ", " / ", " – "):
            with self.subTest(separator=separator):
                row = separator.join(("Název: Canva", "Kategorie: Prezentace", "Popis: Grafický editor"))
                self.assertEqual(self.ask("Je Canva vhodná pro tisk?", f"Canva tisk zvládne.\n{row}").answer,
                                 "Canva tisk zvládne.")
        mention = "Canva má Popis: hezký a Tipy: šablony."  # one or two fields named in a sentence stay
        self.assertEqual(self.ask("Je Canva vhodná pro tisk?", mention).answer, mention)

    def test_bulleted_rows_are_removed_with_their_tool_bullet(self):
        answer = "Gamma umí prezentace i dokumenty.\n- Gamma\n  Název: Gamma\n  Popis: x\n  Tipy: y"
        self.assertEqual(self.ask("Co umí Gamma?", answer).answer, "Gamma umí prezentace i dokumenty.")

    def test_rows_only_become_the_tool_description_or_a_question(self):
        rows = "Název: Gamma; Kategorie: Prezentace; Popis: Gamma dělá prezentace."
        self.assertEqual(self.ask("Co umí Gamma?", rows).answer, "Gamma: Gamma dělá prezentace.")
        result = self.ask("Co umíte?", rows)
        self.assertEqual((result.status, result.answer), ("clarify", NO_ANSWER))
        # A license request keeps its status and tool; the app writes its own text for it.
        result = self.ask("Chci licenci k ai", rows, status="license_request", requested_tool_id="2")
        self.assertEqual((result.status, result.requested_tool_id), ("license_request", "uuid-Canva"))

    def test_natural_answers_and_requests_for_all_details_are_kept(self):
        natural = "Gamma má licenční model Freemium. Licenční model: Freemium, Firemní licence: Ne."
        self.assertEqual(self.ask("Jakou licenci má Gamma?", natural).answer, natural)
        rows = "Název: Gamma\nKategorie: Prezentace\nPopis: Gamma dělá prezentace.\nTipy: Tip k Gamma."
        self.assertEqual(self.ask("Napište mi všechny údaje o Gammě.", rows).answer, rows)


class PromptTest(unittest.TestCase):
    def test_examples_from_the_assignment(self):
        from ai_tool_hub.chat.assistant import INSTRUCTIONS
        # The presentation question is shown as a recommendation with placeholders only, no tool facts.
        self.assertIn('"Který nástroj je nejlepší na generování prezentací?" -> status answered', INSTRUCTIONS)
        self.assertIn("never from these examples", INSTRUCTIONS)
        for name in ("Canva", "Gamma", "Codex", "Beautiful.ai"):
            self.assertNotIn(name, INSTRUCTIONS)
        # The license question from the assignment is answered from the catalog, without the model.
        with patch("ai_tool_hub.chat.model_client.urlopen") as call:
            answer, route = respond(MODEL_CONFIG, CATALOG, [], "Máme firemní licenci na Codex?")
        self.assertFalse(call.called)
        self.assertEqual((route, answer.answer), ("company_license", "Firemní licence pro Codex je evidována."))


class WebsiteTest(unittest.TestCase):
    CATALOG = [{**tool, "website": f"https://{tool['name'].lower().replace('.', '')}.example"}
               for tool in RecommendationTest.CATALOG]

    def ask(self, question, **reply):
        with patch("ai_tool_hub.chat.model_client.urlopen") as call:
            call.return_value = model_reply(**{"status": "answered", **reply})
            return ask(MODEL_CONFIG, self.CATALOG, [], question)

    def test_an_answer_about_one_tool_points_to_its_website(self):
        result = self.ask("Podporuje Gamma přepis řeči?", status="missing",
                          answer="Katalog u Gammy přepis řeči neuvádí.")
        self.assertEqual(result.answer, "Katalog u Gammy přepis řeči neuvádí.\n\n"
                                        "Více informací najdete na https://gamma.example.")
        # Not repeated when the answer already has it, and not added for several tools.
        self.assertEqual(self.ask("Co umí Gamma?", answer="Viz https://gamma.example/").answer,
                         "Viz https://gamma.example/")
        self.assertNotIn("Více informací", self.ask("Je lepší Gamma, nebo Canva?", answer="Obě.").answer)

    def test_recommendations_list_the_websites(self):
        result = self.ask(RecommendationTest.QUESTION, answer="Doporučuji:",
                          recommendations=[{"tool_id": "2", "reason": "Šablony", "details": ""}])
        self.assertEqual(result.answer.split("\n")[-1], "Více informací najdete na Canva (https://canva.example).")

    def test_only_catalog_websites_become_links_in_the_chat(self):
        from ai_tool_hub.ui.context import linked_text
        text = linked_text("Více na https://gamma.example.\n- jinde: https://evil.example ![x](https://e/x.png)",
                           ["https://gamma.example/", ""])
        self.assertEqual(text, "Více na [https\\://gamma.example](https://gamma.example).  \n"
                               "- jinde\\: https\\://evil.example \\!\\[x\\]\\(https\\://e/x.png\\)")
        self.assertEqual(linked_text("**a**", []), "\\*\\*a\\*\\*")



class ModelQueueTest(unittest.TestCase):
    """Calls wait their turn and retry after the provider's per-minute limit."""
    QUESTION = "Co umí Codex?"

    @staticmethod
    def limit(message, retry_after=None):
        from urllib.error import HTTPError
        body = json.dumps({"error": {"message": message, "type": "tokens", "code": "rate_limit_exceeded"}})
        headers = {"retry-after": retry_after} if retry_after else {}
        return HTTPError("https://api.groq.com", 429, "Too Many Requests", headers, io.BytesIO(body.encode()))

    def ask(self, replies, **config):
        shown = []
        with patch("ai_tool_hub.chat.model_client.urlopen", side_effect=replies) as call, \
                patch("ai_tool_hub.chat.model_client.time.sleep") as sleep:
            try:
                result = ask({**MODEL_CONFIG, **config}, CATALOG, [], self.QUESTION, shown.append)
            except ValueError as exc:
                result = exc
        return result, shown, call.call_count, [c.args[0] for c in sleep.call_args_list]

    def test_a_per_minute_refusal_waits_and_retries(self):
        minute = "Rate limit reached for model openai/gpt-oss-120b on tokens per minute (TPM): Limit 8000. "
        result, shown, calls, slept = self.ask([
            self.limit(minute, retry_after="7"),
            self.limit(minute + "Please try again in 1m2.5s."),
            model_reply(status="answered", answer="Codex píše kód.")])
        self.assertEqual((result.answer, calls, slept), ("Codex píše kód.", 3, [7.0, 62.5]))
        self.assertEqual(shown, ["Model je vytížený, zkusím to znovu za 7 s…",
                                 "Model je vytížený, zkusím to znovu za 63 s…"])

    def test_the_daily_limit_and_a_long_wait_give_up_with_a_clear_message(self):
        daily = self.limit("Rate limit reached for model openai/gpt-oss-120b on tokens per day (TPD): Limit 200000.")
        result, shown, calls, slept = self.ask([daily])
        self.assertEqual((str(result), calls, slept, shown), (DAILY_LIMIT, 1, [], []))
        result, shown, calls, slept = self.ask([self.limit("TPM", retry_after="90")] * 3, MODEL_QUEUE_SECONDS="60")
        self.assertEqual((str(result), calls, slept), (BUSY.format(60), 1, []))

    def test_calls_wait_their_turn(self):
        import threading
        from ai_tool_hub.chat import model_client
        slots = model_client._model_slots(1)
        self.assertTrue(slots.acquire(blocking=False))  # another user's call is running
        threading.Timer(0.2, slots.release).start()
        result, shown, calls, _ = self.ask([model_reply(status="answered", answer="Codex.")])
        self.assertEqual((result.answer, shown), ("Codex.", [WAITING_IN_QUEUE]))
        self.assertTrue(slots.acquire(blocking=False))  # the slot is free again after the call
        slots.release()
        with patch.object(model_client, "QUEUE_SECONDS", 1):
            self.assertTrue(slots.acquire(blocking=False))
            try:
                result, *_ = self.ask([], MODEL_QUEUE_SECONDS="1")
            finally:
                slots.release()
        self.assertEqual(str(result), BUSY.format(1))



class ReasoningEffortTest(unittest.TestCase):
    def body(self, **config):
        with patch("ai_tool_hub.chat.model_client.urlopen") as call:
            call.return_value = model_reply(status="answered", answer="Codex.")
            ask({**MODEL_CONFIG, "MODEL_BASE_URL": "https://api.groq.com/openai/v1", "MODEL_ID": "openai/gpt-oss-120b",
                 **config}, CATALOG, [], "Co umí Codex?")
        return json.loads(call.call_args.args[0].data)

    def test_groq_gpt_oss_gets_the_configured_effort_only(self):
        self.assertEqual(self.body(MODEL_REASONING_EFFORT="low")["reasoning_effort"], "low")
        self.assertEqual(self.body(MODEL_REASONING_EFFORT=" Medium ")["reasoning_effort"], "medium")
        for config in ({}, {"MODEL_REASONING_EFFORT": ""}, {"MODEL_REASONING_EFFORT": "fastest"},
                       {"MODEL_REASONING_EFFORT": "low", "MODEL_ID": "llama-3.3-70b-versatile"},
                       {"MODEL_REASONING_EFFORT": "low", "MODEL_BASE_URL": "https://openrouter.ai/api/v1",
                        "MODEL_API_KEY": "sk-or-test"}):
            with self.subTest(config):
                self.assertNotIn("reasoning_effort", self.body(**config))

    def test_an_explicitly_empty_setting_keeps_the_provider_default(self):
        import os
        from ai_tool_hub.ui.context import model_config
        for environment, expected in (({}, "medium"), ({"MODEL_REASONING_EFFORT": ""}, ""),
                                      ({"MODEL_REASONING_EFFORT": "high"}, "high")):
            with self.subTest(environment), patch.dict(os.environ, environment), \
                    patch("ai_tool_hub.ui.context.st.secrets", {}):
                if not environment:
                    os.environ.pop("MODEL_REASONING_EFFORT", None)
                config = model_config()
                self.assertEqual(config["MODEL_REASONING_EFFORT"], expected)
                body = self.body(**{key: config[key] for key in ("MODEL_REASONING_EFFORT",)})
                self.assertEqual(body.get("reasoning_effort"), expected or None)



if __name__ == "__main__":
    unittest.main()
