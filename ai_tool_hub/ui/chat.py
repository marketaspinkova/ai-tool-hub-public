"""Chat with the catalog advisor, feedback on the latest answer, and the user's question history."""
import logging

import streamlit as st

from ai_tool_hub.access import ACCOUNT_LABELS, ADMIN, APPLICANTS, manager_for
from ai_tool_hub.activity import conversation_groups, display_time
from ai_tool_hub.chat.answer_text import MORE_INFO
from ai_tool_hub.chat.assistant import Answer, ModelLimitReached
from ai_tool_hub.constants import (GAP_OUTCOMES, LICENSE_GRANTED, REQUEST_WAITING, SEE_MY_LICENSES,
                                   accepts_requests, has_company_license, is_known, request_labels)
from ai_tool_hub.privacy import redact
from ai_tool_hub.chat.routing import clarification, continued_question, respond
from ai_tool_hub.storage import uid
from ai_tool_hub.language.text_matching import named_tools
from ai_tool_hub.ui.catalog import open_request_catalog
from ai_tool_hub.ui.requests import answer_text
from ai_tool_hub.ui.context import (daily_model_limit, email_account, email_owner, label_text, linked_text,
                                   model_config)

ERROR_MESSAGE = "Odpověď se nepodařilo vytvořit. Zkuste dotaz znovu."
FEEDBACK_BUTTON = "Nevyřešeno, odeslat dotaz"
WELCOME = ("Dobrý den, poradím vám s výběrem AI nástroje z firemního katalogu nebo s licencí. "
           "Dotaz napište do pole dole, nebo vyberte jeden z příkladů:")
EXAMPLE_QUESTIONS = ("Který nástroj je nejlepší na prezentace?", "Které nástroje máme s firemní licencí?",
                     "Máme firemní licenci na Codex?")
LIMIT_MESSAGE = ("Dnešní limit dotazů na jazykový model pro váš účet je vyčerpán. "
                 "Zkuste to prosím zítra, katalog můžete dál procházet.")


# The "Napsat dotaz" button floats in the bottom right corner of every other page.
CHAT_BUTTON_STYLE = """<style>.st-key-chat_button {position:fixed; right:2rem; bottom:2rem; z-index:999;
    width:auto} .st-key-chat_button button {border-radius:2rem; padding:.75rem 1.25rem;
    box-shadow:0 .25rem .75rem rgba(0,0,0,.25)}</style>"""


def open_chat():
    st.session_state.navigation = "Chat"


SENT_NOTICE = "Dotaz je odeslán. Odpověď najdete v sekci Moje dotazy."


def feedback_form(ctx, event_id):
    """The user's question about the latest answer, which is recorded as not helpful. The applicant's
    manager and the administrator answer it on their "Ke zpracování" page; the answer appears in
    "Moje dotazy"."""
    db, account = ctx.db, ctx.account
    if db.feedback_delivery(account, event_id) is not None:
        st.success(SENT_NOTICE)
        return
    with st.form("feedback_" + event_id, border=False):
        message = st.text_area("Co v odpovědi chybělo? Na dotaz vám odpovíme v sekci Moje dotazy.",
                               max_chars=1500, key="feedback_text_" + event_id)
        if st.form_submit_button("Odeslat dotaz", type="primary"):
            body = redact(message.strip())
            try:
                saved = db.save_feedback(account, event_id, body)  # nothing is saved for an invalid message
            except ValueError as exc:
                st.error(str(exc))
                return
            if saved:
                delivery = email_owner("Dotaz k odpovědi chatu", event_id, body, from_user=True)
                db.set_feedback_delivery(account, event_id, delivery)
                if account in APPLICANTS:  # the manager answers it too, as their requests
                    email_account(manager_for(account), "Nový dotaz k zodpovězení",
                                  f"{ACCOUNT_LABELS[account]}\n{body}")
            st.rerun()


