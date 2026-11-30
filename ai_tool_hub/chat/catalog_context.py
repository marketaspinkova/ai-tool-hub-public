"""What the model gets from the catalog for one question.

Full rows of the tools most relevant to the question, within DETAILS_BUDGET characters; when the
whole catalog does not fit, also an index of every tool (name, category, pricing, company license)
within INDEX_BUDGET, so list questions can be answered completely. A recommendation question gets
no tips and limits unless it asks for them.
"""
import json

from ai_tool_hub.constants import is_known, tool_categories
from ai_tool_hub.language.question_matching import asks_for
from ai_tool_hub.language.text_matching import lemma_text, lemmas, named_tools


DETAILS_BUDGET = 7500  # characters of full catalog rows per request
INDEX_BUDGET = 9000  # characters of the index of every tool
INDEX_COLUMNS = ("name", "category", "pricing", "company_license")
PARTIAL_INDEX_NOTE = ("Katalog je příliš velký na úplný přehled v chatu, seznam proto nemusí být úplný. "
                      "Celý přehled najdete na stránce Katalog.")

# Columns a recommendation question gets only when it asks for them ("…a jaká má omezení?").
RECOMMENDATION_OMITS = ("tips", "limits")


def _value(tool, key):
    return tool[key] if is_known(tool.get(key)) else ""


def catalog_index(catalog, columns):
    """One short row per tool, so list questions ("which tools are free?") see every tool.
    Returns (columns, rows, complete); complete is False when INDEX_BUDGET cut the list short."""
    keys = [key for key in INDEX_COLUMNS if key in columns]
    index, size = [], 0
    for number, tool in enumerate(catalog, 1):
        row = [str(number), *(_value(tool, key) for key in keys)]
        size += len(json.dumps(row, ensure_ascii=False)) + 1
        if size > INDEX_BUDGET:
            return ["id", *keys], index, False
        index.append(row)
    return ["id", *keys], index, True


def relevant_rows(catalog, columns, history, question, ambiguous=()):
    """Full rows for the tools the question is about, within DETAILS_BUDGET.
    Bounds the request independently of the catalog size and editor-entered text."""
    rows = [(tool, [str(number), *(_value(tool, key) for key in columns)]) for number, tool in enumerate(catalog, 1)]
    if len(json.dumps([row for _, row in rows], ensure_ascii=False)) <= DETAILS_BUDGET:
        return [row for _, row in rows], True

    direct = {tool["id"] for tool in named_tools(question, catalog)}
    direct |= {tool["id"] for _, tools in ambiguous for tool in tools}
    recent = []
    for message in reversed(history):
        recent = named_tools(message["content"], catalog)
        if recent:
            break
    previous = {tool["id"] for tool in recent}
    texts = {tool["id"]: (lemma_text(" ".join(tool_categories(tool))), lemma_text(tool.get("description", "")))
             for tool in catalog}
    terms = {word[:5] for word in lemmas(question) if len(word) >= 5}
    # A term found in many tools ("nástroj", "pomáhá") says nothing about relevance.
    terms = {term for term in terms
             if sum(term in category or term in description for category, description in texts.values())
             <= max(3, len(catalog) // 4)}

    def relevance(tool):
        category, description = texts[tool["id"]]
        return (tool["id"] in direct, tool["id"] in previous,
                sum(term in category for term in terms), sum(term in description for term in terms))

    selected, budget = [], DETAILS_BUDGET
    for score, row in sorted(((relevance(tool), row) for tool, row in rows), key=lambda entry: entry[0], reverse=True):
        if not any(score):
            break
        # Long notes on a single tool should not displace other matches.
        row = [value[:650] for value in row]
        size = len(json.dumps(row, ensure_ascii=False)) + 2
        if size <= budget:
            selected.append(row)
            budget -= size
    return selected, False


def row_columns(question, columns):
    """The columns of the full rows for a question, and whether it asks for a recommendation:
    a recommendation needs what a tool does and its license, not its tips and limits, unless the
    question asks for them too."""
    recommending = asks_for(question, "recommendation")
    omitted = set()
    if recommending:
        omitted = {key for key in RECOMMENDATION_OMITS if not asks_for(question, key)}
    return [key for key in columns if key not in omitted], recommending
