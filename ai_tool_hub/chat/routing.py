"""Decides how a chat question is answered: small talk, a license request, a company license
question or a catalog list straight from the catalog, and everything else by the model."""
from ai_tool_hub.chat.assistant import Answer, ask
from ai_tool_hub.chat.answer_text import NO_ANSWER
from ai_tool_hub.chat.catalog_lists import list_answer
from ai_tool_hub.chat.safety import PROBE_REPLY, asks_about_data, data_policy_answer, probes_instructions, strip_markup
from ai_tool_hub.constants import has_company_license
from ai_tool_hub.language.question_matching import matches, small_talk_reply, tools_in_slot
from ai_tool_hub.language.text_matching import (ambiguous_mentions, chosen_option, model_names, named_tools,
                                               replace_name)


def _named_tool(question, file_name, catalog, *, short_options=()):
    """(fits, tool, model) for the example questions in the file: whether the question fits one, the
    one tool its {tool} slot names, and the model name when the slot names one of its models. A question
    whose slot names no single tool fits only an example without a slot ("Chci licenci" fits,
    "Chci licenci na Neznámý" does not)."""
    fitting = matches(question, file_name)
    for _, slot, slot_words, form in fitting:
        found = tools_in_slot(slot_words, form, catalog) if slot else []
        if len(found) == 1:
            tool, name = found[0]
            return True, tool, name if name in model_names(tool) else None
    for _, slot, slot_words, _ in fitting:
        if short_options and slot:
            chosen = chosen_option(" ".join(slot_words), short_options)
            if chosen:
                return True, chosen, None
    return any(slot is None for _, slot, _, _ in fitting), None, None


def clarification(question, result, catalog):
    """What the user is asked to choose when the answer asks which tool an ambiguous name means:
    {"question", "name", "tool_ids"} for the chat history, or None."""
    mentions = ambiguous_mentions(question, catalog) if result.status == "clarify" else []
    if len(mentions) != 1:
        return None
    name, tools = mentions[0]
    return {"question": question, "name": name, "tool_ids": [tool["id"] for tool in tools]}


def continued_question(question, choice, catalog):
    """The earlier question asked again about the chosen tool when the question only picks one of the
    options of the last clarification ("GitHub" after "Máme Copilot?" -> "Máme GitHub Copilot?");
    otherwise the question itself."""
    if not choice:
        return question
    tool = chosen_option(question, [tool for tool in catalog if tool["id"] in choice["tool_ids"]])
    return replace_name(choice["question"], choice["name"], tool["name"]) if tool else question


def tool_in_conversation(history, catalog):
    """The tool the conversation is about, from its latest message that has one: the tool an answer was
    about (its tool_id, such as a pick from a recommendation), or else the one tool the message names.
    None when that message names several tools or no message names any."""
    by_id = {tool["id"]: tool for tool in catalog}
    for message in reversed(history):
        if message.get("tool_id") in by_id:
            return by_id[message["tool_id"]]
        named = named_tools(message["content"], catalog)
        if named:
            return named[0] if len(named) == 1 else None
    return None


def recommended_choice(question, recommended, catalog):
    """The tool and the reason it was recommended, when the question fits an example in
    data/questions/recommendation_picks.tsv ("tak Canva", "a co Canva?") for one of the tools the last
    answer recommended."""
    reasons = {item["tool_id"]: item["reason"] for item in recommended or ()}
    if not reasons:
        return None
    _, tool, _ = _named_tool(question, "questions/recommendation_picks.tsv", catalog)
    return (tool, reasons[tool["id"]]) if tool and tool["id"] in reasons else None


def company_license_answer(tool, model=None):
    """The company license of the tool; for a model, also that the catalog records licenses for tools
    and not for their models."""
    state = "je evidována" if has_company_license(tool) else "není evidována"
    answer = f"Firemní licence pro {tool['name']} {state}."
    if model:
        answer += f" Zda licence zahrnuje model {model}, katalog neeviduje."
    return Answer(status="answered", answer=answer)


def respond(config, catalog, history, question, *, recommended=None, choice_ids=(),
            before_model=None, on_wait=None):
    """Return (answer, route). Questions that fit an example question, and a pick from the tools the last
    answer recommended, are answered without the model; before_model runs right before a model call,
    for example to enforce a daily limit. A request may name a tool by part of its name ("Chci GitHub")
    when the conversation offers it: the tools the last answer recommended (recommended), the options
    of its clarification (choice_ids) or the tool the conversation is about."""
    if probes_instructions(question):
        # A request for the hidden instructions or to drop the rules never reaches the model.
        return Answer(status="outside", answer=PROBE_REPLY), "safety"
    request_file = "questions/access_requests.tsv"
    is_request, tool, _ = _named_tool(question, request_file, catalog)
    if not is_request and matches(question, request_file):
        option_ids = {*choice_ids, *(item["tool_id"] for item in recommended or ())}
        previous_tool = tool_in_conversation(history, catalog)
        if previous_tool:
            option_ids.add(previous_tool["id"])
        if option_ids:
            options = [tool for tool in catalog if tool["id"] in option_ids]
            is_request, tool, _ = _named_tool(question, request_file, catalog, short_options=options)
    if is_request:
        tool = tool or tool_in_conversation(history, catalog)
        return Answer(status="license_request", answer="Žádost o licenci.",
                      requested_tool_id=tool["id"] if tool else None), "license_request"
    choice = recommended_choice(question, recommended, catalog)
    if choice:
        tool, reason = choice
        return Answer(status="answered", answer=f"{tool['name']}: {reason}.",
                      requested_tool_id=tool["id"]), "recommended_tool"
    if asks_about_data(question):
        # Whether company data may go into a tool is answered by the app's rule, not by the model.
        return Answer(status="answered", answer=data_policy_answer(question, catalog)), "data_policy"
    reply = small_talk_reply(question)
    if reply:
        return Answer(status="answered", answer=reply), "small_talk"
    _, tool, model = _named_tool(question, "questions/license_questions.tsv", catalog)
    if tool:
        return company_license_answer(tool, model), "company_license"
    listing = list_answer(question, catalog)
    if listing:
        return Answer(status="answered", answer=listing), "catalog_list"
    # Images, HTML and foreign links in the question or history are not passed on to the model.
    websites = [tool.get("website", "") for tool in catalog]
    question = strip_markup(question, websites)
    if not question:
        return Answer(status="clarify", answer=NO_ANSWER), "safety"
    history = [dict(message, content=strip_markup(message["content"], websites)) for message in history]
    if before_model:
        before_model()
    result = ask(config, catalog, history, question, on_wait)
    return result, "license_request" if result.status == "license_request" else "model"
