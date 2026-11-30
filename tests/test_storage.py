"""Storage behaviour, run against SQLite and, when configured, PostgreSQL."""
import threading
import time
import unittest
from unittest.mock import patch

from ai_tool_hub.data_files import DATA_DIR, read_json, read_tsv
from ai_tool_hub.review_report import SKIPPED
from ai_tool_hub.constants import (CATEGORIES, FIELDS, FREE_PLAN, LICENSE_AVAILABLE, LICENSE_UNAVAILABLE, PAID_PLAN, REQUEST_APPROVED, REQUEST_PENDING,
                                   REQUEST_REJECTED, UNVERIFIED, other_categories, tool_categories)
from ai_tool_hub import storage
from ai_tool_hub.storage import (ALREADY_LICENSED, DUPLICATE_PENDING, EARLIER_MIGRATIONS, MIGRATIONS, SCHEMA_REVISION,
                                 TABLES, uid)
from tests.db_fixtures import TEST_DATABASE_URL, PostgresCase, SQLiteCase

APPLICANT, MANAGER, OTHER_MANAGER = "applicant1", "manager1", "manager2"


class StorageTests:
    """Mixed into a database case that provides self.db."""

    def setUp(self):
        super().setUp()
        self.tool = self.db.catalog()[0]

    def submit(self, request_id=None, applicant=APPLICANT, tool_id=None, **answers):
        answers = {"purpose": "Týdenní reporting", "frequency": "Denně", **answers}
        return self.db.add_request(applicant, request_id or uid(), tool_id or self.tool["id"], **answers)

    def recorded_migrations(self):
        return {row["id"] for row in self.db.rows("SELECT id FROM schema_migrations")}

    def make_earlier_database(self):
        """A database of the app before base-2: its migrations recorded and one tool of its own."""
        for table in TABLES:
            self.drop(table)
        self.db.write("CREATE TABLE schema_migrations (id TEXT PRIMARY KEY)")
        for migration_id in EARLIER_MIGRATIONS:
            self.db.write("INSERT INTO schema_migrations VALUES (?)", (migration_id,))
        self.db.write("CREATE TABLE tools (id TEXT PRIMARY KEY, name TEXT)")
        self.db.write("INSERT INTO tools (id, name) VALUES ('old', 'Old tool')")

    def drop(self, table):
        self.db.write(f"DROP TABLE IF EXISTS {table}" + (" CASCADE" if self.db.url else ""))

    def test_fresh_database_has_the_sample_catalog(self):
        self.db.init()  # idempotent
        catalog = self.db.catalog()
        self.assertEqual(len(catalog), 75)
        names = {tool["name"] for tool in catalog}
        self.assertTrue({"Codex", "Claude Code", "Devin Desktop", "Mistral Vibe", "GPT Image", "Gemini", "Microsoft 365 Copilot"} <= names)
        self.assertTrue({"Sora", "DALL·E", "Windsurf", "Mem", "Canva Magic Studio"}.isdisjoint(names))
        licensed = {tool["name"] for tool in catalog if tool["company_license"] == LICENSE_AVAILABLE}
        self.assertEqual(licensed, {tool["name"] for tool in read_json("catalog/catalog_seed.json")
                                    if tool["company_license"] == LICENSE_AVAILABLE})
        self.assertEqual({tool["company_license"] for tool in catalog if tool["name"] not in licensed},
                         {LICENSE_UNAVAILABLE})
        self.assertTrue(all(tool["price"] and tool["pricing"] != UNVERIFIED
                            for tool in catalog if tool["name"] in licensed))
        self.assertNotIn(UNVERIFIED, {tool["pricing"] for tool in catalog})
        self.assertTrue({"Lokální LLM", "Whisper", "LangChain", "Ollama"}
                        <= {tool["name"] for tool in catalog if tool["pricing"] == FREE_PLAN})
        self.assertEqual(next(tool for tool in catalog if tool["name"] == "Midjourney")["pricing"], PAID_PLAN)
        self.assertEqual(self.recorded_migrations(), {*EARLIER_MIGRATIONS, *(m for m, _ in MIGRATIONS)})
        self.assertEqual(SCHEMA_REVISION, MIGRATIONS[-1][0])

    def test_sample_catalog_content_and_categories(self):
        catalog = self.db.catalog()
        self.assertTrue(all(tool["description"] and tool["tips"] and tool["limits"] for tool in catalog))
        self.assertEqual({tool["category"] for tool in catalog}, set(CATEGORIES))
        tools = {tool["name"]: tool for tool in catalog}
        self.assertEqual(tool_categories(tools["Codex"]), ["Programování", "AI asistenti"])
        self.assertEqual(tools["Microsoft 365 Copilot"]["other_categories"],
                         "Prezentace; Produktivita a automatizace")  # stored in catalog order

    def test_other_categories_reach_an_earlier_database(self):
        """A database made before further categories: the old category name, no further categories yet,
        and one set in the app meanwhile, which the migration keeps."""
        claude, codex = (next(t for t in self.db.catalog() if t["name"] == name) for name in ("Claude", "Codex"))
        self.db.write("UPDATE tools SET other_categories = ''")
        self.db.write("UPDATE tools SET category = ? WHERE category = ?",
                      ("Jazykové modely a lokální provoz", "Jazykové modely"))
        self.db.save_tool("admin", {**codex, "other_categories": ["Vývoj AI aplikací"]}, codex["id"])
        self.db.write("DELETE FROM schema_migrations WHERE id = 'other-categories'")
        self.db.init()
        tools = {tool["name"]: tool for tool in self.db.catalog()}
        self.assertEqual(tools["Ollama"]["category"], "Jazykové modely")
        self.assertEqual(tool_categories(tools["Claude"]), ["AI asistenti", "Jazykové modely"])
        self.assertEqual(tools["Codex"]["other_categories"], "Vývoj AI aplikací")  # the edit made in the app
        self.assertEqual(claude["id"], tools["Claude"]["id"])

    def test_other_categories_are_stored_in_catalog_order_without_duplicates(self):
        tool = next(t for t in self.db.catalog() if t["name"] == "Gamma")
        self.db.save_tool("admin", {**tool, "other_categories": ["Video", "AI asistenti", "Video", ""]}, tool["id"])
        saved = next(t for t in self.db.catalog() if t["name"] == "Gamma")
        self.assertEqual(saved["other_categories"], "AI asistenti; Video")
        self.assertEqual(other_categories({**saved, "category": "Video"}), ["AI asistenti"])  # not the main one

    def test_an_earlier_schema_is_replaced_once(self):
        # The schema before November 2026 (a migrations table), and one with the old base-1 to website-5.
        for setup in ("legacy", "base-1"):
            with self.subTest(setup=setup):
                for table in TABLES:
                    self.drop(table)
                if setup == "legacy":
                    self.db.write("CREATE TABLE migrations (id TEXT PRIMARY KEY)")
                    self.db.write("CREATE TABLE intent_rules (phrase TEXT PRIMARY KEY)")
                    self.db.write("CREATE TABLE tools (id TEXT PRIMARY KEY, name TEXT)")
                else:
                    self.db.write("CREATE TABLE schema_migrations (id TEXT PRIMARY KEY)")
                    for old in ("base-1", "catalog-content-2", "website-5"):
                        self.db.write("INSERT INTO schema_migrations VALUES (?)", (old,))
                    self.db.write("CREATE TABLE tools (id TEXT PRIMARY KEY, name TEXT, category TEXT)")
                self.db.write("INSERT INTO tools (id, name) VALUES ('old', 'Old tool')")
                self.db.init()
                self.assertEqual(len(self.db.catalog()), 75)
                self.assertNotIn("Old tool", {tool["name"] for tool in self.db.catalog()})
                self.assertEqual(self.recorded_migrations(), {*EARLIER_MIGRATIONS, *(m for m, _ in MIGRATIONS)})
                for legacy in ("migrations", "intent_rules"):
                    with self.assertRaises(Exception):
                        self.db.rows(f"SELECT * FROM {legacy}")

    def test_model_names_are_added_to_descriptions_without_touching_other_data(self):
        sentences = dict((name, sentence) for name, (sentence,) in read_tsv("catalog/model_descriptions.tsv"))
        claude = next(t for t in self.db.catalog() if t["name"] == "Claude")
        self.assertTrue(claude["description"].endswith(sentences["Claude"]))
        # A database from before model-names-3, with an edit and a request made in the app.
        self.db.write("DELETE FROM schema_migrations WHERE id = 'model-names-3'")
        self.db.write("UPDATE tools SET description = 'Upraveno v aplikaci.' WHERE id = ?", (claude["id"],))
        self.submit(tool_id=claude["id"])
        for _ in range(2):  # a second start changes nothing
            self.db.init()
        claude = next(t for t in self.db.catalog() if t["name"] == "Claude")
        self.assertEqual(claude["description"], f"Upraveno v aplikaci. {sentences['Claude']}")
        self.assertEqual(len(self.db.own_requests(APPLICANT)), 1)
        self.assertEqual(len(self.db.catalog()), 75)

    def test_approved_review_changes_reach_existing_databases_once(self):
        review = read_json("catalog/approved/2026-11-29.json")
        reports = lambda: self.db.rows("SELECT answer FROM activity WHERE kind = 'catalog_review'")
        self.assertEqual(reports(), [])  # a new database has the changes in its sample catalog and no report
        # The production database before this migration: the review saved its first two changes, an editor
        # changed Bolt.new meanwhile, and an applicant asked for NotebookLM.
        notebook = next(t for t in self.db.catalog() if t["name"] == "Gemini Notebook")
        for change in review["changes"]:
            if not change.get("applied_during_review"):
                self.db.write(f"UPDATE tools SET {change['field']} = ? WHERE id = ? OR name = ?",
                              (change["before"], notebook["id"] if change["tool"] == "NotebookLM" else "", change["tool"]))
        self.db.write("UPDATE tools SET price = 'Upraveno v aplikaci.' WHERE name = 'Bolt.new'")
        self.submit(tool_id=notebook["id"])
        self.db.write("DELETE FROM schema_migrations WHERE id = ?", (review["id"],))
        for _ in range(2):  # a second start changes nothing
            self.db.init()
        tools = {t["name"]: t for t in self.db.catalog()}
        self.assertNotIn("NotebookLM", tools)
        self.assertEqual(tools["Gemini Notebook"]["id"], notebook["id"])  # renamed, so the request stays with it
        for change in review["changes"]:
            if change["tool"] != "Bolt.new":
                name = "Gemini Notebook" if change["tool"] == "NotebookLM" else change["tool"]
                self.assertEqual(tools[name][change["field"]], change["after"], (name, change["field"]))
        self.assertEqual(tools["Bolt.new"]["price"], "Upraveno v aplikaci.")
        self.assertEqual(len(self.db.own_requests(APPLICANT)), 1)
        (text,) = [row["answer"] for row in reports()]
        self.assertIn("Dotazy v chatu se nečetly, otevřených mezer: 0, nástrojů v katalogu: 75", text)
        self.assertIn("- Adobe Firefly · licenční model: Freemium", text)  # saved during the review, still listed
        self.assertIn("- Gemini Notebook · název: Gemini Notebook", text)
        self.assertTrue(text.endswith(f"{SKIPPED}\n- Bolt.new · cena"))

    def test_every_approved_review_file_is_wired_in_and_applies_safely(self):
        """Each nightly review approved by a person lands as a JSON file in data/catalog/approved/ plus one
        migration (see _approved_review). This test runs for every such file, so a new review PR needs no
        test of its own. Per file it checks that:
        - a migration with the file's id is registered, so the file is not silently ignored;
        - every change names a known field and an existing tool, has https sources and a reason, and its
          new value passes the same validation as an edit in the app;
        - on an existing database that still has the old values, the migration saves the new ones once,
          keeps a field a person edited meanwhile, and records exactly one report, also after a restart.
        The sample catalog must end up with the latest approved value of each field, so a new database
        starts where an upgraded one ends."""
        approved_dir = DATA_DIR / "catalog" / "approved"
        files = sorted(path.name for path in approved_dir.glob("*.json"))
        self.assertTrue(files)
        migration_ids = {migration_id for migration_id, _ in MIGRATIONS}
        latest = {}  # (tool, field) -> the value after the last review that changed it
        for file_name in files:
            review = read_json(f"catalog/approved/{file_name}")
            renamed = {c["tool"]: c["after"] for c in review["changes"] if c["field"] == "name"}
            for change in review["changes"]:
                latest[(renamed.get(change["tool"], change["tool"]), change["field"])] = change["after"]
        seed = {tool["name"]: tool for tool in read_json("catalog/catalog_seed.json")}
        for (tool, field), value in latest.items():
            self.assertEqual(seed[tool][field], value, f"sample catalog differs from the review: {tool} · {field}")

        for file_name in files:
            with self.subTest(file=file_name):
                review = read_json(f"catalog/approved/{file_name}")
                self.assertIn(review["id"], migration_ids, "add a migration for this file to MIGRATIONS")
                renamed = {c["tool"]: c["after"] for c in review["changes"] if c["field"] == "name"}
                for change in review["changes"]:
                    self.assertIn(change["field"], FIELDS)
                    self.assertIn(renamed.get(change["tool"], change["tool"]), seed)
                    self.assertTrue(change["reason"])
                    self.assertTrue(change["sources"])
                    self.assertTrue(all(source.startswith("https://") for source in change["sources"]))
                    storage.checked_tool_value(change["field"], change["after"])  # raises if invalid

                # An existing database from before this review: the fields that later reviews did not change
                # again still have their old value, except one that a person edited in the app meanwhile.
                # Renames and fields changed again later are left out: they need the full history, which the
                # test above for the first review covers.
                plain = [c for c in review["changes"] if c["field"] != "name"
                         and latest[(renamed.get(c["tool"], c["tool"]), c["field"])] == c["after"]]
                if not plain:
                    continue
                edited, *others = plain
                for change in plain:
                    value = "Upraveno v aplikaci." if change is edited else change["before"]
                    self.db.write(f"UPDATE tools SET {change['field']} = ? WHERE name = ?",
                                  (value, renamed.get(change["tool"], change["tool"])))
                self.db.write("DELETE FROM activity WHERE kind = 'catalog_review'")
                self.db.write("DELETE FROM schema_migrations WHERE id = ?", (review["id"],))
                for _ in range(2):  # a second start changes nothing and adds no second report
                    self.db.init()
                tools = {t["name"]: t for t in self.db.catalog()}
                edited_name = renamed.get(edited["tool"], edited["tool"])
                self.assertEqual(tools[edited_name][edited["field"]], "Upraveno v aplikaci.")
                for change in others:
                    name = renamed.get(change["tool"], change["tool"])
                    self.assertEqual(tools[name][change["field"]], change["after"], (name, change["field"]))
                reports = self.db.rows("SELECT answer FROM activity WHERE kind = 'catalog_review'")
                if others:
                    self.assertEqual(len(reports), 1)
                    self.assertIn(f"{SKIPPED}\n- {edited_name} · ", reports[0]["answer"])
                else:
                    self.assertEqual(reports, [])  # nothing was saved, so there is nothing to report

    def test_a_failed_reset_leaves_the_database_as_it_was(self):
        self.make_earlier_database()
        with patch.object(storage, "read_json", side_effect=OSError("seed unreadable")), self.assertRaises(OSError):
            self.db.init()
        self.assertEqual([row["name"] for row in self.db.rows("SELECT name FROM tools")], ["Old tool"])
        self.assertEqual(self.recorded_migrations(), set(EARLIER_MIGRATIONS))

    def test_simultaneous_starts_reset_only_once(self):
        self.make_earlier_database()
        runs = []

        def slow_base(store, conn):
            runs.append(1)
            time.sleep(0.5)  # the other start must wait for this one instead of deciding on its own
            storage._create_base(store, conn)

        with patch.object(storage, "MIGRATIONS", [(MIGRATIONS[0][0], slow_base)]):
            starts = [threading.Thread(target=self.db.init) for _ in range(2)]
            for start in starts:
                start.start()
            for start in starts:
                start.join()
        self.assertEqual(len(runs), 1)
        self.assertEqual(len(self.db.catalog()), 75)

    def test_a_current_database_keeps_its_data_on_every_start(self):
        tool = self.db.catalog()[0]
        self.db.save_tool("admin", {**tool, "tips": "Upraveno v aplikaci."}, tool["id"])
        self.submit(tool_id=tool["id"])
        self.db.init()
        self.assertEqual(next(t for t in self.db.catalog() if t["id"] == tool["id"])["tips"], "Upraveno v aplikaci.")
        self.assertEqual(len(self.db.own_requests(APPLICANT)), 1)

    def test_fields_a_person_saves_are_recorded_for_the_review(self):
        tool = next(t for t in self.db.catalog() if t["name"] == "Gamma")
        self.assertEqual(self.db.edited_fields()[tool["id"]], set())  # the sample catalog counts as not edited
        self.db.save_tool(MANAGER, {**tool, "tips": "Nový tip."}, tool["id"])
        self.db.save_tool(MANAGER, {**tool, "tips": "Nový tip.", "price": "10 USD"}, tool["id"])
        self.assertEqual(self.db.edited_fields()[tool["id"]], {"tips", "price"})
        self.db.save_tool("admin", {"name": "Ruční nástroj", "category": CATEGORIES[0], "tips": "Tip."})
        self.db.save_tool("admin", {"name": "Z kontroly", "category": CATEGORIES[0]}, by_person=False)
        ids = {t["name"]: t["id"] for t in self.db.catalog()}
        self.assertEqual(self.db.edited_fields()[ids["Ruční nástroj"]],
                         {"name", "category", "tips", "pricing", "company_license"})
        self.assertEqual(self.db.edited_fields()[ids["Z kontroly"]], set())
        self.assertNotIn("edited_fields", self.db.catalog()[0])  # not passed on to the chat

    def test_overlapping_saves_of_one_tool_keep_both_edit_markers(self):
        # Two managers save the same tool at the same time, one its tips, the other its price. A pause
        # right after the markers are read lets the saves overlap; without the row lock both would read
        # an empty list and the later write would drop the earlier marker.
        tool = next(t for t in self.db.catalog() if t["name"] == "Gamma")
        original_run, paused = self.db.run, threading.Event()

        def slow_run(conn, sql, args=()):
            cursor = original_run(conn, sql, args)
            if "edited_fields FROM tools WHERE id" in sql:
                paused.set()
                time.sleep(0.3)
            return cursor

        errors = []

        def save(**change):
            try:
                self.db.save_tool(MANAGER, {**tool, **change}, tool["id"])
            except Exception as exc:  # reported below, a thread cannot fail the test itself
                errors.append(exc)

        with patch.object(self.db, "run", slow_run):
            first = threading.Thread(target=save, kwargs={"tips": "Tip od prvního."})
            first.start()
            paused.wait(5)  # the first save has read the markers and is still in its transaction
            second = threading.Thread(target=save, kwargs={"price": "10 USD"})
            second.start()
            first.join(10)
            second.join(10)
        self.assertEqual(errors, [])
        self.assertTrue({"tips", "price"} <= self.db.edited_fields()[tool["id"]])

    def test_targeted_tool_updates_skip_fields_changed_meanwhile(self):
        tool = next(t for t in self.db.catalog() if t["name"] == "Gamma")
        self.db.save_tool("admin", {**tool, "limits": "Upraveno v aplikaci."}, tool["id"])
        saved = self.db.update_tool_fields("admin", tool["id"], {"tips": (tool["tips"], "Nový tip."),
                                                                 "limits": (tool["limits"], "Nové omezení.")})
        self.assertEqual(saved, ["tips"])
        now = next(t for t in self.db.catalog() if t["name"] == "Gamma")
        self.assertEqual((now["tips"], now["limits"], now["company_license"]),
                         ("Nový tip.", "Upraveno v aplikaci.", tool["company_license"]))

    def test_a_tool_name_another_tool_has_is_refused_with_a_message(self):
        gamma = next(t for t in self.db.catalog() if t["name"] == "Gamma")
        for tool_id in (gamma["id"], None):  # renaming a tool, adding one
            with self.subTest(tool_id=tool_id), self.assertRaises(ValueError) as refused:
                self.db.save_tool("admin", {**gamma, "name": "Canva"}, tool_id)
            self.assertEqual(str(refused.exception), storage.DUPLICATE_TOOL_NAME)
        self.assertEqual(next(t for t in self.db.catalog() if t["id"] == gamma["id"])["name"], "Gamma")

    def test_tool_fields_are_validated_on_every_save(self):
        tool = next(t for t in self.db.catalog() if t["name"] == "Gamma")
        invalid = [("name", " "), ("category", "Neexistující"), ("pricing", "Cokoli"), ("company_license", "Možná"),
                   *(("website", website) for website in
                     ("http://gamma.app", "javascript:alert(1)", "https://gamma.app/a b", "https://x.y/(z)")),
                   ("other_categories", "Video; Neexistující")]
        for field, value in invalid:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.db.save_tool("admin", {**tool, field: value}, tool["id"])
        for field, value in invalid[1:3] + invalid[4:]:
            with self.subTest(update=field, value=value), self.assertRaises(ValueError):
                self.db.update_tool_fields("admin", tool["id"], {field: (tool[field], value)})
        self.assertEqual(next(t for t in self.db.catalog() if t["name"] == "Gamma"), tool)
    def test_catalog_editing_permissions(self):
        for account in (APPLICANT, "unknown"):
            with self.assertRaises(PermissionError):
                self.db.save_tool(account, self.tool, self.tool["id"])
        with self.assertRaises(ValueError):
            self.db.save_tool(MANAGER, {**self.tool, "name": " "})
        with self.assertRaises(ValueError):
            self.db.save_tool(MANAGER, {**self.tool, "company_license": UNVERIFIED}, self.tool["id"])
        self.db.save_tool("admin", {"name": "Testovací nástroj", "category": CATEGORIES[0]})
        added = next(tool for tool in self.db.catalog() if tool["name"] == "Testovací nástroj")
        self.assertEqual(added["company_license"], LICENSE_UNAVAILABLE)
        self.db.save_tool(MANAGER, {**added, "company_license": LICENSE_AVAILABLE}, added["id"])
        self.assertEqual(next(t for t in self.db.catalog() if t["id"] == added["id"])["company_license"],
                         LICENSE_AVAILABLE)

    def test_request_answers_and_justification(self):
        for answers in ({"purpose": " "}, {"frequency": ""}, {"frequency": "Každou hodinu"}):
            with self.subTest(answers=answers), self.assertRaises(ValueError):
                self.submit(**answers)
        justification = self.submit(saving=" 2 hodiny týdně ", note="Pro tým\nmarketingu")
        self.assertEqual(justification, f"Nástroj: {self.tool['name']}\nČinnosti: Týdenní reporting\n"
                                        "Frekvence používání: Denně\nOdhad úspory času: 2 hodiny týdně\n"
                                        "Doplňující informace: Pro tým\nmarketingu")
        other = self.db.catalog()[1]
        self.assertEqual(self.submit(tool_id=other["id"]),
                         f"Nástroj: {other['name']}\nČinnosti: Týdenní reporting\nFrekvence používání: Denně")
        row = self.db.own_requests(APPLICANT)[-1]
        self.assertEqual((row["manager"], row["saving"], row["status"]), (MANAGER, "2 hodiny týdně", REQUEST_PENDING))

    def test_request_roles_and_queues(self):
        with self.assertRaises(PermissionError):
            self.db.add_request("admin", uid(), self.tool["id"], "Reporting", "Denně")
        with self.assertRaises(PermissionError):
            self.db.own_requests(MANAGER)
        self.submit()
        self.submit(applicant="applicant2")
        self.assertEqual([r["applicant"] for r in self.db.managed_requests(MANAGER)], [APPLICANT])
        self.assertEqual(len(self.db.managed_requests("admin")), 2)
        self.assertEqual((self.db.pending_count(MANAGER), self.db.pending_count("admin")), (1, 2))
        self.assertEqual(self.db.request_states(APPLICANT), (set(), {self.tool["id"]}))
        self.assertEqual(self.db.request_states(MANAGER), (set(), set()))

    def test_one_pending_request_per_tool_and_idempotent_retry(self):
        request_id = uid()
        self.assertTrue(self.submit(request_id))
        self.assertIsNone(self.submit(request_id))
        with self.assertRaisesRegex(ValueError, DUPLICATE_PENDING):
            self.submit()
        self.assertEqual(len(self.db.rows("SELECT id FROM activity WHERE kind = 'request'")), 1)
        self.db.decide(MANAGER, request_id, REQUEST_REJECTED, "Použijte týmový účet")
        self.assertTrue(self.submit())

    def test_no_new_request_after_approval_but_retries_stay_idempotent(self):
        request_id = uid()
        self.assertTrue(self.submit(request_id))
        self.db.decide(MANAGER, request_id, REQUEST_APPROVED)
        self.assertIsNone(self.submit(request_id))  # a retried submission of the same request
        with self.assertRaisesRegex(ValueError, ALREADY_LICENSED):
            self.submit()
        self.assertEqual(len(self.db.rows("SELECT id FROM requests")), 1)
        other = self.db.catalog()[1]["id"]
        self.assertTrue(self.submit(tool_id=other))  # other tools are unaffected

    def test_decisions(self):
        request_id = uid()
        self.submit(request_id)
        self.assertEqual(self.db.decide(OTHER_MANAGER, request_id, REQUEST_APPROVED), 0)
        with self.assertRaises(PermissionError):
            self.db.decide(APPLICANT, request_id, REQUEST_APPROVED)
        with self.assertRaises(ValueError):
            self.db.decide(MANAGER, request_id, REQUEST_REJECTED, " ")
        self.assertEqual(self.db.unseen_decisions(APPLICANT), 0)
        self.assertEqual(self.db.decide(MANAGER, request_id, REQUEST_REJECTED, "Zatím ne"), 1)
        self.assertEqual(self.db.decide("admin", request_id, REQUEST_APPROVED), 0)  # already decided
        row = self.db.own_requests(APPLICANT)[0]
        self.assertEqual((row["status"], row["decided_by"], row["decision_note"]),
                         (REQUEST_REJECTED, MANAGER, "Zatím ne"))
        self.assertTrue(row["decided_at"])
        self.assertEqual(self.db.unseen_decisions(APPLICANT), 1)
        self.db.mark_decisions_seen(APPLICANT)
        self.assertEqual(self.db.unseen_decisions(APPLICANT), 0)
        other = uid()
        self.submit(other, applicant="applicant2")
        self.assertEqual(self.db.decide("admin", other, REQUEST_APPROVED), 1)

    def test_concurrent_submissions_create_one_request(self):
        results, barrier = [], threading.Barrier(6)

        def submit(request_id):
            barrier.wait()
            try:
                results.append(bool(self.submit(request_id)))
            except ValueError:
                results.append("duplicate")

        threads = [threading.Thread(target=submit, args=(rid,)) for rid in ["same"] * 3 + [uid() for _ in range(3)]]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual((len(results), results.count(True)), (6, 1))
        self.assertEqual(len(self.db.rows("SELECT id FROM requests")), 1)
        self.assertEqual(len(self.db.rows("SELECT id FROM activity WHERE kind = 'request'")), 1)

    def chat_event(self, event_id="q", account=APPLICANT, created_at="2026-01-01T00:00:00+00:00", **values):
        columns = {"id": event_id, "created_at": created_at, "kind": "chat", "account": account,
                   "question": "Co dělá Codex?", "answer": "Pomáhá s kódem.", "outcome": "answered", **values}
        self.db.write(f"INSERT INTO activity ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                      tuple(columns.values()))

    def test_ratings_and_feedback(self):
        self.chat_event()
        self.chat_event("failed", outcome="error")
        self.assertEqual(self.db.rate("applicant2", "q", 1), 0)
        self.assertEqual(self.db.rate(APPLICANT, "failed", 1), 0)
        with self.assertRaises(ValueError):
            self.db.rate(APPLICANT, "q", 2)
        self.assertEqual(self.db.rate(APPLICANT, "q", 1), 1)
        self.assertFalse(self.db.save_feedback("applicant2", "q", "Cizí"))
        self.assertFalse(self.db.save_feedback(APPLICANT, "failed", "Chyba"))
        with self.assertRaises(ValueError):
            self.db.save_feedback(APPLICANT, "q", " ")
        self.assertEqual(self.db.rows("SELECT vote FROM activity WHERE id = 'q'")[0]["vote"], 1)  # unchanged
        self.assertTrue(self.db.save_feedback(APPLICANT, "q", "První zpráva"))
        self.assertEqual(self.db.rows("SELECT vote FROM activity WHERE id = 'q'")[0]["vote"], 0)  # with the message
        self.assertFalse(self.db.save_feedback(APPLICANT, "q", "Duplicita"))
        self.db.write("UPDATE activity SET feedback_delivery = 'failed' WHERE id = 'q'")
        self.assertTrue(self.db.save_feedback(APPLICANT, "q", "Opakování"))
        self.assertEqual(self.db.rows("SELECT feedback_text FROM activity WHERE id = 'q'")[0]["feedback_text"],
                         "Opakování")
        self.assertEqual([row["id"] for row in self.db.own_questions(APPLICANT)], ["q", "failed"])
        self.assertEqual(self.db.own_questions(MANAGER), [])

    def test_sent_questions_are_answered_once_by_the_manager_or_the_administrator(self):
        self.chat_event("q1", feedback_text="Proč?")
        self.chat_event("q2", account="applicant2", created_at="2026-01-02T00:00:00+00:00", feedback_text="A co?")
        self.chat_event("plain")  # no question sent
        self.assertEqual([row["id"] for row in self.db.sent_questions(MANAGER)], ["q1"])  # their applicant only
        self.assertEqual([row["id"] for row in self.db.sent_questions("admin")], ["q2", "q1"])
        self.assertEqual((self.db.open_question_count(MANAGER), self.db.open_question_count("admin")), (1, 2))
        with self.assertRaises(PermissionError):
            self.db.sent_questions(APPLICANT)
        with self.assertRaises(ValueError):
            self.db.answer_question(MANAGER, "q1", " ")
        self.assertFalse(self.db.answer_question(MANAGER, "q2", "Cizí dotaz."))  # another manager's applicant
        self.assertTrue(self.db.answer_question(MANAGER, "q1", "Protože."))
        self.assertFalse(self.db.answer_question("admin", "q1", "Podruhé."))  # answered once
        self.assertEqual(self.db.unseen_answers(APPLICANT), 1)
        row = next(row for row in self.db.own_questions(APPLICANT) if row["id"] == "q1")
        self.assertEqual((row["feedback_answer"], row["feedback_answered_by"], row["feedback_answer_seen"]),
                         ("Protože.", MANAGER, 0))
        shown = [row["id"] for row in self.db.own_questions(APPLICANT) if row["feedback_answer"]]
        self.chat_event("q3", created_at="2026-01-03T00:00:00+00:00", feedback_text="A ještě?")
        self.assertTrue(self.db.answer_question(MANAGER, "q3", "Odpověď mezitím."))  # after the page read the rows
        self.db.mark_answers_seen(APPLICANT, shown)
        self.assertEqual(self.db.unseen_answers(APPLICANT), 1)  # the answer not shown stays new
        self.db.mark_answers_seen(APPLICANT, ["q3"])
        self.assertEqual(self.db.unseen_answers(APPLICANT), 0)
        self.assertEqual([row["id"] for row in self.db.sent_questions("admin")], ["q2", "q3", "q1"])  # open first
        self.assertTrue(self.db.answer_question("admin", "q2", "Odpověď."))

    def test_the_history_reset_keeps_the_catalog_and_the_review_runs(self):
        tool = self.db.catalog()[0]
        self.chat_event("q1", feedback_text="Proč?")
        self.db.log_gaps("Proč?", "missing", [{"tool_id": tool["id"], "missing_fields": ["price"]}], "q1")
        self.db.add_request(APPLICANT, "r1", tool["id"], "Práce", "Denně")
        self.db.write("""INSERT INTO activity (id, created_at, kind, account, answer, outcome)
            VALUES ('run1', '2026-01-01', 'catalog_review', 'catalog-review', 'Zpráva', 'applied')""")
        session = self.db.create_browser_session(APPLICANT, "hash")
        self.db.write("DELETE FROM schema_migrations WHERE id = 'reset-history-2026-11-29'")
        self.db.init()
        self.assertEqual((self.db.rows("SELECT id FROM gaps"), self.db.rows("SELECT id FROM requests")), ([], []))
        self.assertEqual([row["id"] for row in self.db.rows("SELECT id FROM activity")], ["run1"])
        self.assertEqual(len(self.db.catalog()), 75)
        self.assertEqual(self.db.browser_session(session)["account"], APPLICANT)
        self.db.init()  # recorded: it runs once
        self.chat_event("q2")
        self.db.init()
        self.assertEqual(len(self.db.rows("SELECT id FROM activity WHERE kind = 'chat'")), 1)

    def test_answer_columns_reach_an_earlier_database(self):
        for column in storage.FEEDBACK_ANSWER_COLUMNS:  # a database made before the answers
            self.db.write(f"ALTER TABLE activity DROP COLUMN {column}")
        self.db.write("DELETE FROM schema_migrations WHERE id = 'feedback-answers'")
        self.db.init()
        self.chat_event("q1", feedback_text="Proč?")
        self.assertTrue(self.db.answer_question("admin", "q1", "Protože."))

    def test_model_calls_today(self):
        self.chat_event("today", created_at="2999-01-01T00:00:00+00:00", model_call=1)
        self.chat_event("old", created_at="2000-01-01T00:00:00+00:00", model_call=1)
        self.chat_event("fixed", created_at="2999-01-01T00:00:00+00:00")
        self.assertEqual(self.db.model_calls_today(APPLICANT), 1)
        self.assertEqual(self.db.model_calls_today("applicant2"), 0)

    def test_gaps(self):
        self.db.log_gaps("Kolik stojí Codex?", "missing",
                         [{"tool_id": self.tool["id"], "missing_fields": ["price", "limits"], "attributes": {}},
                          {"missing_fields": []}])
        gaps = self.db.rows("SELECT id, field FROM gaps ORDER BY field")
        self.assertEqual([gap["field"] for gap in gaps], ["", "limits", "price"])
        self.db.resolve_gaps([gap["id"] for gap in gaps[:2]])
        self.assertEqual([gap["field"] for gap in self.db.rows("SELECT field FROM gaps WHERE resolved = 0")], ["price"])

    def test_gaps_show_the_chatbots_answer_also_for_earlier_gaps(self):
        event = self.db.start_chat(APPLICANT, "c1", "Kolik stojí Codex?")
        self.db.finish_chat(event, "missing", "Katalog cenu Codexu neuvádí.", "model")
        gap = {"tool_id": self.tool["id"], "missing_fields": ["price"]}
        self.db.log_gaps("Kolik stojí Codex?", "missing", [gap], event)
        self.assertEqual([row["answer"] for row in self.db.open_gaps()], ["Katalog cenu Codexu neuvádí."])
        # Gaps recorded before they kept their chat event get it from the same question and outcome.
        self.db.write("UPDATE gaps SET event_id = NULL")
        self.db.log_gaps("Otázka bez události", "unclear", [{"missing_fields": []}])
        self.db.write("DELETE FROM schema_migrations WHERE id = 'gap-events'")
        self.db.init()
        answers = {row["question"]: row["answer"] for row in self.db.open_gaps()}
        self.assertEqual(answers, {"Kolik stojí Codex?": "Katalog cenu Codexu neuvádí.",
                                   "Otázka bez události": None})

    def test_a_repeated_earlier_question_is_not_linked_to_a_guessed_answer(self):
        for conversation, answer in (("c1", "První odpověď."), ("c2", "Druhá odpověď.")):
            event = self.db.start_chat(APPLICANT, conversation, "Kolik stojí Codex?")
            self.db.finish_chat(event, "missing", answer, "model")
        gap = {"tool_id": self.tool["id"], "missing_fields": ["price"]}
        for _ in range(2):
            self.db.log_gaps("Kolik stojí Codex?", "missing", [gap])
        self.db.write("DELETE FROM schema_migrations WHERE id = 'gap-events'")
        self.db.init()
        self.assertEqual([row["answer"] for row in self.db.open_gaps()], [None, None])

    def test_browser_sessions(self):
        token = self.db.create_browser_session(APPLICANT, "hash")
        self.assertEqual(self.db.browser_session(token), {"account": APPLICANT, "credential_version": "hash"})
        self.assertIsNone(self.db.browser_session("x" * 43))
        self.assertIsNone(self.db.browser_session(None))
        self.db.revoke_browser_session(token)
        self.assertIsNone(self.db.browser_session(token))


class SQLiteStorageTest(StorageTests, SQLiteCase):
    pass


class PostgresStorageTest(StorageTests, PostgresCase):
    def test_tables_are_closed_to_supabase_api_roles(self):
        security = {row["relname"]: row["relrowsecurity"] for row in self.db.rows(
            "SELECT relname, relrowsecurity FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace")}
        self.assertEqual(set(security), set(TABLES))
        self.assertTrue(all(security.values()))

    def test_a_submission_waits_for_an_open_transaction_on_the_same_tool(self):
        import psycopg
        holder = psycopg.connect(TEST_DATABASE_URL)
        holder.execute("""INSERT INTO requests (id, tool_id, applicant, manager, created_at, purpose, frequency,
            justification, status) VALUES ('first', %s, %s, %s, '2026', 'Reporting', 'Denně', 'x', %s)""",
                       (self.tool["id"], APPLICANT, MANAGER, REQUEST_PENDING))
        outcome = {}

        def second():
            try:
                outcome["result"] = self.submit("second")
            except ValueError as exc:
                outcome["error"] = str(exc)

        thread = threading.Thread(target=second)
        thread.start()
        thread.join(1.5)
        self.assertTrue(thread.is_alive(), "the second insert should wait for the first transaction")
        holder.commit()
        holder.close()
        thread.join(10)
        self.assertEqual(outcome, {"error": DUPLICATE_PENDING})

    def test_a_submission_waits_for_a_decision_in_progress(self):
        import psycopg
        request_id = uid()
        self.submit(request_id)
        holder = psycopg.connect(TEST_DATABASE_URL)
        holder.execute("UPDATE requests SET status = %s WHERE id = %s", (REQUEST_APPROVED, request_id))
        outcome = {}

        def second():
            try:
                outcome["result"] = self.submit()
            except ValueError as exc:
                outcome["error"] = str(exc)

        thread = threading.Thread(target=second)
        thread.start()
        thread.join(1.5)
        self.assertTrue(thread.is_alive(), "the submission should wait for the decision")
        holder.commit()
        holder.close()
        thread.join(10)
        self.assertEqual(outcome, {"error": ALREADY_LICENSED})

    def overlapping(self, first, second, pause_sql):
        """Run first(), paused at the statement containing pause_sql until second() finishes or
        1.5 s pass, while second() runs in another thread. Returns both outcomes."""
        run, outcomes, done = self.db.run, {}, threading.Event()

        def paused_run(conn, sql, args=()):
            if threading.current_thread().name == "first" and pause_sql in sql:
                done.wait(1.5)
            return run(conn, sql, args)

        def call(name, submit):
            try:
                outcomes[name] = submit()
            except ValueError as exc:
                outcomes[name] = str(exc)
            finally:
                if name == "second":
                    done.set()

        with patch.object(self.db, "run", paused_run):
            threads = [threading.Thread(target=call, args=("first", first), name="first"),
                       threading.Thread(target=call, args=("second", second), name="second")]
            threads[0].start()
            time.sleep(0.3)
            threads[1].start()
            for thread in threads:
                thread.join(15)
        return outcomes

    def test_a_submission_cannot_slip_in_before_another_inserts(self):
        # The first session found no request and is about to insert; the second must wait,
        # otherwise it could insert and be approved before the first inserts its own request.
        outcomes = self.overlapping(lambda: self.submit("a"), lambda: self.submit("b"), "INSERT INTO requests")
        self.assertTrue(outcomes["first"])
        self.assertEqual(outcomes["second"], DUPLICATE_PENDING)
        self.db.decide(MANAGER, "a", REQUEST_APPROVED)
        self.assertEqual([row["id"] for row in self.db.rows("SELECT id FROM requests")], ["a"])

    def test_a_retry_overlapping_the_original_insert_stays_idempotent(self):
        # The retry looked up its ID and is about to check statuses while the original commits.
        outcomes = self.overlapping(lambda: self.submit("same"), lambda: self.submit("same"), "status IN")
        saved = [value for value in outcomes.values() if value]
        self.assertEqual(len(saved), 1)  # one saves; the other is recognised as the same request
        self.assertTrue(saved[0].startswith("Nástroj: "), saved[0])
        self.assertIn(None, outcomes.values())
        self.assertEqual(len(self.db.rows("SELECT id FROM requests")), 1)

    def round_trips(self, action, idle_check=False):
        """Requests the app sends to the server for action(): each simple Query or Sync waits for a reply."""
        import os
        import tempfile

        import psycopg_pool

        from ai_tool_hub import storage
        from tests.db_fixtures import close_pools
        from psycopg import pq
        log = tempfile.NamedTemporaryFile(delete=False)
        log.close()

        def trace(conn):
            conn.pgconn.trace(os.open(log.name, os.O_WRONLY | os.O_APPEND))
            conn.pgconn.set_trace_flags(pq.Trace.SUPPRESS_TIMESTAMPS)

        class TracedPool(psycopg_pool.ConnectionPool):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **{**kwargs, "configure": trace})

        close_pools()
        with patch.object(psycopg_pool, "ConnectionPool", TracedPool):
            self.db.rows("SELECT 1 AS one")  # opens the pool and a connection
        open(log.name, "w").close()
        with patch.object(storage, "CHECK_AFTER_IDLE", -1 if idle_check else 3600):
            action()
        lines = open(log.name).read().splitlines()
        os.unlink(log.name)
        return sum(line.startswith("F") and line.split("\t")[2] in ("Query", "Sync") for line in lines)

    def test_a_read_or_a_single_write_is_one_round_trip(self):
        tool_id = self.db.catalog()[0]["id"]
        self.assertEqual(self.round_trips(lambda: self.db.rows("SELECT * FROM tools WHERE id = ?", (tool_id,))), 1)
        self.assertEqual(self.round_trips(lambda: self.db.write("UPDATE tools SET tips = ? WHERE id = ?",
                                                                ("Nový tip.", tool_id))), 1)
        # A connection idle for a while is checked first; several statements stay one transaction.
        self.assertEqual(self.round_trips(lambda: self.db.rows("SELECT 1 AS one"), idle_check=True), 2)

        def two_statements():
            with self.db.connection() as conn:
                self.db.run(conn, "SELECT 1 AS one")
                self.db.run(conn, "SELECT 2 AS two")
        self.assertEqual(self.round_trips(two_statements), 4)  # BEGIN, two statements, COMMIT

    def test_a_transaction_still_rolls_back_as_a_whole(self):
        tool = self.db.catalog()[0]
        with self.assertRaises(RuntimeError):
            with self.db.connection() as conn:
                self.db.run(conn, "UPDATE tools SET tips = 'Rozepsáno.' WHERE id = ?", (tool["id"],))
                raise RuntimeError("stop")
        self.assertEqual(self.db.rows("SELECT tips FROM tools WHERE id = ?", (tool["id"],))[0]["tips"], tool["tips"])

    def test_a_read_survives_a_connection_dropped_by_the_server(self):
        import psycopg
        from ai_tool_hub.storage import _pool
        self.db.rows("SELECT 1 AS one")
        with _pool(TEST_DATABASE_URL).connection() as conn:
            pid = conn.info.backend_pid
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        self.assertEqual(self.db.rows("SELECT 7 AS seven"), [{"seven": 7}])

    def test_a_read_is_repeated_after_any_lost_session_error_only(self):
        import psycopg
        from psycopg import errors
        from ai_tool_hub.storage import Store
        original = Store.run
        for error in (errors.AdminShutdown("terminating connection"), errors.IdleSessionTimeout("idle timeout"),
                      psycopg.OperationalError("server closed the connection unexpectedly")):
            with self.subTest(type(error).__name__):
                failures = [error]

                def first_read_fails(store, conn, sql, args=()):
                    if failures:
                        raise failures.pop()
                    return original(store, conn, sql, args)

                with patch.object(Store, "run", first_read_fails):
                    self.assertEqual(self.db.rows("SELECT 7 AS seven"), [{"seven": 7}])
        failures = [errors.UndefinedTable("no such table")]  # a real error is not repeated

        def bad_query(store, conn, sql, args=()):
            failures.append(sql)
            raise errors.UndefinedTable("no such table")

        with patch.object(Store, "run", bad_query), self.assertRaises(errors.UndefinedTable):
            self.db.rows("SELECT * FROM missing")
        self.assertEqual(len(failures), 2)  # the seeded error and exactly one call

    def test_pool_reuses_connections(self):
        from ai_tool_hub.storage import _POOLS
        for _ in range(20):
            self.db.rows("SELECT 1 AS one")
        self.assertLessEqual(_POOLS[TEST_DATABASE_URL].get_stats().get("connections_num", 0), 4)


if __name__ == "__main__":
    unittest.main()
