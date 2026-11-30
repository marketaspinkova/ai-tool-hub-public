"""The catalog: browse and search, request a license in a chat-style dialogue, and, for
catalog editors, add and edit tools in place."""
from html import escape

import streamlit as st

from ai_tool_hub.access import ACCOUNT_LABELS, APPLICANTS, CATALOG_EDITORS, manager_for
from ai_tool_hub.constants import (CATEGORIES, FIELDS, FREQUENCIES, accepts_requests,
                                   has_company_license, license_rank, other_categories, request_labels,
                                   tool_categories)
from ai_tool_hub.privacy import redact
from ai_tool_hub.storage import ALREADY_LICENSED, DUPLICATE_PENDING, TOOL_FIELD_OPTIONS, prepare_request, uid
from ai_tool_hub.ui.context import email_account, email_owner, label_text

LONG_TEXT_FIELDS = ("description", "tips", "limits")
COMPANY_LICENSE_BADGE = ":green-badge[Firemní licence]"
OWN_ACCESS_BADGE = ":blue-badge[Máte přístup]"

QUESTIONS = {
    "purpose": "Na jaké činnosti nástroj potřebujete?",
    "frequency": "Jak často plánujete nástroj používat?",
    "saving": "Máte odhad, kolik času by vám nástroj mohl ušetřit?",
    "note": "Chcete doplnit ještě nějakou informaci?",
}


def start_request(tool_id):
    st.session_state.request_draft = {"id": uid(), "tool": tool_id}


def open_request_catalog(tool_id):
    """Button callback from chat: open the request for a tool, or the catalog to pick one."""
    if tool_id:
        start_request(tool_id)
    else:
        st.session_state.pop("request_draft", None)
    st.session_state.navigation = "Katalog"


def assistant_says(text):
    with st.chat_message("assistant"):
        st.text(text, width="stretch")


def request_questions(draft, tool):
    """The questions as chat messages. Saves the answers in the draft once they are valid."""
    answers = draft.get("answers", {})
    assistant_says(f"Pomohu vám připravit žádost o licenci pro {tool['name']}. "
                   "Nyní vás poprosím o doplnění několika informací.")
    with st.form("license_request_" + draft["id"], border=False):
        assistant_says(QUESTIONS["purpose"])
        with st.chat_message("user"):
            purpose = st.text_area(QUESTIONS["purpose"], value=answers.get("purpose", ""), max_chars=1000,
                                   label_visibility="collapsed",
                                   placeholder="Povinné · např. příprava podkladů pro týdenní reporting")
        assistant_says(QUESTIONS["frequency"])
        with st.chat_message("user"):
            frequency = st.radio(QUESTIONS["frequency"], FREQUENCIES, horizontal=True, label_visibility="collapsed",
                                 index=FREQUENCIES.index(answers["frequency"]) if answers.get("frequency") else None)
        assistant_says(QUESTIONS["saving"])
        with st.chat_message("user"):
            saving = st.text_input(QUESTIONS["saving"], value=answers.get("saving", ""), max_chars=1000,
                                   label_visibility="collapsed", placeholder="Nepovinné · např. 2 hodiny týdně")
        assistant_says(QUESTIONS["note"])
        with st.chat_message("user"):
            note = st.text_area(QUESTIONS["note"], value=answers.get("note", ""), max_chars=1000,
                                label_visibility="collapsed", placeholder="Nepovinné")
        if st.form_submit_button("Pokračovat", type="primary"):
            draft["answers"], draft["justification"] = prepare_request(
                tool["name"], purpose, frequency, saving, note)
            st.rerun()


def request_summary(ctx, draft, tool):
    """The generated justification, to send or edit."""
    manager = manager_for(ctx.account)
    assistant_says("Děkuji. Takto bude vypadat vaše žádost:")
    with st.chat_message("assistant"):
        st.text(draft["justification"], width="stretch")
        st.caption(f"Žádost posoudí {ACCOUNT_LABELS[manager]}.")
    send, edit, _ = st.columns([1, 1, 3])
    if send.button("Odeslat žádost", type="primary"):
        justification = ctx.db.add_request(ctx.account, draft["id"], tool["id"], **draft["answers"])
        if justification:
            summary = f"{ACCOUNT_LABELS[ctx.account]}\n{redact(justification)}"
            ctx.db.set_delivery(draft["id"], email_owner("Žádost o licenci", draft["id"], summary))
            email_account(manager, "Nová žádost ke schválení", summary)
        del st.session_state["request_draft"]
        st.session_state.sent = True
        st.rerun()
    if edit.button("Upravit odpovědi"):
        del draft["justification"]
        st.rerun()


