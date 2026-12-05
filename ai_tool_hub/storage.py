"""The database: the only module that reads and writes it. Holds the catalog, license requests,
chat activity, catalog gaps and browser sessions, on PostgreSQL when deployed and on a local
SQLite file otherwise, with one schema and one set of queries for both."""
import atexit
import json
import secrets
import sqlite3
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from ai_tool_hub.access import (ADMIN, APPLICANTS, APPROVERS, CATALOG_EDITORS, MANAGER_OF, digest, manager_for,
                               require)
from ai_tool_hub.constants import (CATEGORIES, CATEGORY_SEPARATOR, FIELDS, FREQUENCIES, LICENSE_GRANTED,
                                   LICENSE_OPTIONS, LICENSE_UNAVAILABLE, PRICING_OPTIONS, REQUEST_APPROVED,
                                   REQUEST_PENDING, REQUEST_REJECTED, REQUEST_WAITING, SEE_MY_LICENSES, UNVERIFIED,
                                   is_web_address)
from ai_tool_hub.data_files import read_json, read_tsv
from ai_tool_hub.review_report import FIELD_LABELS, REVIEWER, report

SESSION_HOURS = 12
DUPLICATE_PENDING = f"{REQUEST_WAITING.format('tento nástroj')} {SEE_MY_LICENSES}"
ALREADY_LICENSED = f"{LICENSE_GRANTED.format('tento nástroj')} {SEE_MY_LICENSES}"
# Values a catalog field must have, and what the editor is told otherwise.
TOOL_FIELD_OPTIONS = {"category": CATEGORIES, "pricing": PRICING_OPTIONS, "company_license": LICENSE_OPTIONS}
TOOL_FIELD_ERRORS = {
    "name": "Vyplňte název.", "category": "Vyberte kategorii z nabídky.",
    "other_categories": "Další kategorie vyberte z nabídky.",
    "pricing": "Vyberte licenční model z nabídky.", "company_license": "U firemní licence vyberte Ano nebo Ne.",
    "website": "Oficiální web zadejte jako úplnou adresu začínající https:// (bez mezer a závorek).",
}


def uid():
    return str(uuid.uuid4())


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def request_justification(tool_name, purpose, frequency, saving="", note=""):
    """Structured justification built from the applicant's own words, without rewording."""
    lines = [f"Nástroj: {tool_name}", f"Činnosti: {purpose}", f"Frekvence používání: {frequency}"]
    if saving:
        lines.append(f"Odhad úspory času: {saving}")
    if note:
        lines.append(f"Doplňující informace: {note}")
    return "\n".join(lines)


def prepare_request(tool_name, purpose, frequency, saving="", note=""):
    """Validate and clean the answers; return them with the justification."""
    purpose, frequency, saving, note = ((value or "").strip() for value in (purpose, frequency, saving, note))
    if not purpose:
        raise ValueError("Napište prosím, na jaké činnosti nástroj potřebujete.")
    if frequency not in FREQUENCIES:
        raise ValueError("Vyberte prosím, jak často budete nástroj používat.")
    answers = {"purpose": purpose, "frequency": frequency, "saving": saving, "note": note}
    return answers, request_justification(tool_name, **answers)


def checked_tool_value(field, value):
    """The trimmed value of a catalog field; ValueError when it is not allowed. Further categories
    are a list or separated text, stored as separated text in catalog order."""
    if field == "other_categories":
        names = value if isinstance(value, (list, tuple)) else (value or "").split(CATEGORY_SEPARATOR.strip())
        names = {name.strip() for name in names} - {""}
        if names - set(CATEGORIES):
            raise ValueError(TOOL_FIELD_ERRORS[field])
        return CATEGORY_SEPARATOR.join(category for category in CATEGORIES if category in names)
    value = (value or "").strip()
    options = TOOL_FIELD_OPTIONS.get(field)
    if ((field == "name" and not value) or (options and value not in options)
            or (field == "website" and value and not is_web_address(value))):
        raise ValueError(TOOL_FIELD_ERRORS[field])
    return value


# --- Schema -------------------------------------------------------------------------------

TOOL_COLUMNS = ", ".join(f"{key} TEXT NOT NULL DEFAULT ''" for key in FIELDS)

