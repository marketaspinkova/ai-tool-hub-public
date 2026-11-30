"""Sign-in, browser sessions, sign-out and database error hints."""
import streamlit as st

from ai_tool_hub.access import ACCOUNT_LABELS, authenticate
from ai_tool_hub.storage import SCHEMA_REVISION, Store
from ai_tool_hub.ui.context import setting

SESSION_JS = """
export default function({ data, setTriggerValue }) {
    const key = "ai-tool-hub-session";
    try {
        if (data.action === "save") {
            sessionStorage.setItem(key, data.token);
        } else if (data.action === "clear") {
            sessionStorage.removeItem(key);
        } else if (data.action === "restore") {
            const token = sessionStorage.getItem(key);
            if (token) setTriggerValue("restore", token);
        }
    } catch {
        // Browsers may disable storage; the live session can still be used.
    }
}
"""


def database_error_message(error):
    # Connection errors may include credentials. Display only predefined hints.
    detail = str(error).lower()
    code = getattr(error, "sqlstate", None)
    if code == "28P01" or "password authentication failed" in detail:
        return "Databáze odmítla přihlášení. Zkontrolujte heslo a uživatelské jméno v DATABASE_URL."
    if "tenant or user not found" in detail:
        return "Supabase nerozpoznal projekt nebo uživatele. Zkopírujte adresu ze sekce Session pooler."
    if any(term in detail for term in ("invalid uri", "invalid percent", "invalid integer value",
                                       "missing key/value separator", "missing \"=\"")):
        return "DATABASE_URL má neplatný formát. Zkontrolujte celou adresu a zakódování zvláštních znaků v hesle."
    if any(term in detail for term in ("could not translate host", "failed to resolve", "name or service not known")):
        return "Nepodařilo se najít databázový server. Zkontrolujte adresu serveru v DATABASE_URL."
    if type(error).__name__ == "PoolTimeout" or any(
            term in detail for term in ("timeout", "timed out", "network is unreachable", "connection refused")):
        return "Databázový server je nedostupný. Ověřte stav projektu v Supabase a adresu Session pooleru."
    if code == "42501":
        return "Databázový účet nemá oprávnění potřebná pro práci s tabulkami."
    return "Podrobnější diagnostika: " + type(error).__name__ + (f" (SQLSTATE {code})" if code else "")


@st.cache_data(show_spinner=False)
def initialize_database(url, schema_revision):
    # The revision is part of the cache key, so a new migration runs without a restart.
    # Only successful initialization is cached.
    Store(url).init()


def open_database():
    url = setting("DATABASE_URL")
    initialize_database(url, schema_revision=SCHEMA_REVISION)
    return Store(url)


def sign_in():
    """Return (db, account, token) for a signed-in user; otherwise show the login form and stop."""
    hashes = setting("login_hashes", {})
    server_token = st.session_state.get("browser_token")
    browser_action = st.session_state.pop("browser_action", None)
    if browser_action is None:
        browser_action = {"action": "idle" if server_token else "restore"}
    component = st.components.v2.component("hub_browser_session", js=SESSION_JS)
    result = component(data=browser_action, key="browser_session")
    token = server_token or (result.get("restore") if browser_action["action"] == "restore" else None)
    if token:
        try:
            db = open_database()
            session = db.browser_session(token)
        except Exception as exc:
            st.error("Přihlášení se nepodařilo ověřit. " + database_error_message(exc))
            st.stop()
        if session and hashes.get(session["account"]) == session["credential_version"]:
            st.session_state.browser_token = token
            return db, session["account"], token
        st.session_state.clear()
        st.session_state.browser_action = {"action": "clear"}
        st.rerun()

    if not hashes:
        st.info("Přihlašovací účty zatím nejsou nastavené.")
        st.stop()
    with st.form("login"):
        name = st.text_input("Přihlašovací jméno", autocomplete="username")
        password = st.text_input("Heslo", type="password", autocomplete="current-password")
        if st.form_submit_button("Přihlásit se"):
            name = name.strip()
            if authenticate(name, password, hashes):
                try:
                    token = open_database().create_browser_session(name, hashes[name])
                except Exception as exc:
                    st.error("Přihlášení se nezdařilo. " + database_error_message(exc))
                    st.stop()
                st.session_state.browser_token = token
                st.session_state.browser_action = {"action": "save", "token": token}
                st.rerun()
            st.error("Nesprávné přihlašovací údaje.")
    st.stop()


def sign_out_button(db, account, token):
    st.sidebar.caption(ACCOUNT_LABELS[account])
    if st.sidebar.button("Odhlásit se"):
        try:
            db.revoke_browser_session(token)
        except Exception as exc:
            st.error("Odhlášení se nezdařilo. " + database_error_message(exc))
            st.stop()
        st.session_state.clear()
        st.session_state.browser_action = {"action": "clear"}
        st.query_params.clear()
        st.rerun()
