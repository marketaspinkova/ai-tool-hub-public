"""The administrator's activity view: requests, chat questions and unanswered questions."""
import json
from datetime import datetime, timedelta, timezone

import streamlit as st

from ai_tool_hub.access import ACCOUNT_LABELS, ADMIN, require
from ai_tool_hub.activity import conversation_groups, display_time
from ai_tool_hub.review_report import AGENT_ERRORS, EDITED, REJECTED, SKIPPED
from ai_tool_hub.constants import FIELDS, REQUEST_APPROVED, REQUEST_PENDING, REQUEST_REJECTED
from ai_tool_hub.language.text_matching import named_tools

COLUMN_LABELS = {
    "created_at": "Vytvořeno (UTC)", "account": "Účet", "question": "Dotaz", "answer": "Odpověď",
    "outcome": "Výsledek", "route": "Zpracování", "feedback_text": "Zpráva uživatele", "conversation": "Rozhovor",
    "name": "Nástroj", "applicant": "Žadatel", "status": "Stav", "purpose": "Činnosti",
    "frequency": "Frekvence", "saving": "Úspora času", "decision": "Rozhodnutí",
    "decision_note": "Komentář", "tool": "Nástroj", "reason": "Důvod",
    "attributes": "Zjištěné údaje", "field": "Chybějící údaj",
}
# How the chat produced an answer (route) and how it ended (outcome), as the administrator reads them.
ROUTES = {"model": "Jazykový model", "catalog_list": "Seznam z katalogu", "company_license": "Licence z katalogu",
          "license_request": "Žádost o licenci", "recommended_tool": "Vybraný nástroj", "small_talk": "Konverzace",
          "safety": "Ochrana bez modelu", "data_policy": "Pravidla pro data", "limit": "Denní limit"}
OUTCOMES = {"answered": "Zodpovězeno", "clarify": "Doptání", "missing": "Údaj chybí", "outside": "Mimo téma",
            "unclear": "Nejasný záměr", "license_request": "Žádost o licenci", "error": "Chyba", "limit": "Limit"}

# A line above each row, as between table rows; the header and the rows keep the same columns.
ROW_STYLE = """<style>[class*="st-key-table_row_"]:not([class*="_header"]) {
    border-top:1px solid color-mix(in srgb, currentColor 24%, transparent); padding-top:.5rem}
    [class*="st-key-table_row_"] p {overflow-wrap:normal; word-break:normal}</style>"""


def plain(text):
    """Markdown that shows the text as written: the question and answer come from users and the model."""
    return "".join("\\" + char if char in "\\`*_{}[]()<>#+-.!|~$" else char for char in str(text)) or " "


def column_table(rows, columns, widths, name, action=None, cells=None):
    """The administrator's tables, all in one format: a header row, then one row of columns per record,
    with the same widths in every row, so long texts wrap instead of widening a column. `action`, when
    given, draws a button in the first column (widths then start with its width); `cells` maps a column
    to a function that draws it, for a cell with more than plain text."""
    cells = cells or {}
    st.html(ROW_STYLE)
    offset = 1 if action else 0
    with st.container(key=f"table_row_{name}_header"):  # words wrap whole, also in the header
        for column, key in zip(st.columns(widths)[offset:], columns):
            column.markdown(f"**{COLUMN_LABELS[key]}**")
    for row in rows:
        with st.container(key=f"table_row_{name}_{row['row_id']}"):
            row_cells = st.columns(widths)
            if action:
                action(row_cells[0], row)
            for column, key in zip(row_cells[offset:], columns):
                value = row.get(key)
                if key in cells:
                    with column:
                        cells[key](row)
                else:
                    column.markdown(plain(display_time(value) if key == "created_at" and value else value or ""))


REVIEW_OUTCOMES = {"applied": "Uloženo", "dry-run": "Zkušební běh", "error": "Chyba"}


def review_section(ctx, since):
    """Runs of the nightly catalog review with their reports, newest first."""
    st.subheader("Noční kontrola katalogu")
    runs = ctx.db.catalog_review_runs(since.isoformat())
    if not runs:
        st.info("Od zvoleného data není uložen žádný záznam o noční kontrole katalogu.")
        return
    for run in runs:
        lines = (run["answer"] or "").splitlines()
        headings = (EDITED, SKIPPED, REJECTED, AGENT_ERRORS)
        end = next((index for index, line in enumerate(lines) if line in headings), len(lines))
        changes = sum(line.startswith("- ") for line in lines[:end])
        title = (f"{display_time(run['created_at'])} UTC · {REVIEW_OUTCOMES.get(run['outcome'], run['outcome'])}"
                 f" · změn: {changes}")
        with st.expander(title):
            st.text(run["answer"] or "", width="stretch")


