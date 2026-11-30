"""AI Tool Hub entry point: sign-in, navigation, and the selected page."""
import streamlit as st

from ai_tool_hub.access import ADMIN, APPLICANTS, APPROVERS
from ai_tool_hub.ui.admin import admin_page
from ai_tool_hub.ui.auth import database_error_message, sign_in, sign_out_button
from ai_tool_hub.ui.catalog import catalog_page
from ai_tool_hub.ui.chat import CHAT_BUTTON_STYLE, chat_page, open_chat, question_history_page
from ai_tool_hub.ui.context import AVATAR_STYLE, Context
from ai_tool_hub.ui.requests import approval_page, my_licenses_page, waiting_notice

st.set_page_config(page_title="AI Tool Hub", page_icon=":material/smart_toy:", layout="wide")
st.html(AVATAR_STYLE)
st.title("AI Tool Hub")
st.caption("Testovací prostředí · ukázkové licence a žádosti. Zadávejte pouze fiktivní údaje.")

db, account, token = sign_in()
sign_out_button(db, account, token)

# Pages by role. The page names are stable radio values; counts are shown in the labels only.
pages = {"Administrace": admin_page} if account == ADMIN else {}
pages.update({"Katalog": catalog_page, "Chat": chat_page})
if account != ADMIN:  # the administrator sees every question in Administrace
    pages["Moje dotazy"] = question_history_page
badges = {}
waiting = (0, 0)  # an approver's requests and questions waiting
try:
    if account != ADMIN:
        badges["Moje dotazy"] = db.unseen_answers(account)
    if account in APPLICANTS:
        pages["Moje licence"] = my_licenses_page
        badges["Moje licence"] = db.unseen_decisions(account)
    if account in APPROVERS:
        pages["Ke zpracování"] = approval_page
        waiting = (db.pending_count(account), db.open_question_count(account))
        badges["Ke zpracování"] = sum(waiting)
except Exception as exc:
    st.error("Přehled žádostí se nepodařilo načíst. " + database_error_message(exc))
    st.stop()

page = st.sidebar.radio("Navigace", list(pages), key="navigation",
                        format_func=lambda name: f"{name} ({badges[name]})" if badges.get(name) else name)
if badges.get("Ke zpracování") and page != "Ke zpracování":
    st.sidebar.info(waiting_notice(*waiting))
if badges.get("Moje licence") and page != "Moje licence":
    st.sidebar.info(f"Nová rozhodnutí o vašich žádostech: {badges['Moje licence']}")
if badges.get("Moje dotazy") and page != "Moje dotazy":
    st.sidebar.info(f"Nová odpověď na váš dotaz: {badges['Moje dotazy']}")
st.caption("Odeslané dotazy a odpovědi se ukládají pro vyhodnocení aplikace.")
if page != "Chat":  # the chat from any page, where chat buttons usually are: the bottom right corner
    st.html(CHAT_BUTTON_STYLE)
    st.button("Napsat dotaz", key="chat_button", icon=":material/smart_toy:", type="primary",
              on_click=open_chat)

try:
    tools = db.catalog()
except Exception as exc:
    st.error("Katalog se nepodařilo načíst. " + database_error_message(exc))
    st.stop()

try:
    pages[page](Context(db=db, account=account, tools=tools))
except ValueError as exc:
    st.error(str(exc))
except Exception as exc:
    if isinstance(exc, AttributeError) and isinstance(getattr(exc, "name", None), str) and exc.name.isidentifier():
        st.error(f"Stránku se nepodařilo načíst. Diagnostika: {type(exc.obj).__name__}.{exc.name}")
    else:
        st.error("Operace se nezdařila. " + database_error_message(exc))
