"""Catalog-wide list questions ("Které nástroje na programování máme s licencí?") answered straight
from the live catalog, without a model call. Saves time and the provider's per-minute token limit,
and the list is always complete. The example questions are in data/questions/list_questions.tsv."""
from functools import cache

from ai_tool_hub.constants import (CATEGORIES, FIELDS, FREE_PLAN, FREEMIUM, PAID_PLAN, has_company_license,
                                   is_known, tool_categories)
from ai_tool_hub.language.question_matching import matches, question_form
from ai_tool_hub.language.text_matching import normalize, words

# Each kind of list question: (only tools with a company license, license model to list).
FILTERS = {
    "all": (False, None),
    "licensed": (True, None),
    "free": (False, "free"),
    "paid": (False, "paid"),
    "licensed_free": (True, "free"),
    "licensed_paid": (True, "paid"),
}


@cache
def category_words(form):
    """Category names and any run of their words unique to one category ("marketing" for
    "Psaní, marketing a překlad"), as the words a {category} slot holds in `form`."""
    found = {}
    for category in CATEGORIES:
        names = words(category)
        phrases = {question_form(" ".join(names[start:end]), form)
                   for start in range(len(names)) for end in range(start + 1, len(names) + 1)
                   if normalize(names[start]) != "a" and normalize(names[end - 1]) != "a"}
        for phrase in phrases - {("a",), ("ai",), ()}:
            found.setdefault(phrase, set()).add(category)
    return {phrase: next(iter(categories)) for phrase, categories in found.items() if len(categories) == 1}


def parse(question):
    """The filters of the first example question the question fits, or None."""
    for kind, slot, slot_words, form in matches(question, "questions/list_questions.tsv"):
        category = category_words(form).get(slot_words) if slot else None
        if slot and category is None:
            continue
        licensed, pricing = FILTERS[kind]
        return {"licensed": licensed, "pricing": pricing, "category": category}
    return None


def _bullet_list(tools, with_category):
    return "\n".join(f"- {tool['name']}" + (f" ({tool['category']})" if with_category else "")
                     for tool in sorted(tools, key=lambda tool: tool["name"].casefold()))


def _section(heading, tools, with_category, split):
    """A heading with the tools; unless only licensed tools are listed, those with a company
    license come first, so the user sees what needs no purchase."""
    licensed = [tool for tool in tools if has_company_license(tool)] if split else []
    others = [tool for tool in tools if tool not in licensed]
    parts = [f"{heading} ({len(tools)}):"]
    if licensed:
        parts.append(f"S firemní licencí:\n{_bullet_list(licensed, with_category)}")
    if others:
        parts.append(("Ostatní:\n" if licensed else "") + _bullet_list(others, with_category))
    return "\n".join(parts)


def list_answer(question, catalog):
    """Answer text for a plain list question, or None."""
    filters = parse(question)
    if filters is None:
        return None
    # A tool is listed in its main category and in each further one ("Codex" also in "AI asistenti").
    tools = [tool for tool in catalog
             if filters["category"] is None or filters["category"] in tool_categories(tool)]
    notes = []
    if filters["licensed"]:
        tools = [tool for tool in tools if has_company_license(tool)]
    title = "Nástroje" + (" s firemní licencí" if filters["licensed"] else "")
    title += f" v kategorii {filters['category']}" if filters["category"] else " v katalogu"
    with_category = filters["category"] is None
    sections = []
    if filters["pricing"]:
        unknown = sum(not is_known(tool["pricing"]) for tool in tools)
        if unknown:
            notes.append(f"U {unknown} nástrojů není {FIELDS['pricing'].casefold()} ověřen.")
        main, label = (FREE_PLAN, "zdarma") if filters["pricing"] == "free" else (PAID_PLAN, "jen placené")
        other = "s bezplatnou verzí i placenými tarify (Freemium)"
        for value, heading in ((main, f"{title}, {label}"), (FREEMIUM, f"{title}, {other}")):
            group = [tool for tool in tools if tool["pricing"] == value]
            if group:
                sections.append(_section(heading, group, with_category, not filters["licensed"]))
        if not sections:
            sections.append(f"V katalogu není žádný takový nástroj ({title.casefold()}, {label}).")
    elif tools:
        sections.append(_section(title, tools, with_category, not filters["licensed"]))
    else:
        sections.append(f"V katalogu není žádný takový nástroj ({title.casefold()}).")
    return "\n\n".join([*sections, *notes])