def metrics(pairs):
    """A row of numbers, four to a row, like the chat statistics."""
    for column, (label, value) in zip(st.columns(4), pairs):
        column.metric(label, value)


REQUEST_COLUMNS = ["created_at", "name", "applicant", "purpose", "frequency", "saving", "decision", "decision_note"]


def request_section(ctx, since, selected_account, event):
    st.subheader("Žádosti")
    requests = []
    for row in ctx.db.managed_requests(ctx.account):
        matches_event = row["id"] == event if event else row["created_at"] >= since.isoformat()
        if matches_event and (selected_account == "Vše" or row["applicant"] == selected_account):
            decision = (f"{row['status']} · {ACCOUNT_LABELS.get(row['decided_by'], row['decided_by'])} · "
                        f"{display_time(row['decided_at'])}" if row["decided_by"] else row["status"])
            requests.append({**row, "row_id": row["id"], "applicant": ACCOUNT_LABELS.get(row["applicant"]),
                             "decision": decision, "decision_note": row["decision_note"] or ""})
    metrics([("Žádosti", len(requests)),
             *((label, sum(row["status"] == status for row in requests))
               for label, status in (("Čeká", REQUEST_PENDING), ("Schváleno", REQUEST_APPROVED),
                                     ("Zamítnuto", REQUEST_REJECTED)))])
    if requests:
        # The list is folded: the numbers above say enough at a glance. A link with an event ID opens it.
        with st.expander(f"Zobrazit žádosti ({len(requests)})", expanded=bool(event)):
            column_table(requests, REQUEST_COLUMNS, [1.5, 1.3, 1.2, 2.2, 1.8, 1.4, 2.0, 2.0], "request")
    else:
        st.info("Zvolenému datu, účtu a případnému ID neodpovídá žádná žádost.")


# One row per conversation, the newest first: its questions in order, each with its answer, how it ended,
# how it was produced and the user's message when the answer did not help. Left out: the event and
# conversation IDs, the delivery states of the emails, whether the model was called ("Zpracování" in the
# caption says so) and the vote (a sent message is the "Nepomohlo" vote; its answer is on "Ke zpracování").
CHAT_COLUMNS = ["created_at", "account", "conversation"]


def conversation_cell(row):
    for question in row["questions"]:
        st.markdown(f"**{plain(question['question'])}**")
        st.markdown(plain(question["answer"] or "Odpověď nebyla uložena."))
        st.caption(" · ".join([display_time(question["created_at"]),
                               OUTCOMES.get(question["outcome"], question["outcome"] or ""),
                               ROUTES.get(question["route"], question["route"] or "")]).strip(" ·"))
        if question["feedback_text"]:  # next to the answer it is about
            st.warning(f"**Nepomohlo:** {plain(question['feedback_text'])}", icon=":material/thumb_down:")


def chat_section(ctx, since, selected_account, event):
    db = ctx.db
    st.subheader("Dotazy v chatu")
    chats = db.chat_events(since.isoformat(), event_id=event)
    if selected_account != "Vše":
        chats = [row for row in chats if row["account"] == selected_account]
    # Unanswered questions have their own section; "Nepomohlo" counts the questions users sent.
    metrics([("Dotazy", len(chats)), ("Nepomohlo", sum(row["vote"] == 0 for row in chats)),
             ("Chyba nebo limit", sum(row["outcome"] in ("error", "limit") for row in chats))])
    if not chats:
        st.info("Výběru neodpovídá žádný dotaz v chatu.")
        return
    rows = [{"row_id": group[0]["id"], "created_at": group[0]["created_at"],
             "account": ACCOUNT_LABELS.get(group[0]["account"], group[0]["account"]), "questions": group}
            for group in conversation_groups(chats)]
    with st.expander(f"Zobrazit rozhovory ({len(rows)})", expanded=bool(event)):
        column_table(rows, CHAT_COLUMNS, [1.4, 1.2, 8.4], "chat", cells={"conversation": conversation_cell})


# Why a question went unanswered: the chat answer's status.
GAP_REASONS = {"missing": "Údaj v katalogu chybí", "outside": "Mimo téma katalogu", "unclear": "Nejasný záměr"}
GAP_REASON_SHORT = {"missing": "Údaj chybí", "outside": "Mimo téma", "unclear": "Nejasný záměr"}