BASE_SCHEMA = [
    f"CREATE TABLE tools (id TEXT PRIMARY KEY, {TOOL_COLUMNS}, UNIQUE (name))",
    """CREATE TABLE requests (
        id TEXT PRIMARY KEY, tool_id TEXT NOT NULL REFERENCES tools(id),
        applicant TEXT NOT NULL, manager TEXT NOT NULL, created_at TEXT NOT NULL,
        purpose TEXT NOT NULL, frequency TEXT NOT NULL, saving TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '', justification TEXT NOT NULL, status TEXT NOT NULL,
        decided_by TEXT, decided_at TEXT, decision_note TEXT, decision_delivery TEXT,
        applicant_seen INTEGER NOT NULL DEFAULT 0)""",
    # The database enforces one pending request per applicant and tool, also for simultaneous submissions.
    f"""CREATE UNIQUE INDEX requests_one_pending ON requests (applicant, tool_id)
        WHERE status = '{REQUEST_PENDING}'""",
    """CREATE TABLE activity (
        id TEXT PRIMARY KEY, created_at TEXT NOT NULL, kind TEXT NOT NULL, account TEXT NOT NULL,
        conversation TEXT, question TEXT, answer TEXT, outcome TEXT, route TEXT, vote INTEGER,
        delivery TEXT, feedback_text TEXT, feedback_delivery TEXT,
        model_call INTEGER NOT NULL DEFAULT 0, feedback_answer TEXT, feedback_answered_by TEXT,
        feedback_answered_at TEXT, feedback_answer_seen INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE gaps (
        id TEXT PRIMARY KEY, created_at TEXT NOT NULL, question TEXT, reason TEXT,
        tool_id TEXT REFERENCES tools(id), mentioned TEXT, field TEXT, attributes TEXT,
        resolved INTEGER NOT NULL DEFAULT 0, event_id TEXT)""",
    """CREATE TABLE browser_sessions (
        token_hash TEXT PRIMARY KEY, account TEXT NOT NULL,
        credential_version TEXT NOT NULL, expires_at TEXT NOT NULL)""",
]
TABLES = ("tools", "requests", "activity", "gaps", "browser_sessions", "schema_migrations")
# Every table any earlier schema had, children before the tables they refer to.
DROPPED_ON_RESET = ("gaps", "requests", "activity", "browser_sessions", "tools", "schema_migrations",
                    "intent_rules", "migrations")
INSERT_TOOL = f"INSERT INTO tools (id, {', '.join(FIELDS)}) VALUES ({', '.join('?' * (len(FIELDS) + 1))})"


# The migrations of the earlier app versions. Their schema ended where base-2 starts, so recording them
# lets that version run on a database made by base-2: an app rollback needs no database restore.
EARLIER_MIGRATIONS = ("base-1", "catalog-content-2", "freemium-corrections-3", "binary-company-license-4",
                      "website-5")


def _create_base(store, conn):
    """The schema and the sample catalog from data/catalog/catalog_seed.json."""
    for statement in BASE_SCHEMA:
        conn.execute(statement)
    for tool in read_json("catalog/catalog_seed.json"):
        store.run(conn, INSERT_TOOL, (uid(), *(tool.get(key, "") for key in FIELDS)))
    for migration_id in EARLIER_MIGRATIONS:
        store.run(conn, "INSERT INTO schema_migrations VALUES (?) ON CONFLICT DO NOTHING", (migration_id,))


def _model_names_3(store, conn):
    """Add the sentence naming each AI assistant's models (data/catalog/model_descriptions.tsv) to its
    description, unless the description already has it. Everything else in the database stays."""
    for name, (sentence,) in read_tsv("catalog/model_descriptions.tsv"):
        row = store.run(conn, "SELECT id, description FROM tools WHERE name = ?", (name,)).fetchone()
        if row and sentence not in row["description"]:
            store.run(conn, "UPDATE tools SET description = ? WHERE id = ? AND description = ?",
                      (f"{row['description']} {sentence}".strip(), row["id"], row["description"]))


def _set_if_unchanged(store, conn, tool_id, field, expected, value):
    """Write one column of one tool only while it still has the value the caller read, so an edit made
    meanwhile is never undone. True when written."""
    cursor = store.run(conn, f"UPDATE tools SET {field} = ? WHERE id = ? AND {field} = ?", (value, tool_id, expected))
    return cursor.rowcount == 1


def _approved_review(file_name):
    """A migration that saves the catalog changes approved after a nightly review, from
    data/catalog/approved/<file_name>, and records the review's report in the activity view.

    Each change is saved only while the field still has its value from before the review; a field that
    already has the new value counts as done (saved during the review, or a new database whose sample
    catalog has it), and any other value is an edit made in the app, kept and reported as skipped. The
    report is recorded only when this database still needed some of the changes, so a new database gets
    no report of a review that never ran on it."""
    def migrate(store, conn):
        review = read_json(f"catalog/approved/{file_name}")
        ids = {row["name"]: row["id"] for row in store.run(conn, "SELECT id, name FROM tools").fetchall()}
        renamed = {change["tool"]: change["after"] for change in review["changes"] if change["field"] == "name"}
        updates, skipped, rejected, saved_now = {}, [], [], 0
        for change in review["changes"]:
            name, field = change["tool"], change["field"]
            shown = renamed.get(name, name)
            tool_id = ids.get(name) or ids.get(shown)
            row = store.run(conn, f"SELECT {field} FROM tools WHERE id = ?", (tool_id,)).fetchone() if tool_id else None
            current = row[field] if row else None
            what = f"{shown} · {FIELD_LABELS[field]}"
            if current == change["after"]:
                pass  # already saved
            elif current != change["before"] or (field == "name" and change["after"] in ids):
                skipped.append(what)
                continue
            else:
                try:
                    value = checked_tool_value(field, change["after"])
                except ValueError as exc:
                    rejected.append((what, str(exc)))
                    continue
                _set_if_unchanged(store, conn, tool_id, field, change["before"], value)
                saved_now += 1
            updates.setdefault(shown, {})[field] = (change["after"], change["sources"], change["reason"])
        if not saved_now:
            return
        text = report({"updates": updates, "new_tools": [], "resolved_gaps": [], "skipped": skipped,
                       "rejected": rejected},
                      {"questions": None, "gaps": [], "catalog": list(ids)}, dry_run=False, notes=review["notes"])
        store.run(conn, """INSERT INTO activity (id, created_at, kind, account, answer, outcome)
            VALUES (?, ?, 'catalog_review', ?, ?, 'applied') ON CONFLICT (id) DO NOTHING""",
                  (review["id"], review["reviewed_at"], REVIEWER, text))
    return migrate


