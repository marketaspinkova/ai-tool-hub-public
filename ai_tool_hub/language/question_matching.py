"""Recognizing the kind of a question without the model: example questions with a slot for a tool
or a category, keyword phrases and small talk.

The files are in data/questions: the example questions (list_questions.tsv, license_questions.tsv,
access_requests.tsv), the words they share (question_synonyms.tsv, filler_words.tsv), keyword
phrases (question_words.tsv) and small talk (small_talk.tsv). A question is compared twice: by
Czech lemmas, so other forms of a word fit (licenci, licence), and word by word, so a question
typed without diacritics fits too (the dictionary needs them to find a lemma)."""
from functools import cache

from ai_tool_hub.data_files import read_tsv
from ai_tool_hub.language.text_matching import all_names, contains, lemmas, normalize, plain_words

FORMS = {"lemmas": lemmas, "words": plain_words}


@cache
def _question_synonyms(form):
    """A word in `form` -> the word it stands for in example questions (k -> na)."""
    words = FORMS[form]
    return {variant: target for word, synonyms in read_tsv("questions/question_synonyms.tsv")
            for target in words(word) for synonym in synonyms for variant in words(synonym)}


@cache
def _filler_words(form):
    return {word for filler, _ in read_tsv("questions/filler_words.tsv") for word in FORMS[form](filler)}


def question_form(text, form="lemmas"):
    """The text's words in `form`, as example questions compare them: synonyms replaced and filler
    words left out."""
    synonyms, fillers = _question_synonyms(form), _filler_words(form)
    return tuple(word for word in (synonyms.get(word, word) for word in FORMS[form](text)) if word not in fillers)


def _template(text, form):
    """(words before the slot, slot name or None, words after it) of an example question."""
    pieces = text.split()
    for index, piece in enumerate(pieces):
        core = piece.strip("?.!,")
        if core.startswith("{") and core.endswith("}"):
            return (question_form(" ".join(pieces[:index]), form), core[1:-1],
                    question_form(" ".join(pieces[index + 1:]), form))
    return question_form(text, form), None, ()


@cache
def templates(file_name, form):
    """(kind, template) pairs of a file with one kind and its example questions per line."""
    return tuple((kind, _template(text, form)) for kind, texts in read_tsv(file_name) for text in texts)


def matches(question, file_name):
    """(kind, slot, slot words, form) for every example question in the file that the question
    fits, by lemmas first. The slot is None for an example question without one."""
    found = []
    for form in FORMS:
        words = question_form(question, form)
        for kind, (before, slot, after) in templates(file_name, form):
            if slot is None:
                if words == before:
                    found.append((kind, None, (), form))
            elif (len(words) > len(before) + len(after) and words[:len(before)] == before
                  and words[len(words) - len(after):] == after):
                found.append((kind, slot, words[len(before):len(words) - len(after)], form))
    return found


def tools_in_slot(slot_words, form, catalog):
    """(tool, name) for each catalog tool with a name, other name, listed form or model name that is
    exactly the slot's words."""
    found = []
    for tool in catalog:
        name = next((name for name in all_names(tool) if question_form(name, form) == slot_words), None)
        if name:
            found.append((tool, name))
    return found


@cache
def _question_words():
    return {kind: tuple(lemmas(phrase) for phrase in phrases) for kind, phrases in read_tsv("questions/question_words.tsv")}


def asks_for(question, kind):
    """True when the question uses a phrase listed for `kind` in data/questions/question_words.tsv."""
    question_lemmas = lemmas(question)
    return any(contains(question_lemmas, phrase) for phrase in _question_words()[kind])


@cache
def _small_talk():
    return {normalize(question): reply for question, (reply,) in read_tsv("questions/small_talk.tsv")}


def small_talk_reply(question):
    """The fixed reply to a greeting or small talk. Compared without case, diacritics and final
    punctuation but not by lemma, because the person matters: "jak se jmenuješ" is not "jak se jmenuje"."""
    return _small_talk().get(normalize(question))
