"""The nightly catalog review: what the agent gets, what is saved, and what is refused."""
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_tool_hub import catalog_review as review
from ai_tool_hub import review_report
from ai_tool_hub.constants import LICENSE_AVAILABLE
from ai_tool_hub.storage import now
from tests.db_fixtures import SQLiteCase

SOURCE = ["https://gemini.google.com/overview"]


class CatalogReviewTest(SQLiteCase):
    def setUp(self):
        super().setUp()
        self.tools = {tool["name"]: tool for tool in self.db.catalog()}
        self.db.log_gaps("Podporuje Gemini přepis řeči?", "missing",
                         [{"tool_id": self.tools["Gemini"]["id"], "missing_fields": ["description"]}])
        self.db.write("INSERT INTO activity (id, created_at, kind, account, question, answer, outcome) "
                      "VALUES ('q1', ?, 'chat', 'applicant1', 'Podporuje Gemini přepis řeči?', 'Ne.', 'missing')",
                      (now(),))
        self.data = review.collect(self.db, "2000-01-01")
        self.gap_id = self.data["gaps"][0]["id"]

    def update(self, **item):
        return {"tool": "Gemini", "field": "description", "reason": "Gemini přepisuje nahrávky.",
                "value": "AI asistent Googlu, který přepisuje i nahrávky řeči.", "sources": SOURCE, **item}

    def test_the_agent_gets_public_facts_questions_and_gaps_only(self):
        text = json.dumps(self.data, ensure_ascii=False)
        self.assertNotIn("company_license", text)
        canva = next(tool for tool in self.data["catalog"] if tool["name"] == "Canva")
        self.assertIn("Ceník", canva["price"])  # the public list price is checked too
        self.assertEqual(self.data["questions"], [{"question": "Podporuje Gemini přepis řeči?", "answer": "Ne.",
                                                   "outcome": "missing"}])
        self.assertEqual(self.data["gaps"][0]["tool"], "Gemini")
        payloads = list(review.batches(self.data, 30))
        self.assertEqual([len(p["check"]) for p in payloads], [30, 30, 15])
        self.assertEqual([len(p["questions"]) for p in payloads], [1, 0, 0])  # questions go with the first batch

    def test_only_safe_sourced_changes_pass(self):
        proposal = {"updates": [
            self.update(),
            self.update(field="company_license", value=LICENSE_AVAILABLE),
            self.update(tool="Neexistuje"),
            self.update(field="tips", sources=[]),
            self.update(field="limits", value="Viz https://example.invalid"),
            self.update(field="pricing", value="Zdarma navždy"),
            self.update(field="website", value="javascript:alert(1)"),
            self.update(field="website", value=self.tools["Gemini"]["website"]),  # no change: skipped silently
        ], "new_tools": [
            {"name": "Otter Pro", "category": "Produktivita a automatizace", "description": "Přepisuje schůzky.",
             "pricing": "Freemium", "tips": "", "limits": "", "website": "https://otter.example", "reason": "Dotazy.",
             "sources": SOURCE},
            {"name": "Gemini", "category": "AI asistenti", "description": "Duplicita.", "pricing": "Freemium",
             "tips": "", "limits": "", "website": "", "reason": "", "sources": SOURCE},
        ], "resolved_gaps": [self.gap_id, "unknown-gap"]}
        changes = review.validate(proposal, self.data)
        self.assertEqual(list(changes["updates"]), ["Gemini"])
        self.assertEqual(list(changes["updates"]["Gemini"]), ["description"])
        self.assertEqual([tool["name"] for tool in changes["new_tools"]], ["Otter Pro"])
        self.assertEqual(changes["resolved_gaps"], [self.gap_id])
        reasons = dict(changes["rejected"])
        self.assertEqual(reasons, {
            "Gemini · company_license": "nepovolené pole", "Neexistuje · popis": "nástroj není v katalogu",
            "Gemini · tipy": "chybí zdroj", "Gemini · omezení": "text obsahuje odkaz nebo formátování",
            "Gemini · licenční model": "neplatný licenční model", "Gemini · oficiální web": "neplatná adresa webu",
            "nový nástroj Gemini": "nástroj už v katalogu je"})

    def test_list_prices_are_dated_and_never_cleared(self):
        changes = review.validate({"updates": [
            self.update(tool="Canva", field="price", value="Business 300 USD za osobu ročně. Ceník 01/2020"),
            self.update(tool="Cursor", field="price", value=""),
            self.update(tool="Claude", field="price", value="Podle dohody"),
        ], "new_tools": [], "resolved_gaps": []}, self.data)
        value = changes["updates"]["Canva"]["price"][0]
        self.assertRegex(value, r"^Business 300 USD za osobu ročně\. Ceník \d\d/\d{4}\.$")
        self.assertNotIn("01/2020", value)
        self.assertEqual(dict(changes["rejected"]), {"Cursor · cena": "prázdná hodnota",
                                                     "Claude · cena": "cena bez částky"})
        # The same price with only another date is not a change.
        same = review.without_price_date(self.tools["Canva"]["price"]) + " Ceník 01/2020."
        unchanged = review.validate({"updates": [self.update(tool="Canva", field="price", value=same)],
                                     "new_tools": [], "resolved_gaps": []}, self.data)
        self.assertEqual(unchanged["updates"], {})

    def test_the_change_limit_applies_to_the_whole_run(self):
        names = [tool["name"] for tool in self.data["catalog"]]
        tips = lambda chunk: {"updates": [self.update(tool=name, field="tips", value=f"Nový tip pro {name}.")
                                          for name in chunk], "new_tools": [], "resolved_gaps": []}
        results = [review.validate(tips(names[:40]), self.data), review.validate(tips(names[40:]), self.data)]
        self.assertEqual([sum(map(len, r["updates"].values())) for r in results], [40, 35])  # each batch fits
        changes = review.merge(results, self.data)
        self.assertEqual(sum(map(len, changes["updates"].values())), review.MAX_UPDATES)
        self.assertEqual(len([why for _, why in changes["rejected"] if "limit 60" in why]), 75 - review.MAX_UPDATES)

    def test_a_gap_is_resolved_only_by_a_saved_change_of_its_field(self):
        self.db.log_gaps("Kolik stojí Gemini?", "missing",
                         [{"tool_id": self.tools["Gemini"]["id"], "missing_fields": ["price"]}])
        data = review.collect(self.db, "2000-01-01")
        gap = {g["field"]: g["id"] for g in data["gaps"]}
        proposal = lambda *fields: {"updates": [self.update(field=field, value="Business 20 USD." if field == "price"
                                                            else "AI asistent Googlu, který přepisuje řeč.")
                                                for field in fields],
                                    "new_tools": [], "resolved_gaps": [gap["price"], gap["description"]]}
        # A description change answers the description gap, not the price gap.
        self.assertEqual(review.merge([review.validate(proposal("description"), data)], data)["resolved_gaps"],
                         [gap["description"]])
        self.assertEqual(review.merge([review.validate(proposal("price"), data)], data)["resolved_gaps"],
                         [gap["price"]])
        # A change dropped by the run-wide limit resolves nothing.
        with patch.object(review, "MAX_UPDATES", 0):
            self.assertEqual(review.merge([review.validate(proposal("price"), data)], data)["resolved_gaps"], [])

    def test_a_gap_is_resolved_only_with_a_change_to_its_tool(self):
        changes = review.validate({"updates": [self.update(tool="Canva")], "new_tools": [],
                                   "resolved_gaps": [self.gap_id]}, self.data)
        self.assertEqual(changes["resolved_gaps"], [])

    def test_a_run_saves_changes_keeps_internal_facts_and_reports(self):
        self.db.save_tool("admin", {**self.tools["Gemini"], "company_license": LICENSE_AVAILABLE, "price": "14 USD."},
                          self.tools["Gemini"]["id"])
        proposal = {"updates": [self.update()], "new_tools": [], "resolved_gaps": [self.gap_id]}
        with patch.dict(review.AGENTS, {"codex": lambda payload, timeout: proposal}), \
                patch("builtins.print"):
            self.assertEqual(review.main(["--dry-run", "--secrets", ""], store=self.db), 0)
            gemini = next(tool for tool in self.db.catalog() if tool["name"] == "Gemini")
            self.assertNotIn("přepisuje", gemini["description"])  # a dry run saves nothing
            self.assertEqual(review.main(["--secrets", ""], store=self.db), 0)
        gemini = next(tool for tool in self.db.catalog() if tool["name"] == "Gemini")
        self.assertEqual(gemini["description"], "AI asistent Googlu, který přepisuje i nahrávky řeči.")
        self.assertEqual((gemini["company_license"], gemini["price"]), (LICENSE_AVAILABLE, "14 USD."))
        self.assertEqual(self.db.rows("SELECT resolved FROM gaps")[0]["resolved"], 1)
        runs = self.db.rows("SELECT outcome, answer FROM activity WHERE kind = 'catalog_review' ORDER BY created_at")
        self.assertEqual([run["outcome"] for run in runs], ["dry-run", "applied"])
        self.assertIn("- Gemini · popis: AI asistent Googlu, který přepisuje i nahrávky řeči.", runs[1]["answer"])
        self.assertIn("Zdroje: https://gemini.google.com/overview", runs[1]["answer"])

    def test_an_edit_made_during_the_run_is_kept(self):
        # The agent saw Gemini with a company license; an administrator removes it during the run.
        self.db.save_tool("admin", {**self.tools["Gemini"], "company_license": LICENSE_AVAILABLE},
                          self.tools["Gemini"]["id"])
        data = review.collect(self.db, "2000-01-01")
        changes = review.merge([review.validate({"updates": [
            self.update(field="tips", value="Nahrajte zvuk a požádejte o přepis."),
            self.update(field="description", value="AI asistent Googlu, který přepisuje i nahrávky řeči.")],
            "new_tools": [], "resolved_gaps": [g["id"] for g in data["gaps"]]}, data)], data)
        gemini = next(tool for tool in self.db.catalog() if tool["name"] == "Gemini")
        self.db.save_tool("admin", {**gemini, "company_license": "Ne", "description": "Upraveno v aplikaci."},
                          gemini["id"])
        review.apply(self.db, changes, data)
        gemini = next(tool for tool in self.db.catalog() if tool["name"] == "Gemini")
        self.assertEqual((gemini["company_license"], gemini["description"], gemini["tips"]),
                         ("Ne", "Upraveno v aplikaci.", "Nahrajte zvuk a požádejte o přepis."))
        self.assertEqual(changes["skipped"], ["Gemini · popis"])
        self.assertEqual(changes["resolved_gaps"], [])  # the description gap stays open: its change was skipped
        self.assertIn("Přeskočeno, protože se údaj mezitím změnil v aplikaci:\n- Gemini · popis",
                      review.report(changes, data, dry_run=False))

    def test_a_field_a_person_edited_is_reported_not_overwritten(self):
        gemini = self.tools["Gemini"]
        self.db.save_tool("manager1", {**gemini, "description": "Popis od manažera."}, gemini["id"])
        data = review.collect(self.db, "2000-01-01")
        self.assertEqual(data["edited"], {"Gemini": ["description"]})
        self.assertTrue(all("edited" not in payload for payload in review.batches(data, 30)))  # not for the agent
        changes = review.merge([review.validate({"updates": [
            self.update(), self.update(field="tips", value="Nahrajte zvuk a požádejte o přepis.")],
            "new_tools": [], "resolved_gaps": [g["id"] for g in data["gaps"]]}, data)], data)
        review.apply(self.db, changes, data)
        gemini = next(tool for tool in self.db.catalog() if tool["name"] == "Gemini")
        self.assertEqual((gemini["description"], gemini["tips"]),
                         ("Popis od manažera.", "Nahrajte zvuk a požádejte o přepis."))
        self.assertEqual(list(changes["edited"]["Gemini"]), ["description"])
        self.assertEqual(changes["resolved_gaps"], [])  # the description gap stays open
        text = review.report(changes, data, dry_run=False)
        self.assertIn(f"{review_report.EDITED}\n"
                      "- Gemini · popis: AI asistent Googlu, který přepisuje i nahrávky řeči.\n"
                      "  Důvod: Gemini přepisuje nahrávky.", text)
        self.assertLess(text.index("- Gemini · tipy"), text.index(review_report.EDITED))

    def test_an_edit_restored_to_its_old_value_during_the_run_is_kept(self):
        # The review collected the catalog before the manager touched Gemini, so the flags it read
        # do not protect the description. The manager then edits it and puts the old text back: the
        # value matches what the agent saw, but a person has saved it, so the write must not happen.
        gemini = self.tools["Gemini"]
        changes = review.merge([review.validate({"updates": [self.update()], "new_tools": [],
                                                 "resolved_gaps": [self.gap_id]}, self.data)], self.data)
        self.assertIn("Gemini", changes["updates"])  # not held at collection time
        self.db.save_tool("manager1", {**gemini, "description": "Dočasně jinak."}, gemini["id"])
        self.db.save_tool("manager1", gemini, gemini["id"])  # restored
        review.apply(self.db, changes, self.data)
        after = next(tool for tool in self.db.catalog() if tool["name"] == "Gemini")
        self.assertEqual(after["description"], gemini["description"])
        self.assertEqual(changes["updates"], {})
        self.assertEqual(changes["skipped"], ["Gemini · popis"])
        self.assertEqual(changes["resolved_gaps"], [])  # its gap stays open
        self.assertIn(f"{review_report.SKIPPED}\n- Gemini · popis", review.report(changes, self.data, dry_run=False))

    def test_targeted_updates_refuse_name_licence_and_invalid_values(self):
        tool_id = self.tools["Gemini"]["id"]
        for field, value in (("company_license", "Ano"), ("name", "X"), ("pricing", "Zdarma"),
                             ("website", "http://x.cz")):
            with self.subTest(field), self.assertRaises(ValueError):
                self.db.update_tool_fields("admin", tool_id, {field: (self.tools["Gemini"][field], value)})
        with self.assertRaises(PermissionError):
            self.db.update_tool_fields("applicant1", tool_id, {"tips": (self.tools["Gemini"]["tips"], "x")})

    def test_agent_failures_are_reported_and_the_other_batches_still_count(self):
        calls = iter([subprocess.CalledProcessError(1, "codex", stderr="Not logged in"),
                      {"updates": [self.update()], "new_tools": [], "resolved_gaps": []}])

        def agent(payload, timeout):
            result = next(calls, {"updates": [], "new_tools": [], "resolved_gaps": []})
            if isinstance(result, Exception):
                raise result
            return result

        with patch.dict(review.AGENTS, {"codex": agent}), patch("builtins.print"):
            self.assertEqual(review.main(["--secrets", "", "--batch", "40"], store=self.db), 0)
        run = self.db.rows("SELECT answer FROM activity WHERE kind = 'catalog_review'")[0]["answer"]
        self.assertIn("CalledProcessError: Not logged in", run)
        self.assertIn("Gemini · popis", run)

    def test_codex_runs_read_only_with_live_search_and_a_schema(self):
        def fake_run(command, **kwargs):
            folder = Path(command[command.index("-C") + 1])
            sent = json.loads((folder / "input.json").read_text(encoding="utf-8"))
            self.assertNotIn("company_license", json.dumps(sent))
            with open(command[command.index("-o") + 1], "w", encoding="utf-8") as file:
                json.dump({"updates": [], "new_tools": [], "resolved_gaps": []}, file)
            return subprocess.CompletedProcess(command, 0)

        login_env = {"PATH": os.defpath, "HOME": "/runner", "CODEX_HOME": "/runner/catalog-codex"}
        parent_env = {**login_env, "DATABASE_URL": "private-db", "OPENAI_API_KEY": "private-api",
                      "GROQ_API_KEY": "private-groq", "SMTP_PASSWORD": "private-smtp", "EXTRA_TOKEN": "private-token"}
        with patch.dict(os.environ, parent_env, clear=True), patch("subprocess.run", side_effect=fake_run) as run:
            self.assertEqual(review.run_codex(next(review.batches(self.data, 5)), 60)["updates"], [])
            self.assertEqual(os.environ["DATABASE_URL"], "private-db")
        command = run.call_args.args[0]
        self.assertEqual(run.call_args.kwargs["env"], login_env)
        self.assertEqual(run.call_args.kwargs["cwd"], Path(command[command.index("-C") + 1]))
        self.assertEqual(command[:2], ["codex", "exec"])
        for flag in (["--sandbox", "read-only"], ["-c", 'approval_policy="never"'], ["-c", 'web_search="live"']):
            self.assertIn(flag, [command[i:i + 2] for i in range(len(command) - 1)])
        self.assertIn("--output-schema", command)


if __name__ == "__main__":
    unittest.main()
