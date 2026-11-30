"""The report of a catalog review, as the administrator reads it in the activity view: written by the
nightly review (catalog_review.py) and by the migrations that apply changes approved after a review
(storage.py), so both look the same and the view counts their changes the same way."""
from ai_tool_hub.constants import FIELDS

REVIEWER = "catalog-review"  # the account a review's changes and report are recorded under
# Labels of the fields a review may change; the company license is not one of them.
FIELD_LABELS = {field: FIELDS[field].casefold() for field in FIELDS if field != "company_license"}
# Report headings after the list of changes, which the administrator view does not count.
SKIPPED = "Přeskočeno, protože se údaj mezitím změnil v aplikaci:"
EDITED = "Nepřepsáno, protože údaj upravil člověk v aplikaci; zdroje uvádějí jinak:"
REJECTED = "Odmítnuté návrhy:"
AGENT_ERRORS = "Chyby agenta:"


def report(changes, data, *, dry_run, errors=(), notes=()):
    """The report text. data["questions"] is None when the review did not read the chat questions;
    notes are sentences about this review, shown under the counts."""
    questions = data["questions"]
    read = f"Dotazů za období: {len(questions)}" if questions is not None else "Dotazy v chatu se nečetly"
    lines = [f"Noční kontrola katalogu{' (zkušební běh, nic se neuložilo)' if dry_run else ''}",
             f"{read}, otevřených mezer: {len(data['gaps'])}, nástrojů v katalogu: {len(data['catalog'])}",
             *notes, ""]
    if changes["updates"]:
        lines.append("Upravené nástroje:")
        for name, fields in changes["updates"].items():
            for field, (value, sources, reason) in fields.items():
                lines += [f"- {name} · {FIELD_LABELS[field]}: {value}", f"  Důvod: {reason}",
                          f"  Zdroje: {', '.join(sources)}"]
    if changes["new_tools"]:
        lines.append("Nové nástroje (firemní licence: Ne):")
        for tool in changes["new_tools"]:
            lines += [f"- {tool['name']} ({tool['category']}, {tool['pricing']}): {tool['description']}",
                      f"  Důvod: {tool['reason']}", f"  Zdroje: {', '.join(tool['sources'])}"]
    if not changes["updates"] and not changes["new_tools"]:
        lines.append("Žádné změny.")
    if changes["resolved_gaps"]:
        lines.append(f"Vyřešené mezery v katalogu: {len(changes['resolved_gaps'])}")
    if changes.get("edited"):
        lines.append(EDITED)
        for name, fields in changes["edited"].items():
            for field, (value, sources, reason) in fields.items():
                lines += [f"- {name} · {FIELD_LABELS[field]}: {value}", f"  Důvod: {reason}",
                          f"  Zdroje: {', '.join(sources)}"]
    if changes.get("skipped"):
        lines.append(SKIPPED)
        lines += [f"- {what}" for what in changes["skipped"]]
    if changes["rejected"]:
        lines.append(REJECTED)
        lines += [f"- {what}: {why}" for what, why in changes["rejected"]]
    if errors:
        lines.append(AGENT_ERRORS)
        lines += [f"- {error}" for error in errors]
    return "\n".join(lines)