def license_reply(ctx, result):
    """Turn a license_request answer into the reply text and an optional request button."""
    account = ctx.account
    target = next((t for t in ctx.tools if t["id"] == result.requested_tool_id), None)
    if account not in APPLICANTS:
        return "O licenci můžete požádat po přihlášení účtem žadatele.", {}
    if target and target["id"] in ctx.approved_tool_ids:
        return f"{LICENSE_GRANTED.format(target['name'])} {SEE_MY_LICENSES}", {}
    if target and target["id"] in ctx.pending_tool_ids:
        return f"{REQUEST_WAITING.format(target['name'])} {SEE_MY_LICENSES}", {}
    if target and not is_known(target["pricing"]):
        return (f"Licenční model nástroje {target['name']} zatím není v katalogu ověřen, "
                "proto žádost o licenci nelze odeslat. "
                "Zeptejte se prosím tlačítkem „Nevyřešeno, odeslat dotaz“."), {}
    if target and not accepts_requests(target):
        return f"Pro {target['name']} katalog podle evidovaného tarifu žádosti o licenci nenabízí.", {}
    if target and has_company_license(target):
        return (f"Na {target['name']} má firma licenci. Pomohu vám připravit žádost o přidělení přístupu, "
                "stačí odpovědět na několik otázek.",
                {"request_action": True, "tool_id": target["id"]})
    if target:
        return (f"Pro {target['name']} vám pomohu připravit žádost. Stačí odpovědět na několik otázek.",
                {"request_action": True, "tool_id": target["id"]})
    return "Vyberte prosím v katalogu nástroj, pro který chcete požádat o licenci.", {"request_action": True}


def own_license_note(ctx, question, answer):
    """A line about the applicant's own licenses and pending requests for tools in the exchange."""
    if ctx.account not in APPLICANTS:
        return ""
    approved, pending = ctx.approved_tool_ids, ctx.pending_tool_ids
    if not approved and not pending:
        return ""
    mentioned = {tool["id"]: tool["name"] for text in (question, answer) for tool in named_tools(text, ctx.tools)}
    own = [name for tool_id, name in mentioned.items() if tool_id in approved]
    waiting = [name for tool_id, name in mentioned.items() if tool_id in pending and tool_id not in approved]
    notes = []
    if own:
        notes.append(LICENSE_GRANTED.format(", ".join(sorted(own))))
    if waiting:
        notes.append(REQUEST_WAITING.format(", ".join(sorted(waiting))))
    return " ".join([*notes, SEE_MY_LICENSES]) if notes else ""


def record_gaps(db, question, result, catalog, event_id=None):
    """Record unanswered questions for the administrator, only for tools the question names, linked to
    the chat event with the answer."""
    mentioned_ids = {tool["id"] for tool in named_tools(question, catalog)}
    items = [gap.model_dump() for gap in result.gaps if gap.tool_id in mentioned_ids]
    if not items:
        unidentified = next((gap for gap in result.gaps if gap.tool_id is None), None)
        items = [unidentified.model_dump()] if unidentified else [{"missing_fields": []}]
    for item in items:
        item["mentioned"] = redact(item.get("mentioned", ""))
        item["attributes"] = {k: redact(v) for k, v in item.get("attributes", {}).items() if v}
    db.log_gaps(redact(question), result.status, items, event_id)


def show_history(ctx, history):
    account, tools = ctx.account, ctx.tools
    # Current state, so a button from an earlier answer cannot reopen a request already sent or approved.
    settled = ctx.approved_tool_ids | ctx.pending_tool_ids
    websites = [tool.get("website", "") for tool in tools]
    for message in history:
        with st.chat_message(message["role"]):
            # Model output must not render Markdown images or links, which an instruction planted in
            # catalog text could use to send chat data elsewhere: everything is escaped, and only the
            # catalog's validated websites become links.
            if message.get("error"):
                st.error(label_text(message["content"]))
            elif message["role"] == "assistant":
                st.markdown(linked_text(message["content"], websites))
            else:
                st.text(message["content"], width="stretch")
            if message.get("request_action") and account in APPLICANTS and message.get("tool_id") not in settled:
                target = next((t for t in tools if t["id"] == message.get("tool_id") and accepts_requests(t)), None)
                st.button(request_labels(target).button if target else "Vybrat nástroj v katalogu",
                          key="request_" + message["event"], on_click=open_request_catalog,
                          args=(target["id"] if target else None,))


