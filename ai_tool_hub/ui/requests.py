"""License requests: the applicant's own list and the approvers' decision queue."""
import streamlit as st

from ai_tool_hub.access import ACCOUNT_LABELS
from ai_tool_hub.activity import display_time
from ai_tool_hub.constants import FIELDS, REQUEST_APPROVED, REQUEST_PENDING, REQUEST_REJECTED, request_labels
from ai_tool_hub.privacy import redact
from ai_tool_hub.ui.context import email_account, email_owner, label_text, linked_text


def send_decision_emails(ctx, row, decision, comment):
    """Email the owner (status recorded on the request) and, if configured, the applicant."""
    summary = (f"{row['name']} · {ACCOUNT_LABELS[row['applicant']]} · {decision}"
               f" ({ACCOUNT_LABELS[ctx.account]})")
    if comment.strip():
        summary += "\nKomentář: " + redact(comment.strip())
    delivery = email_owner("Rozhodnutí o žádosti", row["id"], summary)
    ctx.db.set_decision_delivery(row["id"], delivery)
    email_account(row["applicant"], "Rozhodnutí o vaší žádosti", summary)


def decision_controls(ctx, row):
    comment = st.text_input("Komentář k rozhodnutí (povinný při zamítnutí)",
                            key="decision_note_" + row["id"], max_chars=500)
    for decision in (REQUEST_APPROVED, REQUEST_REJECTED):
        if st.button(decision, key=row["id"] + decision):
            if ctx.db.decide(ctx.account, row["id"], decision, comment):
                send_decision_emails(ctx, row, decision, comment)
            st.rerun()


# Waiting requests first, apart from decided ones, so nothing that needs a decision gets lost in history.
REQUEST_SECTIONS = ((REQUEST_PENDING, "Čekající na schválení"), (REQUEST_APPROVED, "Schválené"),
                    (REQUEST_REJECTED, "Zamítnuté"))


def request_list(ctx, rows, *, own):
    st.subheader("Moje žádosti" if own else "Žádosti o licence")
    for status, heading in REQUEST_SECTIONS:
        section = [row for row in rows if row["status"] == status]
        if not section and status != REQUEST_PENDING:
            continue
        st.markdown(f"#### {heading} · {len(section)}")
        if not section:
            st.caption("Žádná žádost nečeká na rozhodnutí.")
        for row in section:
            request_item(ctx, row, own=own)


def request_item(ctx, row, *, own):
    title = [f"{request_labels(row).heading}: {label_text(row['name'])}"]
    if own and row["decided_at"] and not row["applicant_seen"]:
        title.insert(0, "Nové rozhodnutí")
    if not own:
        title.append(ACCOUNT_LABELS[row["applicant"]])
    title.extend([row["status"], f"{display_time(row['created_at'])} UTC"])
    with st.expander(" · ".join(title)):
        st.markdown("**Zdůvodnění žádosti**")
        st.text(row["justification"])
        if not own:
            st.caption(" · ".join(f"{FIELDS[key]}: {label_text(row[key] or 'Neuvedeno')}"
                                  for key in ("pricing", "company_license", "price")))
        if row["decided_by"]:
            st.caption(f"{row['status']}: {ACCOUNT_LABELS[row['decided_by']]}"
                       f" · {display_time(row['decided_at'])} UTC")
            if row["decision_note"]:
                st.text("Komentář: " + row["decision_note"])
        if not own and row["status"] == REQUEST_PENDING:
            decision_controls(ctx, row)


def own_licenses(rows):
    """Tools with an approved request, newest approval first, each once."""
    licenses = {}
    for row in sorted(rows, key=lambda row: row["decided_at"] or "", reverse=True):
        if row["status"] == REQUEST_APPROVED:
            licenses.setdefault(row["tool_id"], row)
    return list(licenses.values())


def my_licenses_page(ctx):
    rows = ctx.db.own_requests(ctx.account)
    st.header("Moje licence")
    licenses = own_licenses(rows)
    if licenses:
        for row in licenses:
            st.text(f"{row['name']} · schváleno {display_time(row['decided_at'])} UTC")
    else:
        st.info("Zatím nemáte žádnou přidělenou licenci. O licenci můžete požádat v chatu nebo v katalogu.")
    request_list(ctx, rows, own=True)
    ctx.db.mark_decisions_seen(ctx.account)