def request_dialogue(ctx, tool):
    draft = st.session_state.request_draft
    st.subheader(f"{request_labels(tool).heading} · {label_text(tool['name'])}")
    if st.button("Zrušit žádost"):
        del st.session_state["request_draft"]
        st.rerun()
    if "justification" in draft:
        request_summary(ctx, draft, tool)
    else:
        request_questions(draft, tool)


def start_editing(tool_id):
    st.session_state.editing_tool = tool_id


def stop_editing():
    st.session_state.pop("editing_tool", None)


def tool_form(ctx, tool=None):
    """Add a tool, or edit `tool`. Shown to catalog editors inside the catalog."""
    tool = tool or {}
    form_id = tool.get("id") or st.session_state.get("catalog_add_form", "new")
    with st.form("catalog_edit_" + form_id, border=False):
        data = {}
        for field, label in FIELDS.items():
            options = TOOL_FIELD_OPTIONS.get(field)
            if field == "other_categories":
                data[field] = st.multiselect(label, CATEGORIES, default=other_categories(tool),
                                             placeholder="Vyberte další kategorie")
            elif options:
                selected = tool.get(field) if tool.get(field) in options else options[0]
                data[field] = st.selectbox(label, options, index=options.index(selected))
            elif field in LONG_TEXT_FIELDS:
                data[field] = st.text_area(label, value=tool.get(field, ""), max_chars=1500)
            else:
                data[field] = st.text_input(label, value=tool.get(field, ""), max_chars=800)
        save, cancel, _ = st.columns([1, 1, 4])
        saved = save.form_submit_button("Uložit", type="primary")
        cancelled = bool(tool) and cancel.form_submit_button("Zrušit úpravy")
    if saved:
        # Shown here, in the form: in the dialog a click reruns only the dialog, not the page and its error
        # handling. The form keeps the submitted values for the correction.
        try:
            ctx.db.save_tool(ctx.account, data, tool.get("id"))
        except ValueError as exc:
            st.error(str(exc))
            return
        if tool:
            stop_editing()
        else:
            st.session_state.catalog_add_form = uid()  # a fresh, empty form for the next tool
        st.rerun()
    if cancelled:
        stop_editing()
        st.rerun()


def tool_label(tool, approved=frozenset(), bold=False):
    """The tool name with a badge: the user's own access, or a company license."""
    name = f"**{label_text(tool['name'])}**" if bold else label_text(tool["name"])
    if tool["id"] in approved:
        return f"{name} {OWN_ACCESS_BADGE}"
    if has_company_license(tool):
        return f"{name} {COMPANY_LICENSE_BADGE}"
    return name


DETAILS_TABLE_STYLE = """<style>
.tool-details-table {width:100%; table-layout:fixed; border-collapse:collapse}
.tool-details-table th, .tool-details-table td {
    padding:.6rem .75rem; text-align:left; vertical-align:top; overflow-wrap:anywhere;
    border-bottom:1px solid color-mix(in srgb, currentColor 18%, transparent);
}
.tool-details-table th:first-child {width:29%}
.tool-details-table td {white-space:pre-wrap}
</style>"""


