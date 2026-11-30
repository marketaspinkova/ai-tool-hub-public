"""Comparing Czech text word by word: words without case and diacritics, Czech lemmas with the
keyword synonyms from data/vocabulary/keyword_synonyms.tsv, and tool names from
data/vocabulary/tool_synonyms.tsv and model_names.tsv."""
import unicodedata
from functools import cache

from simplemma import lemmatize

from ai_tool_hub.data_files import read_tsv


def normalize(text):
    """Lower case without diacritics, repeated spaces or terminal punctuation."""
    value = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(c for c in value if not unicodedata.combining(c)).strip(" ?!.").split())


def words(text):
    """The words of the text. A dot or hyphen between letters or digits stays inside a word, so
    names such as Bolt.new, GPT-4.1 or n8n are one word."""
    found, current = [], ""
    for index, char in enumerate(text):
        inside = char in ".-" and current and text[index + 1:index + 2].isalnum()
        if char.isalnum() or inside:
            current += char
        elif current:
            found.append(current)
            current = ""
    return [*found, current] if current else found


@cache
def keyword_map():
    """Normalized form or synonym -> its keyword, from data/vocabulary/keyword_synonyms.tsv."""
    return {normalize(form): normalize(keyword) for keyword, forms in read_tsv("vocabulary/keyword_synonyms.tsv")
            for form in (keyword, *forms)}


def lemmas(text):
    """The words as lemmas without diacritics; a keyword's synonyms become the keyword ("poradu" ->
    "porada" -> "schůzka"). Words with digits or dots keep their form, and a negated word keeps it
    when the dictionary gives an affirmative lemma (neplacený)."""
    keywords = keyword_map()
    found = []
    for word in words(unicodedata.normalize("NFC", text)):
        plain = normalize(word)
        if plain in keywords or not word.isalpha():
            found.append(keywords.get(plain, plain))
            continue
        lemma = normalize(lemmatize(word.casefold(), lang="cs"))
        lemma = keywords.get(lemma, lemma)
        superlative = plain.startswith("nej") and plain[3:].startswith(lemma[:3])  # nejvhodnější -> vhodný
        negated = plain.startswith("ne") and not lemma.startswith("ne") and not superlative
        found.append(plain if negated else lemma)
    return tuple(found)


def lemma_text(text):
    return " ".join(lemmas(text))


def plain_words(text):
    return tuple(normalize(word) for word in words(text))


def word_parts(text):
    """The plain words split at dots and hyphens too, so a name is found inside a model's or version's
    name ("DeepSeek" in "DeepSeek-V4.1", "Qwen3" in "Qwen3.8")."""
    return tuple(part for word in plain_words(text) for part in word.replace("-", ".").split(".") if part)


def contains(sequence, phrase):
    """True when the words of `phrase` occur in `sequence` one after another."""
    size = len(phrase)
    return size > 0 and any(tuple(sequence[start:start + size]) == phrase
                            for start in range(len(sequence) - size + 1))


@cache
def _tool_synonyms():
    """(unique, ambiguous) from data/vocabulary/tool_synonyms.tsv: normalized catalog name -> names that
    mean only that tool, and normalized name -> catalog names it can mean, in line order."""
    entries = read_tsv("vocabulary/tool_synonyms.tsv")
    tools_by_alias = {}
    for name, aliases in entries:
        for alias in aliases:
            tools_by_alias.setdefault(normalize(alias), []).append(name)
    unique = {normalize(name): tuple(alias for alias in aliases if len(tools_by_alias[normalize(alias)]) == 1)
              for name, aliases in entries}
    ambiguous = {alias: tuple(names) for alias, names in tools_by_alias.items() if len(names) > 1}
    return unique, ambiguous


def tool_aliases():
    return _tool_synonyms()[0]


def ambiguous_names():
    return _tool_synonyms()[1]


@cache
def _model_names():
    """Normalized catalog name -> the names of its models from data/vocabulary/model_names.tsv."""
    return {normalize(name): tuple(models) for name, models in read_tsv("vocabulary/model_names.tsv")}


def model_names(tool):
    return _model_names().get(normalize(tool["name"]), ())


def all_names(tool):
    """The tool's catalog name, its other names and forms, and the names of its models."""
    return (tool["name"], *tool_aliases().get(normalize(tool["name"]), ()), *model_names(tool))


def _found(sequence, phrases):
    """The values of the phrases found in the word sequence. A longer phrase wins over a shorter
    one inside it, so "Claude Code" does not also mean Claude."""
    taken, found = set(), set()
    for phrase, value in sorted(phrases, key=lambda item: len(" ".join(item[0])), reverse=True):
        for start in range(len(sequence) - len(phrase) + 1):
            span = set(range(start, start + len(phrase)))
            if phrase and tuple(sequence[start:start + len(phrase)]) == phrase and not span & taken:
                taken |= span
                found.add(value)
    return found


def named_tools(question, catalog):
    """Tools named in the question by their catalog name, another name or a listed form,
    compared word by word and also by lemmas."""
    names = [(name, tool["id"]) for tool in catalog for name in all_names(tool)]
    exact = _found(plain_words(question), [(plain_words(name), tool_id) for name, tool_id in names])
    inside = _found(word_parts(question), [(word_parts(name), tool_id) for name, tool_id in names])
    inflected = _found(lemmas(question), [(lemmas(name), tool_id) for name, tool_id in names])
    return [tool for tool in catalog if tool["id"] in exact | inside | inflected]


def ambiguous_mentions(question, catalog):
    """Ambiguous names in the question, such as plain "Copilot", that name none of their tools
    explicitly. Returns (name, [tools, most likely first]) pairs."""
    question_words = plain_words(question)
    named = {tool["id"] for tool in named_tools(question, catalog)}
    by_name = {normalize(tool["name"]): tool for tool in catalog}
    mentions = []
    for name, candidates in ambiguous_names().items():
        tools = [by_name[normalize(candidate)] for candidate in candidates if normalize(candidate) in by_name]
        if len(tools) < 2 or named & {tool["id"] for tool in tools}:
            continue
        if contains(question_words, plain_words(name)):
            mentions.append((name, tools))
    return mentions


def chosen_option(answer, options):
    """The one tool an answer to "which one do you mean?" picks: every word of the answer belongs to
    a name of that tool and of no other option ("GitHub" picks GitHub Copilot); otherwise None."""
    for form in (plain_words, lemmas):
        answer_words = set(form(answer))
        picked = [tool for tool in options
                  if answer_words and any(answer_words <= set(form(name)) for name in all_names(tool))]
        if len(picked) == 1:
            return picked[0]
    return None


def replace_name(text, name, replacement):
    """The text with the words of `name` replaced, keeping the punctuation around them
    ("Máme copilot?" -> "Máme GitHub Copilot?"); the replacement in brackets when the name is not found."""
    pieces, target = text.split(), plain_words(name)
    for start in range(len(pieces)):
        for end in range(start + 1, len(pieces) + 1):
            if plain_words(" ".join(pieces[start:end])) == target:
                first, last = pieces[start], pieces[end - 1]
                lead = first[:len(first) - len(first.lstrip("([\"'„"))]
                tail = last[len(last.rstrip("?!.,;:)]\"'“")):]
                return " ".join([*pieces[:start], lead + replacement + tail, *pieces[end:]])
    return f"{text} ({replacement})"