def plural(count, one, few, many):
    return f"{count} {one if count == 1 else few if 2 <= count <= 4 else many}"


def waiting_notice(requests, questions):
    """The sidebar notice for an approver, e.g. "Čeká na vás: 2 žádosti, 1 dotaz"."""
    parts = [plural(requests, "žádost", "žádosti", "žádostí") if requests else "",
             plural(questions, "dotaz", "dotazy", "dotazů") if questions else ""]
    return "Čeká na vás: " + ", ".join(part for part in parts if part)


def approval_requests(ctx):
    """Waiting requests to decide, then the decided ones folded away."""
    rows = ctx.db.managed_requests(ctx.account)
    st.subheader("Žádosti o licence")
    waiting = [row for row in rows if row["status"] == REQUEST_PENDING]
    decided = [row for row in rows if row["status"] != REQUEST_PENDING]
    st.markdown(f"#### Čekající na schválení · {len(waiting)}")
    if not waiting:
        st.caption("Žádná žádost nečeká na rozhodnutí.")
    for row in waiting:
        request_item(ctx, row, own=False)
    if decided:
        with st.expander(f"Schválené a zamítnuté · {len(decided)}"):
            for row in decided:
                request_item(ctx, row, own=False)


def send_answer(ctx, row, text):
    if ctx.db.answer_question(ctx.account, row["id"], text):
        email_account(row["account"], "Odpověď na váš dotaz",
                      f"{row['question']}\n\nOdpověď ({ACCOUNT_LABELS[ctx.account]}):\n{redact(text.strip())}")


def question_details(row):
    st.markdown(f"**{label_text(row['question'])}**")
    st.caption(f"{ACCOUNT_LABELS.get(row['account'], row['account'])} · {display_time(row['created_at'])} UTC")
    st.markdown("**Odpověď chatu**")
    st.text(row["answer"] or "Odpověď nebyla uložena.", width="stretch")
    st.markdown("**Zpráva uživatele**")
    st.text(row["feedback_text"], width="stretch")


def user_questions(ctx):
    """Questions users sent from the chat as not helpful: open ones to answer, then the answered ones."""
    rows = ctx.db.sent_questions(ctx.account)
    st.subheader("Dotazy uživatelů")
    st.caption("Dotazy, u kterých uživatel v chatu klikl na „Nevyřešeno, odeslat dotaz“. "
               "Odpověď uvidí v sekci Moje dotazy.")
    waiting = [row for row in rows if row["feedback_answer"] is None]
    answered = [row for row in rows if row["feedback_answer"] is not None]
    st.markdown(f"#### Čekající na odpověď · {len(waiting)}")
    if not waiting:
        st.caption("Žádný dotaz nečeká na odpověď.")
    for row in waiting:
        with st.container(border=True):
            question_details(row)
            with st.form("answer_" + row["id"], border=False):
                text = st.text_area("Vaše odpověď", max_chars=1500, key="answer_text_" + row["id"],
                                    placeholder="Odpověď uvidí uživatel v sekci Moje dotazy")
                if st.form_submit_button("Odeslat odpověď", type="primary"):
                    try:
                        send_answer(ctx, row, text)
                    except ValueError as exc:
                        st.error(str(exc))
                    else:
                        st.rerun()
    if answered:
        with st.expander(f"Zodpovězené · {len(answered)}"):
            for row in answered:
                with st.container(border=True):
                    question_details(row)
                    answer_text(row)


def answer_text(row):
    """The answer to a sent question, with who gave it and when."""
    by = ACCOUNT_LABELS.get(row["feedback_answered_by"], row["feedback_answered_by"])
    st.success(f"**Odpověď** ({by} · {display_time(row['feedback_answered_at'])} UTC)  \n"
               f"{linked_text(row['feedback_answer'], [])}")  # escaped, line by line


def approval_page(ctx):
    """"Ke zpracování": license requests to decide and user questions to answer."""
    st.header("Ke zpracování")
    approval_requests(ctx)
    user_questions(ctx)