def _gap_events(store, conn):
    """Link each unanswered question to its chat event, so the administrator sees the chatbot's answer.
    A database made before this migration gets the column (a new one has it from base-2), and its gaps
    are linked to the earlier chat event with the same question and outcome. When the same question was
    asked more than once, nothing shows which answer belongs to the gap, so its event stays empty."""
    if store.url:
        conn.execute("ALTER TABLE gaps ADD COLUMN IF NOT EXISTS event_id TEXT")
    elif "event_id" not in {row[1] for row in conn.execute("PRAGMA table_info(gaps)").fetchall()}:
        conn.execute("ALTER TABLE gaps ADD COLUMN event_id TEXT")
    matching = """FROM activity a WHERE a.kind = 'chat' AND a.question = gaps.question
        AND a.outcome = gaps.reason AND a.created_at <= gaps.created_at"""
    store.run(conn, f"""UPDATE gaps SET event_id = (SELECT MIN(a.id) {matching})
        WHERE event_id IS NULL AND (SELECT COUNT(*) {matching}) = 1""")


def _other_categories(store, conn):
    """Further categories for tools: the column (a database made before this migration gets it, a new
    one has it from base-2), "Jazykové modely a lokální provoz" renamed to "Jazykové modely", and the
    categories in data/catalog/other_categories.tsv for tools that have none yet."""
    if store.url:
        conn.execute("ALTER TABLE tools ADD COLUMN IF NOT EXISTS other_categories TEXT NOT NULL DEFAULT ''")
    elif "other_categories" not in {row[1] for row in conn.execute("PRAGMA table_info(tools)").fetchall()}:
        conn.execute("ALTER TABLE tools ADD COLUMN other_categories TEXT NOT NULL DEFAULT ''")
    store.run(conn, "UPDATE tools SET category = ? WHERE category = ?",
              ("Jazykové modely", "Jazykové modely a lokální provoz"))
    for name, categories in read_tsv("catalog/other_categories.tsv"):
        row = store.run(conn, "SELECT id, category FROM tools WHERE name = ?", (name,)).fetchone()
        if row:
            value = checked_tool_value("other_categories", [c for c in categories if c != row["category"]])
            _set_if_unchanged(store, conn, row["id"], "other_categories", "", value)


FEEDBACK_ANSWER_COLUMNS = {"feedback_answer": "TEXT", "feedback_answered_by": "TEXT", "feedback_answered_at": "TEXT",
                          "feedback_answer_seen": "INTEGER NOT NULL DEFAULT 0"}


def _feedback_answers(store, conn):
    """Columns for the answer a manager or the administrator gives to a question a user sent from the
    chat as not helpful. A database made before this migration gets them; a new one has them from base-2."""
    existing = (set() if store.url else {row[1] for row in conn.execute("PRAGMA table_info(activity)").fetchall()})
    for column, kind in FEEDBACK_ANSWER_COLUMNS.items():
        if store.url:
            conn.execute(f"ALTER TABLE activity ADD COLUMN IF NOT EXISTS {column} {kind}")
        elif column not in existing:
            conn.execute(f"ALTER TABLE activity ADD COLUMN {column} {kind}")


def _manual_edits(store, conn):
    """A column with the fields of each tool a person saved in the app, so the nightly review does not
    overwrite them. Tools saved before this migration count as not edited."""
    if store.url:
        conn.execute("ALTER TABLE tools ADD COLUMN IF NOT EXISTS edited_fields TEXT NOT NULL DEFAULT ''")
    elif "edited_fields" not in {row[1] for row in conn.execute("PRAGMA table_info(tools)").fetchall()}:
        conn.execute("ALTER TABLE tools ADD COLUMN edited_fields TEXT NOT NULL DEFAULT ''")


def _reset_history(store, conn):
    """Delete the test history before the app is handed over, as the owner approved: chat questions
    with their answers and sent questions, license requests, and unanswered questions. The catalog,
    the nightly review runs and the sign-in sessions stay."""
    for statement in ("DELETE FROM gaps", "DELETE FROM requests",
                      "DELETE FROM activity WHERE kind IN ('chat', 'request')"):
        conn.execute(statement)