def answer_question(ctx, history, conversation, question):
    """Store the question, answer it from the catalog or the model, and log the outcome."""
    db = ctx.db
    event_id = db.start_chat(ctx.account, conversation, redact(question))
    email_answer = "Odpověď se nepodařilo vytvořit."
    # Mask contact details and identifiers before anything reaches the model provider.
    # model_content leaves out the applicant's own license and request status shown in the chat;
    # error notices are not answers, so the model does not see them.
    messages = [{"role": m["role"], "content": redact(m.get("model_content", m["content"])),
                 **({"tool_id": m["tool_id"]} if m.get("tool_id") else {})}
                for m in history if not m.get("error")]
    # A reply that only picks one of the tools the last answer asked about continues that question.
    last = next((m for m in reversed(history) if m["role"] == "assistant"), {})
    last_choice = last.get("choice")
    asked = continued_question(question, last_choice, ctx.tools)
    # The question stays in the conversation even when no answer can be produced.
    history.append({"role": "user", "content": question})
    try:
        result, route = _reply(ctx, messages, asked, event_id, last.get("recommended"),
                               choice_ids=last_choice["tool_ids"] if last_choice else ())
        model_content = result.answer  # before any personal license status is added for display
        action = _add_own_status(ctx, asked, result, route)
        choice = clarification(asked, result, ctx.tools)
        if choice:
            action["choice"] = choice
        if result.requested_tool_id:  # the tool this answer is about, for a later "Chci licenci"
            action.setdefault("tool_id", result.requested_tool_id)
        if result.recommendations:  # a pick from them in the next message is answered by the app
            action["recommended"] = [{"tool_id": item.tool_id, "reason": item.reason}
                                     for item in result.recommendations]
        outcome = "limit" if route == "limit" else result.status
        masked_answer = redact(result.answer)
        db.finish_chat(event_id, outcome, masked_answer, route)
        if result.status in GAP_OUTCOMES:
            record_gaps(db, question, result, ctx.tools, event_id)
        email_answer = masked_answer
    except Exception as exc:
        db.finish_chat(event_id, "error")
        if not isinstance(exc, ValueError):  # a bug, not a model or provider message: keep it in the server log
            logging.getLogger(__name__).exception("Chat answer failed")
        history.append({"role": "assistant", "error": True,
                        "content": str(exc) if isinstance(exc, ValueError) else ERROR_MESSAGE})
        return
    finally:
        text = f"{redact(question)}\n\nOdpověď chatu:\n{email_answer}"
        delivery = email_owner("Dotaz v chatu", event_id, text, from_user=True)
        db.set_delivery(event_id, delivery)
    history.append({"role": "assistant", "content": result.answer, "model_content": model_content,
                    "event": event_id, **action})


def _reply(ctx, messages, question, event_id, recommended=None, *, choice_ids=()):
    """The answer and its route, from the catalog or the model, with the spinner and any wait notice."""
    db, account = ctx.db, ctx.account

    def before_model():
        if account != ADMIN and db.model_calls_today(account) >= daily_model_limit():
            raise ModelLimitReached
        db.mark_model_call(event_id)

    with st.spinner("Hledám odpověď v katalogu…"):
        status = st.empty()  # why the answer takes longer: the model queue or the provider's limit
        try:
            # ctx.tools was read at the start of this run, so it includes the latest catalog changes.
            return respond(model_config(), ctx.visible_tools, messages, redact(question), recommended=recommended,
                           choice_ids=choice_ids, before_model=before_model, on_wait=status.info)
        except ModelLimitReached:
            return Answer(status="answered", answer=LIMIT_MESSAGE), "limit"


def _add_own_status(ctx, question, result, route):
    """Add the applicant's own license or request status to the answer; returns the request action."""
    if route == "license_request":
        result.answer, action = license_reply(ctx, result)
        return action
    if route == "recommended_tool":
        # The chosen tool: why it fits, then its license and the request button, as for a request.
        license_text, action = license_reply(ctx, result)
        tool = next(tool for tool in ctx.tools if tool["id"] == result.requested_tool_id)
        website = f"\n\n{MORE_INFO.format(tool['website'])}" if tool.get("website") else ""
        result.answer = f"{result.answer}\n\n{license_text}{website}"
        return action
    if route != "limit" and result.status == "answered":
        note = own_license_note(ctx, question, result.answer)
        if note:
            result.answer = f"{result.answer.rstrip()}\n\n{note}"
    return {}


