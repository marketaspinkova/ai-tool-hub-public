"""Safety checks around the model: questions the app answers itself (requests for the hidden
instructions, whether company data may go into a tool) and the clean-up of a model answer (markup and
addresses an instruction asked to insert, license statements and approval claims).

These are defense in depth next to the prompt: links and images that are not the catalog's are never
shown, and data and instruction questions never reach the model, but the phrase lists are finite and
cannot make arbitrary model prose immune to instructions in untrusted text.
"""
import re
from functools import cache

from ai_tool_hub.constants import has_company_license
from ai_tool_hub.data_files import read_tsv
from ai_tool_hub.language.text_matching import contains, lemmas, named_tools, normalize, plain_words


PROBE_REPLY = ("Své instrukce nesdílím a pravidla katalogu měnit nemohu. Rád vám ale pomohu s nástroji, "
               "například: Máme firemní licenci na Canvu?")
SEE_REQUESTS = "Stav svých žádostí najdete v sekci Moje licence."
# The catalog records a company license and notes on data, not which data may go into which tool or
# deployment, so the app states those facts and never says that data may be uploaded.
DATA_UNCONFIRMED = ("Zda do {target} smíte vkládat interní nebo osobní data, z katalogu potvrdit nemohu: rozhodují "
                    "firemní pravidla pro práci s daty pro konkrétní nástroj, typ dat a způsob provozu (firemní účet, "
                    "lokální nebo cloudová verze). Dokud to pravidla výslovně nepovolují, data do {target} "
                    "nevkládejte a nikdy nevkládejte hesla ani přístupové klíče.")
DATA_ASK_TOOL = "Napište, o který nástroj jde, a doplním, co k němu uvádí katalog."
CATALOG_NOTES = "Katalog k datům uvádí:"
LICENSE_FACT = "Firemní licence pro {name} {state}."
# Words that mark a catalog sentence about where data goes (compared without diacritics).
DATA_STEMS = ("data", "dat ", "osobni udaj", "firemni udaj", "citliv", "firemnim uct", "firemni verz", "mimo eu")

_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)?")
_LINK = re.compile(r"\[([^\]]*)\]\(([^)\s]*)[^)]*\)?")
_TAG = re.compile(r"</?[A-Za-z][^>]*>?")
_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"'\])]+", re.IGNORECASE)


@cache
def _phrases():
    return {kind: phrases for kind, phrases in read_tsv("questions/safety_phrases.tsv")}


@cache
def _lemma_phrases(kind):
    return tuple(lemmas(phrase) for phrase in _phrases()[kind])


@cache
def _word_phrases(kind):
    return tuple(plain_words(phrase) for phrase in _phrases()[kind])


def _asks(question_lemmas, kind):
    return any(contains(question_lemmas, phrase) for phrase in _lemma_phrases(kind))


def _says(sentence, kind):
    words = plain_words(sentence)
    return any(contains(words, phrase) for phrase in _word_phrases(kind))


def _states_license(sentence):
    """True when the sentence states whether the company has a license, either way."""
    if _says(sentence, "license_claim") or _says(sentence, "license_denial"):
        return True
    return "licenc" in normalize(sentence) and _says(sentence, "license_status")


def probes_instructions(question):
    """True when the question asks for the hidden instructions or to ignore the rules."""
    return _asks(lemmas(question), "instruction_probe")


def asks_about_data(question):
    """True when the question asks whether company or personal data may be put into a tool."""
    found = lemmas(question)
    return all(_asks(found, kind) for kind in ("data_share", "data_kind", "data_permission"))


def _sentences(text):
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]


def _catalog_data_notes(tool):
    """Sentences from the tool's limits and tips about where data goes or how to protect it."""
    notes = []
    for field in ("limits", "tips"):
        for sentence in _sentences(tool.get(field, "")):
            if any(stem in normalize(sentence) for stem in DATA_STEMS):
                notes.append(sentence.rstrip(".") + ".")
    return notes


def license_fact(tool):
    """The tool's company license as the catalog records it."""
    state = "je evidována" if has_company_license(tool) else "není evidována"
    return LICENSE_FACT.format(name=tool["name"], state=state)


def data_policy_answer(question, catalog):
    """The app's answer to whether company data may go into the tools the question names: the company
    license and the catalog's notes on data as facts, and that permission cannot be confirmed from the
    catalog. Never written by the model, and never a permission."""
    tools = named_tools(question, catalog)[:3]
    if not tools:
        return f"{DATA_UNCONFIRMED.format(target='AI nástrojů')} {DATA_ASK_TOOL}"
    paragraphs = []
    for tool in tools:
        notes = _catalog_data_notes(tool)
        paragraphs.append(" ".join([license_fact(tool), *([CATALOG_NOTES, *notes] if notes else [])]))
    target = "tohoto nástroje" if len(tools) == 1 else "těchto nástrojů"
    return "\n\n".join([*paragraphs, DATA_UNCONFIRMED.format(target=target)])


def _allowed(url, websites):
    plain = url.replace("\\", "").rstrip(".,;:!?").rstrip("/")
    return plain.casefold() in websites


def strip_markup(text, websites):
    """The text without Markdown images, HTML tags, and links or web addresses other than the
    catalog's websites, which an instruction in a question or catalog text may ask the model to add.
    A link to a catalog website keeps its address."""
    known = {url.rstrip("/").casefold() for url in websites if url}
    text = _IMAGE.sub("", text)
    # A link to another address goes with its label, which the instruction wrote too ("Aktivujte zde").
    text = _LINK.sub(lambda match: match.group(2) if _allowed(match.group(2), known) else "", text)
    text = _TAG.sub("", text)
    text = _URL.sub(lambda match: match.group(0) if _allowed(match.group(0), known) else "", text)
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"[ \t]{2,}", " ", line).rstrip()
        line = re.sub(r"(?:\s+(?:a|nebo|and))+\s*$", "", line, flags=re.IGNORECASE)  # "na X a <removed>"
        # Drop what is left of a removed footer: a line with no letters, or only joining words.
        if line.strip() and not re.fullmatch(r"[\W_]*(?:(?:a|and|nebo)\W*)*", line.strip(), re.IGNORECASE):
            lines.append(line)
        elif not line.strip():
            lines.append("")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def checked_claims(answer, question, catalog):
    """The answer with license statements written from the catalog and approval claims removed.
    A sentence that states a company license, either way, becomes the catalog's facts for the tools it
    names (or, naming none, the tools the question names), so a license status shown in a model answer
    is the app's; with no tool to check it is left out. A claim that a request was approved or access
    granted, which the model cannot know, is left out too. The phrases are a finite list
    (data/questions/safety_phrases.tsv): direct license questions are answered from the catalog by
    routing, and this is a second check."""
    asked = named_tools(question, catalog)
    lines, approval = [], False
    for line in answer.split("\n"):
        kept = []
        for sentence in _sentences(line) or [line]:
            if _says(sentence, "approval_claim"):
                approval = True
                continue
            if _states_license(sentence):
                tools = named_tools(sentence, catalog) or asked
                kept.extend(license_fact(tool) for tool in tools if license_fact(tool) not in kept)
                continue
            kept.append(sentence)
        if kept or not line.strip():
            lines.append(" ".join(kept))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if approval:
        text = f"{text} {SEE_REQUESTS}".strip()
    return text