def attributes_text(value):
    """The facts the question gave about the tool, as "popis: přepis řeči; cena: …", from the stored JSON."""
    try:
        facts = json.loads(value or "{}")
    except ValueError:
        return value
    return "; ".join(f"{FIELDS.get(key, key).casefold()}: {text}" for key, text in facts.items() if text)


def join_unique(values):
    return ", ".join(dict.fromkeys(value for value in values if value))


def gap_questions(gaps, tools):
    """One row per unanswered question, newest first. A question is stored as one gap per tool and
    missing field, all with its chat event; the row joins them, so resolving it resolves them all.
    A gap without its event (recorded before gaps kept it) is its own row. A gap's tool and missing
    field count only when the question names that tool; otherwise the tool is "Neurčeno", without a field."""
    tools_by_id = {tool["id"]: tool for tool in tools}
    named = {}
    rows = {}
    for gap in gaps:  # newest first
        question = gap["question"]
        if question not in named:
            named[question] = {tool["id"] for tool in named_tools(question, tools)}
        known = gap["tool_id"] in named[question]  # this gap's tool, named in the question
        tool = tools_by_id[gap["tool_id"]]["name"] if known else "Neurčeno"
        row = rows.setdefault(gap["event_id"] or gap["id"], {
            "created_at": gap["created_at"], "question": question, "answer": gap["answer"] or "",
            "tools": [], "fields": [], "reason": GAP_REASONS.get(gap["reason"], gap["reason"]),
            "facts": [], "ids": []})
        row["ids"].append(gap["id"])
        row["tools"].append(tool)
        if known and gap["field"]:  # a missing field means something only for its tool, named in the question
            row["fields"].append(FIELDS.get(gap["field"], gap["field"]))
        row["facts"].append(attributes_text(gap["attributes"]))
    for row in rows.values():
        if len(set(row["tools"])) > 1:
            row["tools"] = [tool for tool in row["tools"] if tool != "Neurčeno"]
        order = list(FIELDS.values())
        fields = sorted(set(row["fields"]), key=lambda label: order.index(label) if label in order else len(order))
        row["tool"], row["field"], row["attributes"] = (join_unique(row["tools"]), ", ".join(fields),
                                                       join_unique(row["facts"]))
    return list(rows.values())


def gaps_section(ctx):
    """The unanswered questions in one list by time, each with its resolve button."""
    db = ctx.db
    st.subheader("Nezodpovězené dotazy")
    rows = gap_questions(db.open_gaps(), ctx.tools)
    if not rows:
        st.caption("Žádné otevřené dotazy.")
        return
    counts = {reason: sum(row["reason"] == label for row in rows) for reason, label in GAP_REASONS.items()}
    metrics([("Otevřené", len(rows)), *((GAP_REASON_SHORT[reason], count) for reason, count in counts.items())])
    with st.expander(f"Zobrazit dotazy ({len(rows)})"):
        gap_rows(db, rows)


GAP_COLUMNS = ["created_at", "question", "answer", "tool", "field", "reason", "attributes"]
GAP_WIDTHS = [1.9, 1.7, 2.1, 2.7, 1.7, 1.8, 1.6, 1.5]  # the button first, then GAP_COLUMNS


def gap_rows(db, rows):
    """One row per question, with its resolve button at the left edge, so it is reached without scrolling."""
    def resolve(cell, row):
        if cell.button("Vyřízeno", key="resolve_gap_" + row["ids"][0]):
            db.resolve_gaps(row["ids"])
            st.rerun()

    column_table([{**row, "row_id": row["ids"][0]} for row in rows], GAP_COLUMNS, GAP_WIDTHS, "gap", resolve)


def admin_page(ctx):
    require(ctx.account, [ADMIN])
    st.header("Přehled aktivity")
    since = st.date_input("Od data (UTC)", datetime.now(timezone.utc).date() - timedelta(days=7))
    selected_account = st.selectbox("Účet", ["Vše", *sorted(ACCOUNT_LABELS)],
                                    format_func=lambda name: ACCOUNT_LABELS.get(name, name))
    event = st.text_input("ID události", value=st.query_params.get("event", ""), key="admin_event").strip()
    request_section(ctx, since, selected_account, event)
    chat_section(ctx, since, selected_account, event)
    gaps_section(ctx)
    review_section(ctx, since)