def tool_details(ctx, tool):
    """Show filled catalog fields in aligned columns, followed by the available actions."""
    account = ctx.account
    categories = " | ".join(sorted(tool_categories(tool), key=str.casefold))
    rows = []
    for key, label in FIELDS.items():
        if key in ("name", "other_categories", "website"):
            continue
        value = categories if key == "category" else tool.get(key, "")
        if not value.strip():
            continue
        rows.append(f'<tr><th scope="row">{escape(label)}</th><td>{escape(value)}</td></tr>')
    st.html(DETAILS_TABLE_STYLE + '<table class="tool-details-table">'
            '<thead><tr><th scope="col">Parametr</th><th scope="col">Hodnota</th></tr></thead>'
            '<tbody>' + "".join(rows) + '</tbody></table>')
    # The website as text with a copy button, not a link: opening the link from the catalog did not
    # work for testers, while a copied address opens in any browser.
    website = tool.get("website", "").strip()
    if website:
        label, address = st.columns([29, 71], vertical_alignment="center")
        label.html(f'<div style="padding-left:.75rem; font-weight:600">{FIELDS["website"]}</div>')  # as in the table
        address.code(website, language=None, wrap_lines=True)
    if tool["id"] in ctx.approved_tool_ids:
        st.caption(ALREADY_LICENSED)
    elif tool["id"] in ctx.pending_tool_ids:
        st.caption(DUPLICATE_PENDING)
    elif account in APPLICANTS and accepts_requests(tool):
        labels = request_labels(tool)
        st.caption(labels.hint)
        # The callback starts the request; the rerun of the whole page (a click in the dialog reruns only
        # the dialog) closes the dialog and shows the request instead of the catalog.
        if st.button(labels.button, key="apply" + tool["id"], type="primary",
                     on_click=start_request, args=(tool["id"],)):
            st.rerun()
    if account in CATALOG_EDITORS:
        st.button("Upravit", key="edit" + tool["id"], on_click=start_editing, args=(tool["id"],))


def catalog_page(ctx):
    account, tools = ctx.account, ctx.visible_tools
    if st.session_state.pop("sent", False):
        st.success("Žádost byla odeslána ke schválení.")
    if "request_draft" in st.session_state:
        tool = next(t for t in tools if t["id"] == st.session_state.request_draft["tool"])
        if tool["id"] in ctx.approved_tool_ids:  # approved meanwhile, e.g. in another session
            del st.session_state["request_draft"]
            st.info(ALREADY_LICENSED)
        else:
            request_dialogue(ctx, tool)
            return
    if account in CATALOG_EDITORS:
        with st.expander("Přidat nástroj"):
            tool_form(ctx)
    search = st.text_input("Vyhledat v katalogu").casefold().strip()
    licensed_only = st.checkbox("Jen nástroje s firemní licencí")
    category = category_tiles(tools)
    matching = [tool for tool in tools
                if (category == ALL_TOOLS or category in tool_categories(tool))
                and (not licensed_only or has_company_license(tool))
                and (not search or search in " ".join(tool.get(k, "") for k in FIELDS).casefold())]
    if not matching:
        st.caption("Výběru neodpovídá žádný nástroj.")
    # Tools the user can already use, then tools with a company license: no purchase needed.
    tool_cards(ctx, sorted(matching, key=lambda tool: license_rank(tool, ctx.approved_tool_ids)))


CARD_COLUMNS = 3
SUMMARY_LENGTH = 140


def summary(text, limit=SUMMARY_LENGTH):
    """The description's first sentence, or its start cut at a word when the sentence is longer."""
    first = text.split(". ")[0].strip()
    if not first:
        return ""
    first = first if first.endswith(".") else first + "."
    return first if len(first) <= limit else text[:limit].rsplit(" ", 1)[0] + " …"


@st.dialog("Detail nástroje", width="large", on_dismiss=stop_editing)
def details_dialog(ctx, tool):
    """The whole tool over the page: its fields, the request button and, for editors, the form.
    A click inside reruns only the dialog; a request, a save or a cancel reruns the page, which
    closes it. While a tool is being edited, every run of the page opens it again."""
    st.markdown(f"### {tool_label(tool, ctx.approved_tool_ids)}")
    if st.session_state.get("editing_tool") == tool["id"] and ctx.account in CATALOG_EDITORS:
        tool_form(ctx, tool)
    else:
        tool_details(ctx, tool)


