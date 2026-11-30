"""The app's work on the model's answer text before it is shown.

Plain text instead of Markdown, no pasted catalog rows, and recommendations written by the app
from the model's picks, so names, licenses, pricing and websites always come from the catalog.
"""
from ai_tool_hub.constants import FIELDS, has_company_license, is_known, license_rank
from ai_tool_hub.data_files import read_tsv
from ai_tool_hub.language.text_matching import normalize


RECOMMENDATION_FALLBACK = ("Doporučení se nepodařilo sestavit. Napište prosím, k čemu přesně nástroj potřebujete, "
                           "nebo projděte příslušnou kategorii v Katalogu.")
LICENSED_NOTE = "Firemní licence je k dispozici pro: {}. Stačí zažádat o licenci."
MORE_INFO = "Více informací najdete na {}."
NO_ANSWER = "Odpověď se nepodařilo sestavit. Zkuste prosím dotaz upřesnit."
# Field labels the model uses when it pastes catalog rows: the app's own and data/vocabulary/row_labels.tsv.
ROW_LABELS = {*FIELDS.values(), *(label for label, _ in read_tsv("vocabulary/row_labels.tsv"))}


def plain_text(text):
    """The chat shows answers as plain text, so remove Markdown emphasis and headings the model may
    add, and write list items with "- "."""
    lines = []
    for line in text.replace("**", "").replace("__", "").splitlines():
        content = line.lstrip()
        indent = line[:len(line) - len(content)]
        level = len(content) - len(content.lstrip("#"))
        if 1 <= level <= 6 and content[level:level + 1].isspace():
            content, indent = content[level:].lstrip(), ""
        if content[:1] in ("*", "•") and content[1:2].isspace():
            content = "- " + content[1:].lstrip()
        lines.append(indent + content)
    return "\n".join(lines).strip()


def _label(line):
    """The label of a "Label: value" line, or None."""
    label, colon, value = line.strip().lstrip("-–• ").partition(":")
    return label.strip() if colon and value[:1].isspace() else None


def catalog_like(text):
    """True for an answer that reads like pasted catalog rows (several "Label: value" lines) or is very long."""
    labelled = 0
    for line in text.splitlines():
        label = _label(line)
        labelled += bool(label and 2 <= len(label) <= 25 and label[0].isalpha()
                         and all(char.isalnum() or char in " ._" for char in label))
    return labelled >= 2 or len(text) > 700


def _row_labels_in(text):
    """(position, normalized label) of every known field label followed by a colon, anywhere in the
    text and whatever separates the fields ("Název: Canva | Kategorie: …"). A longer label wins over
    a shorter one inside it, and a label must start a word."""
    lowered, found, taken = text.casefold(), [], set()
    for label in sorted(ROW_LABELS, key=len, reverse=True):
        key = label.casefold()
        start = lowered.find(key)
        while start >= 0:
            end = start + len(key)
            before = lowered[start - 1:start]
            span = set(range(start, end))
            if not (before.isalnum() or before == "_") and lowered[end:].lstrip().startswith(":") and not span & taken:
                found.append((start, normalize(label)))
                taken |= span
            start = lowered.find(key, start + 1)
    return sorted(found)


def strip_catalog_rows(answer, catalog):
    """Remove catalog rows the model pasted into its answer ("Název: Canva; Kategorie: …; Popis: …"),
    in lines or inline. A row has the name or description label and at least three field labels;
    a natural mention of one or two fields stays. Returns the rest, or None when nothing is left."""
    fields = _row_labels_in(answer)
    labels = {label for _, label in fields}
    if len(labels) < 3 or not labels & {"nazev", "name", "popis", "description"}:
        return answer
    names = {normalize(tool["name"]) for tool in catalog}
    lines = answer[:fields[0][0]].rstrip(" ;,-–\n").split("\n")
    while lines and normalize(lines[-1].strip(" -–:()")) in names | {""}:
        lines.pop()  # a bullet with just the tool name that headed the row
    rest = "\n".join(lines).strip()
    return rest or None


def recommendation_text(result, catalog, short_ids, limit=3):
    """(text, [(tool, reason)]): the model's intro and one line per recommended tool, composed by the app
    so the name, license and pricing come from the catalog and the model cannot paste whole catalog
    rows, and the tools in the order shown. (None, []) when the model picked no usable tool."""
    by_id = {tool["id"]: tool for tool in catalog}
    picked, reasons, details = [], {}, {}
    for item in result.recommendations:
        tool_id = short_ids.get(item.tool_id or "")
        reason = " ".join(plain_text(item.reason).split())[:300].rstrip(" .")
        if tool_id and tool_id not in reasons and reason:
            picked.append(by_id[tool_id])
            reasons[tool_id] = reason
            extra = " ".join(plain_text(item.details).split())[:400]
            if extra:
                details[tool_id] = " " + extra
    if not picked:
        return None, []
    picked = sorted(picked[:limit], key=license_rank)  # licensed tools first, otherwise the model's order
    intro = result.answer.split("\n")[0].strip()
    if not intro or len(intro) > 200 or any(tool["name"].casefold() in intro.casefold() for tool in picked):
        intro = "Doporučuji tyto nástroje:"
    lines = [intro]
    for tool in picked:
        label = ("máme firemní licenci" if has_company_license(tool)
                 else tool["pricing"] if is_known(tool["pricing"]) else "bez firemní licence")
        lines.append(f"- {tool['name']} ({label}): {reasons[tool['id']]}." + details.get(tool["id"], ""))
    licensed = [tool["name"] for tool in picked if has_company_license(tool)]
    if licensed:
        lines.append(LICENSED_NOTE.format(", ".join(licensed)))
    websites = [f"{tool['name']} ({tool['website']})" for tool in picked if tool.get("website")]
    if websites:
        lines.append(MORE_INFO.format(", ".join(websites)))
    return "\n".join(lines), [(tool, reasons[tool["id"]]) for tool in picked]