# Each migration runs once per database, in this order; append new ones at the end. A database
# without base-2 recorded was made by an earlier schema and is reset (see Store.init). The changes
# approved after a nightly review are data (data/catalog/approved), so another approved review is one
# more file and one more line here.
MIGRATIONS = [("base-2", _create_base), ("model-names-3", _model_names_3),
              ("catalog-review-2026-11-29", _approved_review("2026-11-29.json")), ("gap-events", _gap_events),
              ("other-categories", _other_categories), ("feedback-answers", _feedback_answers),
              ("reset-history-2026-11-29", _reset_history),
              ("catalog-review-2026-11-30", _approved_review("2026-11-30.json")), ("manual-edits", _manual_edits),
              ("catalog-review-2026-12-05", _approved_review("2026-12-05.json"))]
SCHEMA_REVISION = MIGRATIONS[-1][0]


# --- Connections --------------------------------------------------------------------------

_POOLS = {}
_POOL_LOCK = threading.Lock()


# Every round trip to the database costs the full network latency (the app runs in the US, the
# database may not), so a pooled connection is checked only after it sat idle for a while, and
# connections are in autocommit mode: a single statement needs no BEGIN and COMMIT.
CHECK_AFTER_IDLE = 30  # seconds
_last_used = weakref.WeakKeyDictionary()


def _check_if_idle(conn):
    """The pool's check: a round trip only for a connection idle longer than CHECK_AFTER_IDLE."""
    if time.monotonic() - _last_used.get(conn, 0) > CHECK_AFTER_IDLE:
        from psycopg_pool import ConnectionPool
        ConnectionPool.check_connection(conn)


def _pool(url):
    """One small connection pool per database URL, shared by all Streamlit sessions."""
    with _POOL_LOCK:
        pool = _POOLS.get(url)
        if pool is None:
            import psycopg
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            # A direct connection first, so configuration errors keep their original message.
            psycopg.connect(url, connect_timeout=8).close()
            pool = ConnectionPool(url, min_size=1, max_size=4, timeout=15, max_idle=300,
                                  kwargs={"row_factory": dict_row, "connect_timeout": 8, "autocommit": True},
                                  check=_check_if_idle, open=True)
            _POOLS[url] = pool
            atexit.register(pool.close)
        return pool


def _lost_connection(exc):
    """True for an error that means the PostgreSQL session is gone: psycopg's OperationalError and
    its subclasses (AdminShutdown 57P01, IdleSessionTimeout 57P05, …), or any SQLSTATE in class 08
    (connection exception) or 57P (operator intervention)."""
    import psycopg
    state = getattr(exc, "sqlstate", None) or ""
    return isinstance(exc, psycopg.OperationalError) or state.startswith(("08", "57P"))


def _pending_conflict(exc):
    """True when an insert hit the one-pending-request-per-tool index."""
    if isinstance(exc, sqlite3.IntegrityError):
        return "requests.applicant" in str(exc) and "requests.tool_id" in str(exc)
    diag = getattr(exc, "diag", None)
    return getattr(exc, "sqlstate", None) == "23505" and getattr(diag, "constraint_name", "") == "requests_one_pending"


def _duplicate_tool_name(exc):
    """True when a tool insert or update hit the unique tool name."""
    if isinstance(exc, sqlite3.IntegrityError):
        return "tools.name" in str(exc)
    diag = getattr(exc, "diag", None)
    return getattr(exc, "sqlstate", None) == "23505" and getattr(diag, "constraint_name", "") == "tools_name_key"


DUPLICATE_TOOL_NAME = "Nástroj s tímto názvem už v katalogu je. Zvolte jiný název."


