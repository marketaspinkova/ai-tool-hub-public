"""What every page receives, plus settings and the two email helpers."""
import os
from dataclasses import dataclass
from functools import cached_property

import streamlit as st

from ai_tool_hub.access import APPROVERS
from ai_tool_hub.constants import MANAGER_ONLY_FIELDS
from ai_tool_hub.notifications import send_email
from ai_tool_hub.storage import Store, now

MODEL_DEFAULTS = {"MODEL_API_KEY": "", "MODEL_ID": "openai/gpt-oss-120b",
                  "MODEL_BASE_URL": "https://api.groq.com/openai/v1",
                  "MODEL_CONCURRENCY": "1", "MODEL_QUEUE_SECONDS": "120", "MODEL_REASONING_EFFORT": "medium"}
EMPTY_ALLOWED = {"MODEL_REASONING_EFFORT"}
DEFAULT_DAILY_MODEL_LIMIT = 50


@dataclass
class Context:
    """The signed-in account, its database handle and the catalog loaded for this run."""
    db: Store
    account: str
    tools: list

    @property
    def visible_tools(self):
        """The catalog as this account may see it: applicants do not see manager-only fields."""
        if self.account in APPROVERS:
            return self.tools
        return [{k: v for k, v in tool.items() if k not in MANAGER_ONLY_FIELDS} for tool in self.tools]

    @cached_property
    def _request_states(self):
        return self.db.request_states(self.account)  # one query per run, shared by the page

    @property
    def approved_tool_ids(self):
        """Tools the applicant has an approved license for; empty for other accounts."""
        return self._request_states[0]

    @property
    def pending_tool_ids(self):
        """Tools the applicant has a request waiting for a decision for."""
        return self._request_states[1]


def setting(key, default="", empty_allowed=False):
    """An environment variable, else a Streamlit secret, else the default. An empty environment
    variable counts as unset, unless empty_allowed: then an explicitly empty value is kept."""
    if os.getenv(key) or (empty_allowed and key in os.environ):
        return os.environ[key]
    try:
        return st.secrets.get(key, default)
    except FileNotFoundError:
        return default


def model_config():
    # An empty MODEL_REASONING_EFFORT means the provider's default, so keep it empty.
    return {key: setting(key, default, empty_allowed=key in EMPTY_ALLOWED) for key, default in MODEL_DEFAULTS.items()}


def daily_model_limit():
    try:
        return max(0, int(setting("MODEL_DAILY_LIMIT_PER_USER", DEFAULT_DAILY_MODEL_LIMIT)))
    except (TypeError, ValueError):
        return DEFAULT_DAILY_MODEL_LIMIT


def _email_settings():
    return setting("email", {}) or {}


# The assistant's avatar in the brand colour (#C9DD03, RGB 201 221 3) instead of Streamlit's orange.
# The robot icon is drawn dark: white on this light lime would be hard to see. The selector is the
# test id Streamlit gives the default assistant avatar (checked with Streamlit 1.67).
AVATAR_STYLE = ("<style>[data-testid='stChatMessageAvatarAssistant']"
                "{background-color:#C9DD03 !important;color:#262730 !important;}</style>")


def label_text(text):
    """Text for a Streamlit label, which renders Markdown: catalog text must not add links,
    images, emphasis or badges."""
    return "".join("\\" + char if char in MARKDOWN_CHARACTERS else char for char in text)


MARKDOWN_CHARACTERS = set("\\`*_[]()~:<>$|#!")


def _split_at_links(line, urls):
    """The line as [text, address, text, address, …, text]: each address is the longest of `urls`
    found first, with a trailing slash if the line has one."""
    parts, rest = [], line
    while found := [(rest.find(url), -len(url), url) for url in urls if url in rest]:
        start, _, url = min(found)
        end = start + len(url) + (rest[start + len(url):start + len(url) + 1] == "/")
        parts += [rest[:start], rest[start:end]]
        rest = rest[end:]
    return [*parts, rest]


def linked_text(text, urls):
    """Chat text as Markdown that shows exactly the text, line by line. Only the catalog's own
    websites become links; any other address, including one the model made up, stays plain text."""
    known = {url.rstrip("/") for url in urls if url}
    lines = []
    for line in text.split("\n"):
        parts = _split_at_links(line, known)
        lines.append("".join(f"[{label_text(part)}]({part})" if index % 2 else label_text(part)
                             for index, part in enumerate(parts)))
    return "  \n".join(lines)  # a hard line break keeps every line, as in plain text


def email_owner(kind, event_id, text, *, from_user=False):
    """Email the owner with a link to the event in the administrator view; return the delivery status."""
    settings = _email_settings()
    link = f"{settings.get('app_url', '').rstrip('/')}/?event={event_id}"
    heading = "Zpráva od uživatele:\n" if from_user else ""
    return send_email(settings, settings.get("recipient"), kind,
                      f"{kind}\nČas (UTC): {now()}\n{link}\n\n{heading}{text}")


def email_account(account, kind, text):
    """Email a manager or applicant listed in `[email.accounts]`; otherwise do nothing."""
    settings = _email_settings()
    address = ((settings.get("accounts") or {}).get(account) or "").strip()
    return send_email(settings, address, kind,
                      f"{kind}\nČas (UTC): {now()}\n{settings.get('app_url', '')}\n\n{text}")