def tool_cards(ctx, tools):
    """The tools as a grid of cards: name, badge and the start of the description, and a button
    that opens the whole tool in a dialog."""
    editing = st.session_state.get("editing_tool")
    opened = next((tool for tool in tools if tool["id"] == editing), None) if ctx.account in CATALOG_EDITORS else None
    for start in range(0, len(tools), CARD_COLUMNS):
        columns = st.columns(CARD_COLUMNS)
        for column, tool in zip(columns, tools[start:start + CARD_COLUMNS]):
            # As tall as the tallest card of its row, with the button at the bottom.
            with column.container(border=True, height="stretch"):
                st.markdown(tool_label(tool, ctx.approved_tool_ids, bold=True))
                st.caption(label_text(summary(tool.get("description", ""))))
                st.space("stretch")
                if st.button("Podrobnosti", key="details_" + tool["id"], icon=":material/open_in_full:",
                             on_click=stop_editing):
                    opened = tool
    if opened:
        details_dialog(ctx, opened)


TILE_COLUMNS = 4
ALL_TOOLS = "Vše"  # the first tile: the whole catalog
CATEGORY_ICONS = {
    ALL_TOOLS: ":material/apps:",
    "AI asistenti": ":material/smart_toy:", "Datová analytika": ":material/monitoring:",
    "Hlas a hudba": ":material/graphic_eq:", "Jazykové modely": ":material/neurology:",
    "Obrázky a design": ":material/palette:", "Prezentace": ":material/co_present:",
    "Produktivita a automatizace": ":material/bolt:", "Programování": ":material/code:",
    "Psaní, marketing a překlad": ":material/edit_note:", "Rešerše a vyhledávání": ":material/travel_explore:",
    "Video": ":material/movie:", "Vývoj AI aplikací": ":material/hub:",
}
# Category buttons drawn as tiles of the same height; the selected one is the primary button.
TILE_STYLE = """<style>[class*="st-key-category_tile_"] button {min-height:4.75rem; align-items:flex-start;
    justify-content:flex-start}
    [class*="st-key-category_tile_"] button :is(div, span[data-has-shortcut], p) {text-align:left; width:100%;
    justify-content:flex-start; white-space:normal; overflow:visible; text-overflow:clip}
    [class*="st-key-category_tile_"] span[data-has-shortcut] {align-items:flex-start}
    [class*="st-key-category_tile_"] [data-testid="stIconMaterial"] {margin-top:.15rem}
    .st-key-category_tile_all button {min-height:auto}
    .st-key-category_tile_all p br {display:none}
    .st-key-category_tile_all p strong::after {content:" · "; font-weight:normal}</style>"""


def tool_count(count):
    if count == 1:
        return "1 nástroj"
    return f"{count} nástroje" if 2 <= count <= 4 else f"{count} nástrojů"


def toggle_category(category):
    """A tile click selects its category; a second click on the selected tile shows the whole catalog again."""
    selected = st.session_state.get("catalog_category")
    st.session_state.catalog_category = ALL_TOOLS if selected == category else category


def category_tiles(tools):
    """"Vše" (the whole catalog, selected at first) as a strip over the full width, then the categories
    as tiles with their tool counts, four in a row; returns the selected one."""
    counts = {category: sum(category in tool_categories(tool) for tool in tools) for category in CATEGORIES}
    categories = [category for category in CATEGORIES if counts[category]]
    selected = st.session_state.get("catalog_category")
    if selected not in (ALL_TOOLS, *categories):
        selected = st.session_state.catalog_category = ALL_TOOLS
    st.html(TILE_STYLE)

    def tile(container, category, count):
        container.button(
            f"**{category}**  \n{tool_count(count)}", key=f"category_tile_{tile_key(category)}",
            icon=CATEGORY_ICONS[category], type="primary" if category == selected else "secondary", width="stretch",
            on_click=toggle_category, args=(category,))

    tile(st, ALL_TOOLS, len(tools))
    columns = st.columns(TILE_COLUMNS)
    for index, category in enumerate(categories):
        tile(columns[index % TILE_COLUMNS], category, counts[category])
    st.subheader("Všechny nástroje" if selected == ALL_TOOLS else selected)
    return selected


def tile_key(category):
    return "all" if category == ALL_TOOLS else CATEGORIES.index(category)