class Store:
    def __init__(self, url="", path="hub.db"):
        self.url, self.path = url, path

    @contextmanager
    def connection(self, transaction=True):
        """A transaction: committed on success, rolled back on an exception. transaction=False is
        for one statement, which PostgreSQL runs atomically on its own, without BEGIN and COMMIT."""
        if self.url:
            with _pool(self.url).connection() as conn:
                try:
                    if transaction:
                        with conn.transaction():
                            yield conn
                    else:
                        yield conn
                finally:
                    _last_used[conn] = time.monotonic()
            return
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def run(self, conn, sql, args=()):
        return conn.execute(sql.replace("?", "%s") if self.url else sql, args)

    def rows(self, sql, args=()):
        try:
            with self.connection(transaction=False) as conn:
                return [dict(row) for row in self.run(conn, sql, args).fetchall()]
        except Exception as exc:
            # A read is safe to repeat: once more on a fresh connection when the pooled one was
            # dropped by the server (the idle check skips connections used in the last seconds).
            if not self.url or not _lost_connection(exc):
                raise
            with self.connection(transaction=False) as conn:
                return [dict(row) for row in self.run(conn, sql, args).fetchall()]

    def count(self, sql, args=()):
        return self.rows(sql, args)[0]["n"]

    def write(self, sql, args=()):
        with self.connection(transaction=False) as conn:  # one statement: atomic on its own
            return self.run(conn, sql, args).rowcount

    # --- Schema ---------------------------------------------------------------------------

    def _has_current_base(self, conn):
        sql = ("SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = ?"
               if self.url else "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?")
        if self.run(conn, sql, ("schema_migrations",)).fetchone() is None:
            return False
        return self.run(conn, "SELECT 1 FROM schema_migrations WHERE id = ?", (MIGRATIONS[0][0],)).fetchone() is not None

    def init(self):
        """Create or upgrade the schema. A database of an earlier schema (its data was fictional)
        loses all its tables once and starts again with the sample catalog."""
        with self.connection() as conn:
            # One initialization at a time, all in one transaction: a second app process waits and
            # then sees the finished reset, and a failure leaves the database as it was. SQLite runs
            # DDL outside a transaction unless one is begun explicitly.
            if self.url:
                self.run(conn, "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", ("ai-tool-hub:init",))
            else:
                conn.execute("BEGIN IMMEDIATE")
            if not self._has_current_base(conn):
                for table in DROPPED_ON_RESET:
                    conn.execute(f"DROP TABLE IF EXISTS {table}" + (" CASCADE" if self.url else ""))
            conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (id TEXT PRIMARY KEY)")
            for migration_id, migrate in MIGRATIONS:
                if self.run(conn, "INSERT INTO schema_migrations VALUES (?) ON CONFLICT DO NOTHING",
                            (migration_id,)).rowcount:
                    migrate(self, conn)
            if self.url:
                self._restrict_postgres_access(conn)

    def _restrict_postgres_access(self, conn):
        """The app uses a server-side role; Supabase's public API roles get no table access."""
        api_roles = [role for role in ("anon", "authenticated")
                     if self.run(conn, "SELECT 1 FROM pg_roles WHERE rolname = ?", (role,)).fetchone()]
        for table in TABLES:
            conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            for role in api_roles:
                conn.execute(f"REVOKE ALL ON TABLE {table} FROM {role}")

    # --- Browser sessions -----------------------------------------------------------------

    def create_browser_session(self, account, credential_version):
        token = secrets.token_urlsafe(32)
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)).isoformat(timespec="microseconds")
        with self.connection() as conn:
            self.run(conn, "DELETE FROM browser_sessions WHERE expires_at <= ?", (now(),))
            self.run(conn, "INSERT INTO browser_sessions VALUES (?, ?, ?, ?)",
                     (digest(token), account, credential_version, expires_at))
        return token

    def browser_session(self, token):
        if not isinstance(token, str) or len(token) != 43:
            return None
        records = self.rows("""SELECT account, credential_version FROM browser_sessions
            WHERE token_hash = ? AND expires_at > ?""", (digest(token), now()))
        return records[0] if records else None

    def revoke_browser_session(self, token):
        self.write("DELETE FROM browser_sessions WHERE token_hash = ?", (digest(token),))

    # --- Catalog --------------------------------------------------------------------------

    def catalog(self):
        return self.rows(f"SELECT id, {', '.join(FIELDS)} FROM tools ORDER BY name")

    def edited_fields(self):
        """{tool ID: set of the fields a person saved in the app}; the nightly review keeps these."""
        return {row["id"]: set(filter(None, row["edited_fields"].split(",")))
                for row in self.rows("SELECT id, edited_fields FROM tools")}

    def save_tool(self, account, data, tool_id=None, by_person=True):
        """Add a tool, or replace every field of `tool_id`. An empty license model is unverified and an
        empty company license is none. ValueError for an invalid value or a name another tool has.
        Fields a person changes (by_person) are recorded, so the nightly review does not overwrite them;
        the review saves its new tools with by_person=False."""
        require(account, CATALOG_EDITORS)
        data = {**data, "pricing": data.get("pricing") or UNVERIFIED,
                "company_license": data.get("company_license") or LICENSE_UNAVAILABLE}
        values = dict((key, checked_tool_value(key, data.get(key, ""))) for key in FIELDS)
        try:
            if tool_id:
                assignments = ", ".join(key + " = ?" for key in FIELDS)
                if not by_person:
                    self.write(f"UPDATE tools SET {assignments} WHERE id = ?", (*values.values(), tool_id))
                    return
                # Read the old values and markers and write the new ones in one transaction, with the row
                # locked from the read on: two people saving the same tool at once then run one after
                # the other, and the second keeps the first one's markers (otherwise both could read the
                # same list and the later write would drop the earlier marker, unprotecting that field).
                with self.connection() as conn:
                    if not self.url:
                        conn.execute("BEGIN IMMEDIATE")  # SQLite locks the whole database for writing
                    old = self.run(conn, f"SELECT {', '.join(FIELDS)}, edited_fields FROM tools WHERE id = ?"
                                   + (" FOR UPDATE" if self.url else ""), (tool_id,)).fetchone()
                    edited = set()
                    if old:
                        old = dict(old)
                        edited = set(filter(None, old["edited_fields"].split(",")))
                        edited |= {key for key in FIELDS if old[key] != values[key]}
                    self.run(conn, f"UPDATE tools SET {assignments}, edited_fields = ? WHERE id = ?",
                             (*values.values(), ",".join(sorted(edited)), tool_id))
            else:
                edited = {key for key, value in values.items() if value} if by_person else set()
                self.write(f"INSERT INTO tools (id, {', '.join(FIELDS)}, edited_fields) "
                           f"VALUES ({', '.join('?' * (len(FIELDS) + 2))})",
                           (uid(), *values.values(), ",".join(sorted(edited))))
        except Exception as exc:
            if _duplicate_tool_name(exc):  # a ValueError, like every other invalid value, for the form to show
                raise ValueError(DUPLICATE_TOOL_NAME) from exc
            raise

    def update_tool_fields(self, account, tool_id, changes):
        """The nightly review's write: change only the given columns of one tool ({field: (expected,
        new)}). Each column is written only if, at the moment of writing, it still has the value the
        caller read AND no person has saved it in the app (edited_fields). Both conditions are in the
        same UPDATE, so an edit made after the review collected the catalog is never undone, even one
        that restored the original value. The name and the company license cannot be changed this way.
        Returns the fields saved; the caller reports the others as skipped."""
        require(account, CATALOG_EDITORS)
        saved = []
        with self.connection() as conn:
            for field, (expected, value) in changes.items():
                if field not in FIELDS or field in ("name", "company_license"):
                    raise ValueError(f"Pole {field} nelze takto měnit.")
                # edited_fields is a comma-separated list; wrapping it in commas makes the match exact
                # (no false hit of "price" inside a longer field name).
                cursor = self.run(conn, f"UPDATE tools SET {field} = ? WHERE id = ? AND {field} = ? "
                                        "AND (',' || edited_fields || ',') NOT LIKE ?",
                                  (checked_tool_value(field, value), tool_id, expected, f"%,{field},%"))
                if cursor.rowcount == 1:
                    saved.append(field)
        return saved

    # --- License requests -----------------------------------------------------------------

    def add_request(self, applicant, request_id, tool_id, purpose, frequency, saving="", note=""):
        """Save a request for the applicant's manager. Returns its justification, or None when
        this request ID was already saved (a retried submission). Refused when the applicant
        already has an approved or a pending request for the tool."""
        manager = manager_for(applicant)
        created_at = now()
        try:
            with self.connection() as conn:
                # Serialize submissions per applicant and tool before any check, so two sessions
                # cannot both find no request, and a retry sees an overlapping original insert.
                if self.url:
                    self.run(conn, "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                             (f"request:{applicant}:{tool_id}",))
                else:
                    conn.execute("BEGIN IMMEDIATE")
                if self.run(conn, "SELECT id FROM requests WHERE id = ?", (request_id,)).fetchone():
                    return None
                tool = self.run(conn, "SELECT name FROM tools WHERE id = ?", (tool_id,)).fetchone()
                if not tool:
                    raise ValueError("Nástroj již není v katalogu.")
                # FOR UPDATE also waits for a decision in progress and then reads its result.
                states = {dict(row)["status"] for row in self.run(
                    conn, "SELECT status FROM requests WHERE applicant = ? AND tool_id = ? AND status IN (?, ?)"
                    + (" FOR UPDATE" if self.url else ""), (applicant, tool_id, REQUEST_APPROVED, REQUEST_PENDING))}
                if REQUEST_APPROVED in states:
                    raise ValueError(ALREADY_LICENSED)
                if REQUEST_PENDING in states:
                    raise ValueError(DUPLICATE_PENDING)
                answers, justification = prepare_request(tool["name"], purpose, frequency, saving, note)
                inserted = self.run(conn, """INSERT INTO requests
                    (id, tool_id, applicant, manager, created_at, purpose, frequency, saving, note,
                     justification, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING""",
                    (request_id, tool_id, applicant, manager, created_at, answers["purpose"],
                     answers["frequency"], answers["saving"], answers["note"], justification,
                     REQUEST_PENDING)).rowcount
                if inserted:
                    self.run(conn, "INSERT INTO activity (id, created_at, kind, account) VALUES (?, ?, ?, ?)",
                             (request_id, created_at, "request", applicant))
        except Exception as exc:
            if _pending_conflict(exc):
                raise ValueError(DUPLICATE_PENDING) from exc
            raise
        return justification if inserted else None

    _REQUEST_ROWS = """SELECT r.*, t.name, t.pricing, t.company_license, t.price
        FROM requests r JOIN tools t ON r.tool_id = t.id"""

    def own_requests(self, applicant):
        require(applicant, APPLICANTS)
        return self.rows(self._REQUEST_ROWS + " WHERE r.applicant = ? ORDER BY r.created_at DESC", (applicant,))

    def managed_requests(self, approver):
        """Requests assigned to this manager; every request for the administrator."""
        require(approver, APPROVERS)
        if approver == ADMIN:
            return self.rows(self._REQUEST_ROWS + " ORDER BY r.created_at DESC")
        return self.rows(self._REQUEST_ROWS + " WHERE r.manager = ? ORDER BY r.created_at DESC", (approver,))

    def request_states(self, account):
        """(approved, pending): IDs of the tools the applicant has an approved or a pending request for."""
        if account not in APPLICANTS:
            return set(), set()
        rows = self.rows("SELECT tool_id, status FROM requests WHERE applicant = ? AND status IN (?, ?)",
                         (account, REQUEST_APPROVED, REQUEST_PENDING))
        return ({row["tool_id"] for row in rows if row["status"] == REQUEST_APPROVED},
                {row["tool_id"] for row in rows if row["status"] == REQUEST_PENDING})

    def set_decision_delivery(self, request_id, delivery):
        self.write("UPDATE requests SET decision_delivery = ? WHERE id = ?", (delivery, request_id))

    def pending_count(self, approver):
        require(approver, APPROVERS)
        if approver == ADMIN:
            return self.count("SELECT COUNT(*) AS n FROM requests WHERE status = ?", (REQUEST_PENDING,))
        return self.count("SELECT COUNT(*) AS n FROM requests WHERE status = ? AND manager = ?",
                          (REQUEST_PENDING, approver))

    def unseen_decisions(self, applicant):
        require(applicant, APPLICANTS)
        return self.count("""SELECT COUNT(*) AS n FROM requests
            WHERE applicant = ? AND decided_at IS NOT NULL AND applicant_seen = 0""", (applicant,))

    def mark_decisions_seen(self, applicant):
        require(applicant, APPLICANTS)
        self.write("UPDATE requests SET applicant_seen = 1 WHERE applicant = ? AND decided_at IS NOT NULL",
                   (applicant,))

    def decide(self, approver, request_id, decision, note=""):
        """Approve or reject a pending request. Managers decide their own queue, the administrator any."""
        require(approver, APPROVERS)
        if decision not in (REQUEST_APPROVED, REQUEST_REJECTED):
            raise ValueError("Neplatný stav.")
        note = (note or "").strip()
        if decision == REQUEST_REJECTED and not note:
            raise ValueError("Při zamítnutí uveďte prosím důvod.")
        sql = """UPDATE requests SET status = ?, decided_by = ?, decided_at = ?, decision_note = ?
            WHERE id = ? AND status = ?"""
        args = (decision, approver, now(), note, request_id, REQUEST_PENDING)
        if approver != ADMIN:
            sql += " AND manager = ?"
            args += (approver,)
        return self.write(sql, args)

    # --- Activity -------------------------------------------------------------------------

    def start_chat(self, account, conversation, question):
        """Log a chat question before it is answered; returns its event ID."""
        event_id = uid()
        self.write("""INSERT INTO activity (id, created_at, kind, account, conversation, question, outcome)
            VALUES (?, ?, 'chat', ?, ?, ?, 'pending')""", (event_id, now(), account, conversation, question))
        return event_id

    def finish_chat(self, event_id, outcome, answer=None, route=None):
        self.write("UPDATE activity SET answer = ?, outcome = ?, route = ? WHERE id = ?",
                   (answer, outcome, route, event_id))

    def mark_model_call(self, event_id):
        self.write("UPDATE activity SET model_call = 1 WHERE id = ?", (event_id,))

    def set_delivery(self, event_id, delivery):
        """The delivery status of the owner's email about a chat question or a request."""
        self.write("UPDATE activity SET delivery = ? WHERE id = ?", (delivery, event_id))

    def log_catalog_review(self, account, report, outcome):
        self.write("""INSERT INTO activity (id, created_at, kind, account, answer, outcome)
            VALUES (?, ?, 'catalog_review', ?, ?, ?)""", (uid(), now(), account, report, outcome))

    def chat_events(self, since=None, event_id=None):
        """Every account's chat questions since `since`, newest first, or the one with `event_id`."""
        if event_id:
            return self.rows("SELECT * FROM activity WHERE kind = 'chat' AND id = ?", (event_id,))
        return self.rows("""SELECT * FROM activity WHERE kind = 'chat' AND created_at >= ?
            ORDER BY created_at DESC, id DESC""", (since,))

    def catalog_review_runs(self, since):
        return self.rows("""SELECT id, created_at, outcome, answer FROM activity
            WHERE kind = 'catalog_review' AND created_at >= ? ORDER BY created_at DESC""", (since,))

    def own_questions(self, account):
        """The account's chat questions, newest first, with the message it sent and the answer it got."""
        return self.rows("""SELECT id, conversation, created_at, question, answer, feedback_text, feedback_answer,
            feedback_answered_by, feedback_answered_at, feedback_answer_seen FROM activity
            WHERE account = ? AND kind = 'chat' ORDER BY created_at DESC, id DESC""", (account,))

    # --- Questions sent from the chat as not helpful ----------------------------------------

    def _question_scope(self, approver):
        """The SQL condition and arguments for the sent questions this approver answers: the administrator
        every one, a manager those of their own applicants (like their requests)."""
        require(approver, APPROVERS)
        if approver == ADMIN:
            return "", ()
        applicants = sorted(applicant for applicant, manager in MANAGER_OF.items() if manager == approver)
        return f" AND account IN ({', '.join('?' * len(applicants))})", tuple(applicants)

    def sent_questions(self, approver):
        """Questions users sent from the chat with their message, open ones first, then newest first."""
        scope, args = self._question_scope(approver)
        return self.rows(f"""SELECT id, account, created_at, question, answer, feedback_text, feedback_answer,
            feedback_answered_by, feedback_answered_at FROM activity
            WHERE kind = 'chat' AND feedback_text IS NOT NULL{scope}
            ORDER BY feedback_answer IS NOT NULL, created_at DESC, id DESC""", args)

    def open_question_count(self, approver):
        scope, args = self._question_scope(approver)
        return self.count(f"""SELECT COUNT(*) AS n FROM activity WHERE kind = 'chat' AND feedback_text IS NOT NULL
            AND feedback_answer IS NULL{scope}""", args)

    def answer_question(self, approver, event_id, text):
        """Answer a sent question once; True when saved. A question outside the approver's scope, or
        answered meanwhile, is not changed."""
        text = (text or "").strip()
        if not text or len(text) > 1500:
            raise ValueError("Napište odpověď v rozsahu 1 až 1500 znaků.")
        scope, args = self._question_scope(approver)
        return self.write(f"""UPDATE activity SET feedback_answer = ?, feedback_answered_by = ?,
            feedback_answered_at = ?, feedback_answer_seen = 0
            WHERE id = ? AND kind = 'chat' AND feedback_text IS NOT NULL AND feedback_answer IS NULL{scope}""",
            (text, approver, now(), event_id, *args)) == 1

    def unseen_answers(self, account):
        return self.count("""SELECT COUNT(*) AS n FROM activity WHERE account = ? AND kind = 'chat'
            AND feedback_answer IS NOT NULL AND feedback_answer_seen = 0""", (account,))

    def mark_answers_seen(self, account, event_ids):
        """Mark the answers the account was shown as seen; an answer saved meanwhile stays new."""
        event_ids = list(event_ids)
        if event_ids:
            self.write(f"""UPDATE activity SET feedback_answer_seen = 1 WHERE account = ? AND kind = 'chat'
                AND feedback_answer IS NOT NULL AND id IN ({', '.join('?' * len(event_ids))})""",
                       (account, *event_ids))

    def rate(self, account, event_id, vote):
        if vote not in (0, 1):
            raise ValueError("Neplatné hodnocení.")
        return self.write("""UPDATE activity SET vote = ?
            WHERE id = ? AND account = ? AND kind = 'chat' AND outcome <> 'error'""", (vote, event_id, account))

    def feedback_delivery(self, account, event_id):
        """The delivery status of the account's feedback on an answer; None when none was sent."""
        rows = self.rows("SELECT feedback_delivery FROM activity WHERE id = ? AND account = ?", (event_id, account))
        return rows[0]["feedback_delivery"] if rows else None

    def set_feedback_delivery(self, account, event_id, delivery):
        self.write("UPDATE activity SET feedback_delivery = ? WHERE id = ? AND account = ?",
                   (delivery, event_id, account))

    def save_feedback(self, account, event_id, message):
        """Record the answer as not helpful together with the user's message, in one update, once;
        a failed email may be retried. An invalid message changes nothing."""
        message = message.strip()
        if not message or len(message) > 1500:
            raise ValueError("Zadejte zprávu v rozsahu 1 až 1500 znaků.")
        return self.write("""UPDATE activity SET vote = 0, feedback_text = ?, feedback_delivery = 'pending'
            WHERE account = ? AND id = ? AND kind = 'chat' AND outcome <> 'error'
            AND (feedback_delivery IS NULL OR feedback_delivery IN ('failed', 'disabled'))""",
            (message, account, event_id))

    def model_calls_today(self, account):
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        return self.count("""SELECT COUNT(*) AS n FROM activity
            WHERE account = ? AND kind = 'chat' AND model_call = 1 AND created_at >= ?""",
            (account, start.isoformat(timespec="microseconds")))

    def log_gaps(self, question, reason, items, event_id=None):
        """Record an unanswered question: one gap per missing field of each tool, linked to the chat
        event (event_id) that holds the chatbot's answer."""
        with self.connection() as conn:
            for item in items:
                for field in set(item["missing_fields"]) or {""}:
                    self.run(conn, """INSERT INTO gaps
                        (id, created_at, question, reason, tool_id, mentioned, field, attributes, event_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (uid(), now(), question, reason, item.get("tool_id"), item.get("mentioned", ""), field,
                         json.dumps(item.get("attributes", {}), ensure_ascii=False), event_id))

    def open_gaps(self):
        """Unresolved gaps, newest first, with the name of the tool they were recorded for and the
        chatbot's answer to the question."""
        return self.rows("""SELECT g.*, t.name AS tool, a.answer AS answer FROM gaps g
            LEFT JOIN tools t ON t.id = g.tool_id LEFT JOIN activity a ON a.id = g.event_id
            WHERE g.resolved = 0 ORDER BY g.created_at DESC""")

    def resolve_gaps(self, gap_ids):
        with self.connection() as conn:
            for gap_id in gap_ids:
                self.run(conn, "UPDATE gaps SET resolved = 1 WHERE id = ?", (gap_id,))