def new_conversation():
    """Button callback: runs before the page, so nothing from the previous conversation is drawn."""
    st.session_state.history = []
    st.session_state.conversation = uid()


def ask_example(question):
    st.session_state.example_question = question


def welcome():
    """The empty chat: what the advisor does, where to type, and example questions to send with a click.
    Shown only on the screen; it is not part of the conversation sent to the model or stored."""
    with st.chat_message("assistant"):
        st.markdown(WELCOME)
        with st.container(horizontal=True):
            for index, example in enumerate(EXAMPLE_QUESTIONS):
                st.button(example, key=f"example_{index}", on_click=ask_example, args=(example,))


def chat_page(ctx):
    history = st.session_state.setdefault("history", [])
    st.header("Poradce pro výběr nástroje")
    # The buttons for the whole conversation, at the top, once it has started. Rating does not
    # interrupt the conversation: one button sends the latest answer as not helpful, with the user's
    # question about it, which is answered in "Moje dotazy". The administrator answers sent questions
    # and has no "Moje dotazy", so has no such button.
    latest = (next((message["event"] for message in reversed(history) if "event" in message), None)
              if ctx.account != ADMIN else None)
    # "Nový rozhovor" on the left, where it is seen first; the feedback button on the right.
    with st.container(horizontal=True, horizontal_alignment="distribute"):
        if history:
            st.button("Nový rozhovor", icon=":material/add_comment:", on_click=new_conversation)
        if latest:
            with st.popover(FEEDBACK_BUTTON, icon=":material/thumb_down:"):
                feedback_form(ctx, latest)
    conversation = st.session_state.setdefault("conversation", uid())
    if not history:
        welcome()
    show_history(ctx, history)
    question = (st.chat_input("Zeptejte se na nástroj nebo licenci", max_chars=1500)
                or st.session_state.pop("example_question", None))
    if question:
        # Show the question at once, and the spinner (and any queue notice) in the assistant's bubble
        # while the answer is made; the rerun then shows both from the history.
        with st.chat_message("user"):
            st.text(question, width="stretch")
        with st.chat_message("assistant"):
            answer_question(ctx, history, conversation, question)
        st.rerun()


def question_history_page(ctx):
    """The user's conversations, newest first; one with a new answer to a sent question comes first,
    open and marked, and is marked as seen once shown."""
    st.header("Moje dotazy")
    rows = ctx.db.own_questions(ctx.account)
    if not rows:
        st.info("Zatím nemáte žádné uložené dotazy.")
    groups = conversation_groups(rows)

    def is_new(group):
        return any(row["feedback_answer"] and not row["feedback_answer_seen"] for row in group)

    for group in sorted(groups, key=is_new, reverse=True):  # a stable sort keeps the rest by time
        first, new = group[0], is_new(group)
        status = ("Nová odpověď · " if new else "Zodpovězeno · " if any(row["feedback_answer"] for row in group)
                  else "Čeká na odpověď · " if any(row["feedback_text"] for row in group) else "")
        title = f"{status}{display_time(first['created_at'])} UTC · {first['question'][:60]}"
        with st.expander(title, expanded=new, icon=":material/mark_chat_unread:" if new else None):
            for row in group:
                st.caption(display_time(row["created_at"]) + " UTC")
                with st.chat_message("user"):
                    st.text(row["question"], width="stretch")
                with st.chat_message("assistant"):
                    st.text(row["answer"] or "Odpověď nebyla uložena.", width="stretch")
                if row["feedback_text"]:
                    st.caption("Váš dotaz k odpovědi")
                    st.text(row["feedback_text"], width="stretch")
                    if row["feedback_answer"]:
                        answer_text(row)
    # Only the answers shown here: one saved since the page read the rows stays new.
    ctx.db.mark_answers_seen(ctx.account, [row["id"] for row in rows if row["feedback_answer"]])
